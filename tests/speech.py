"""Speech promotion must preserve source ownership, old subtitles and database atomicity."""
import contextlib
import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shiguang import board, core, learning_map, library, speech, steward, tasks, web  # noqa: E402


class SpeechRecords(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        for module, name, value in ((core, 'DB', None), (core, 'DB_PATH', self.root / 'db'),
                                    (core, 'STATE', self.root / 'state'), (core, 'MEDIA', self.root)):
            self.stack.enter_context(patch.object(module, name, value))
        previous_secret = core.app.secret_key
        core.app.secret_key = 'isolated-speech-test'
        self.stack.callback(setattr, core.app, 'secret_key', previous_secret)
        core.init_db()
        self.stack.callback(lambda: core.DB.close())
        self.stack.enter_context(patch.object(library, 'duration_of', return_value=30))
        self.stack.enter_context(patch.object(library, 'plex_refresh'))
        self.stack.enter_context(patch.object(core, 'ring'))
        self.stack.enter_context(patch.object(board, 'ring'))
        self.enqueue = board.publish
        self.publish = self.stack.enter_context(patch.object(board, 'publish'))
        self.drop = self.stack.enter_context(patch.object(board, 'drop_parent_result'))
        self.schedule = self.stack.enter_context(patch.object(learning_map, 'schedule'))
        self.media = self.root / 'test.mp4'
        self.media.write_bytes(b'media fixture')
        self.subtitle = self.media.with_suffix('.zh.srt')
        self.subtitle.write_bytes(b'original subtitles')
        analysis = {'summary': 'my edited summary', 'key_points': ['my point'],
                    'chapters': {'0': [{'t': 0, 'title': 'old'}]}, 'point_times': [0]}
        core.q("INSERT INTO jobs(url,key,owner,title,status,files,analysis,created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
               ('https://example.test/video', 'speech-test', 'user:alice', 'test', 'done',
                json.dumps([str(self.media)]), json.dumps(analysis), time.time(), time.time()))
        self.jid = core.q('SELECT id FROM jobs', one=True)['id']
        self.task = dict(id=99, target=f'job:{self.jid}:0', priority=0,
                         payload=dict(job=self.jid, part=0, speech_stamp=speech.stamp(self.media)))
        self.result = dict(schema=2, pipeline='speech-v2-1', audio_seconds=30, language='zh',
            speakers=[dict(id='Speaker A'), dict(id='Speaker B')],
            models={k: 'b' * 40 for k in ('asr', 'aligner', 'diarizer', 'vad')}, quality={'sample_clock_frames': 375},
            cues=[dict(start=1, end=3, text='A的观点', speaker='Speaker A'),
                  dict(start=20, end=23, text='B的观点', speaker='Speaker B')],
            segments=[[1, 3, 'A的观点'], [20, 23, 'B的观点']], source_sha256='a' * 64,
            source_stamp=speech.stamp(self.media))

    def save(self):
        return speech.save_result(self.task, self.result, self.media)

    def no_speech(self):
        self.result.update(pipeline='speech-v2-6', cues=[], segments=[], speakers=[])
        self.result['quality'].update(coverage='unrecognized', words=0, speech_windows=0, vad_seconds=0)

    def test_explicit_skip_keeps_confirmed_subtitles_and_index(self):
        self.save()
        before = self.subtitle.read_bytes()
        state = lambda: tuple(core.q('SELECT analysis,speech,transcript FROM jobs', one=True))
        row = state()
        self.no_speech()
        self.assertEqual(self.save()['skipped'], 'no usable speech')
        self.assertEqual(self.subtitle.read_bytes(), before)
        self.assertEqual(state(), row)
        self.assertEqual(core.q('SELECT COUNT(*) FROM seg', one=True)[0], 2)
        self.assertNotIn('lines', self.drop.call_args.args[1])

    def test_explicit_skip_only_records_an_observation(self):
        self.subtitle.unlink()
        self.no_speech()
        with self.assertRaises(ValueError):
            speech.validate(self.result, 30)
        self.assertEqual(self.save()['skipped'], 'no usable speech')
        self.assertFalse(self.subtitle.exists())
        row = core.q('SELECT analysis,speech,transcript FROM jobs', one=True)
        self.assertFalse(json.loads(row['speech'] or '{}'))
        self.assertFalse(row['transcript'])
        self.assertEqual(json.loads(row['analysis'])['speech']['0']['quality']['coverage'], 'unrecognized')
        self.assertEqual(core.q('SELECT COUNT(*) FROM seg', one=True)[0], 0)
        self.publish.assert_not_called()
        self.schedule.assert_not_called()

    def test_blank_or_inconsistent_results_still_fail(self):
        for fields in ({'coverage': 'sparse'}, {'words': 1}, {'speech_windows': 1},
                       {'vad_seconds': -1}, {'speech_windows': 3, 'vad_seconds': .25},
                       {'speech_windows': 2, 'vad_seconds': 7.5}, {'sample_clock_frames': 1}):
            self.no_speech()
            self.result['quality'].update(fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.save()
        self.drop.assert_not_called()
        self.assertEqual(self.subtitle.read_bytes(), b'original subtitles')

    def test_typed_record_srt_and_manual_summary(self):
        self.save()
        self.assertIn('[Speaker B] B的观点', self.subtitle.read_text())
        row = core.q('SELECT * FROM jobs WHERE id=?', (self.jid,), one=True)
        track = json.loads(row['speech'])['0']
        self.assertEqual(track['body']['cues'], self.result['cues'])
        self.assertNotIn('speech', core.job_dict(row))
        analysis = json.loads(row['analysis'])
        self.assertEqual(analysis['summary'], 'my edited summary')
        self.assertEqual(analysis['chapters'], {})
        self.assertNotIn('point_times', analysis)
        self.assertEqual(self.publish.call_args.args[0], 'chapters')
        self.schedule.assert_called_once_with(self.jid, 0, -5)
        original_backup = track['previous_subtitle']
        self.assertTrue(self.save()['unchanged'])
        track = json.loads(core.q('SELECT speech FROM jobs', one=True)['speech'])['0']
        self.assertEqual(original_backup, track['previous_subtitle'])

    def test_sparse_still_promotes_and_indexes_without_invalidating_existing_analysis(self):
        before = json.loads(core.q('SELECT analysis FROM jobs', one=True)['analysis'])
        self.result['quality'].update(coverage='sparse', vad_seconds=2.4)
        self.assertEqual(self.save()['lines'], 2)
        self.assertIn('[Speaker B] B的观点', self.subtitle.read_text())
        row = core.q('SELECT * FROM jobs', one=True)
        analysis = json.loads(row['analysis'])
        self.assertEqual(analysis.pop('speech')['0']['quality'], self.result['quality'])
        self.assertEqual(analysis, before)
        self.assertIn('[Speaker A] A的观点', row['transcript'])
        self.assertEqual(len(core.q("SELECT * FROM seg WHERE kind='job' AND ref=? AND src='字幕'", (self.jid,))), 2)
        self.assertTrue(self.save()['unchanged'])
        self.assertEqual(self.drop.call_count, 2)
        self.publish.assert_not_called()
        self.schedule.assert_not_called()

    def test_legacy_sparse_skips_summary_but_complete_replacement_can_schedule_it(self):
        before = {'summary': 'edited', 'needs_transcript': True, 'point_times': [0]}
        core.q('UPDATE jobs SET analysis=? WHERE id=?', (json.dumps(before), self.jid))
        self.result.update(audio_seconds=600)
        self.result['quality'].update(sample_clock_frames=7500, words=5, speech_windows=5)
        with patch.object(library, 'duration_of', return_value=600), patch.object(core, 'LLM_API_KEY', 'fixture'):
            self.save()
            self.publish.assert_not_called()
            self.schedule.assert_not_called()
            analysis = json.loads(core.q('SELECT analysis FROM jobs', one=True)['analysis'])
            self.assertEqual(analysis['summary'], 'edited')
            self.assertEqual(analysis['point_times'], [0])
            self.result.update(pipeline='speech-v2-2')
            self.result['quality'].update(words=100, speech_windows=16)
            self.save()
            self.assertEqual(self.publish.call_args.args[0], 'summarize')
            self.schedule.assert_called_once_with(self.jid, 0, -5)

    def test_legacy_detection_requires_complete_consistent_evidence(self):
        def check(duration=600, **quality):
            return speech.sparse_coverage(dict(audio_seconds=duration, quality=quality))
        self.assertTrue(check(2279.9, words=2, speech_windows=4))
        self.assertFalse(check(599.9, words=5, speech_windows=5))
        self.assertFalse(check(words=6, speech_windows=5))
        self.assertFalse(check(words=5, speech_windows=6))
        self.assertFalse(check(words=2))
        self.assertFalse(check(speech_windows=2))
        self.assertFalse(check(words=2, speech_windows=2, coverage='normal'))
        for value in (None, '1', True, -1, 1.5):
            self.assertFalse(check(words=value, speech_windows=1))
            self.assertFalse(check(words=1, speech_windows=value))

    def derivative(self, kind, parent=99):
        target = f'job:{self.jid}' if kind == 'summarize' else self.task['target']
        tid = self.enqueue(kind, target, parent=parent)
        return board.task_dict(core.q('SELECT * FROM tasks WHERE id=?', (tid,), one=True))

    def test_queued_summary_rechecks_sparse_input_but_keeps_direct_requests_and_edits(self):
        task = self.derivative('summarize')
        self.result['quality'].update(coverage='sparse')
        self.save()
        original = core.q('SELECT transcript FROM jobs', one=True)['transcript']
        with patch.object(tasks.llm, 'summarize', side_effect=lambda jid, a, *_: a) as model, \
                patch.object(tasks.llm, 'merge_tags_if_new'), patch.object(tasks.threading, 'Thread'):
            self.assertEqual(tasks.pi_summarize(task, None), {'skipped': 'sparse speech'})
            model.assert_not_called()
            self.schedule.assert_not_called()
            core.q('UPDATE jobs SET transcript=? WHERE id=?', ('User supplied full transcript', self.jid))
            self.assertIn('summary', tasks.pi_summarize(task, None))
            self.assertEqual(model.call_args.args[2], 'User supplied full transcript')
            # A direct rerun of the original task has no automatic parent.
            core.q('UPDATE tasks SET parent=NULL WHERE id=?', (task['id'],))
            core.q('UPDATE jobs SET transcript=? WHERE id=?', (original, self.jid))
            self.assertIn('summary', tasks.pi_summarize(task, None))
            self.assertEqual(model.call_count, 2)

    def test_steward_skips_sparse_automatic_dispatch_but_allows_manual_scan(self):
        owner = 'user:alice'
        policy = {**steward.DEFAULT_POLICY, 'automatic': True}
        core.kv_set(steward.POLICY_PREFIX + owner, policy)
        core.q('UPDATE jobs SET analysis=?', (json.dumps({'library': 'Videos', 'needs_transcript': True}),))
        self.result['quality'].update(coverage='sparse')
        self.save()
        item = steward.inspect(core.q('SELECT * FROM jobs', one=True), policy)
        action = next(x for x in item['plan'] if x['kind'] == 'summarize')
        self.assertFalse(steward.dispatch(owner, item, action, policy, automatic=True))
        self.assertFalse(core.q('SELECT * FROM media_steward_actions'))
        self.assertTrue(steward.dispatch(owner, item, action, policy, automatic=False))
        task = board.task_dict(core.q("SELECT * FROM tasks WHERE kind='summarize'", one=True))
        self.assertFalse(tasks._automatic_derivative(task))

    def test_reused_steward_task_rechecks_sparse_promotion_and_preserves_user_retry(self):
        owner = 'user:alice'
        policy = {**steward.DEFAULT_POLICY, 'automatic': True}
        core.kv_set(steward.POLICY_PREFIX + owner, policy)
        core.q('UPDATE jobs SET analysis=?,transcript=?',
               (json.dumps({'library': 'Videos', 'needs_transcript': True}), 'Original transcript'))
        core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,0,'字幕','Original transcript')", (self.jid,))
        self.derivative('summarize')
        core.q("UPDATE tasks SET state='done'")
        item = steward.inspect(core.q('SELECT * FROM jobs', one=True), policy)
        action = next(x for x in item['plan'] if x['kind'] == 'summarize')
        self.assertTrue(steward.dispatch(owner, item, action, policy, automatic=True))
        task = board.task_dict(core.q("SELECT * FROM tasks WHERE kind='summarize'", one=True))
        self.result['quality'].update(coverage='sparse')
        self.save()
        with patch.object(tasks.llm, 'summarize') as model:
            self.assertEqual(tasks.pi_summarize(task, None), {'skipped': 'sparse speech'})
            model.assert_not_called()
        core.q("UPDATE tasks SET state='failed'")
        self.enqueue('summarize', task['target'], 25, force=True, payload=task['payload'])
        retry = board.task_dict(core.q("SELECT * FROM tasks WHERE kind='summarize'", one=True))
        self.assertFalse(tasks._automatic_derivative(retry))

    def test_sparse_timed_tasks_use_current_part_index_and_check_again_before_writing(self):
        summary, chapters = self.derivative('summarize'), self.derivative('chapters')
        self.result['quality'].update(coverage='sparse')
        self.result['cues'] = [dict(start=i, end=i+.5, text=f'line {i}', speaker='Speaker A') for i in range(21)]
        self.result['segments'] = [[c['start'], c['end'], c['text']] for c in self.result['cues']]
        self.save()
        original = core.q('SELECT analysis FROM jobs', one=True)['analysis']
        with patch.object(tasks.llm, 'summarize_timed', return_value=True) as timed, \
                patch.object(tasks.llm, 'llm_json') as model, patch.object(tasks.llm, 'merge_tags_if_new'), \
                patch.object(tasks.threading, 'Thread'), patch.object(tasks.llm, 'clean_chapters', return_value=([], [])):
            self.assertEqual(tasks.pi_summarize(summary, None), {'skipped': 'sparse speech'})
            self.assertEqual(tasks.pi_chapters(chapters, None), {'skipped': 'sparse speech'})
            model.assert_not_called()
            timed.assert_not_called()
            read_input = tasks.llm.timed_transcript
            def reindex_after_read(*args):
                result = read_input(*args)
                with core.DB:
                    core.DB.execute("UPDATE seg SET text='Complete replacement ' || id")
                return result
            with patch.object(tasks.llm, 'timed_transcript', side_effect=reindex_after_read):
                self.assertEqual(tasks.pi_summarize(summary, None), {'skipped': 'sparse speech'})
            timed.assert_not_called()

            def replace_during_generation(*args, **kwargs):
                core.q("UPDATE seg SET text='[Speaker A] line ' || cast(t AS integer)")
                return {}
            model.side_effect = replace_during_generation
            self.assertEqual(tasks.pi_chapters(chapters, None), {'skipped': 'sparse speech'})
            model.assert_called_once()
            self.assertEqual(core.q('SELECT analysis FROM jobs', one=True)['analysis'], original)
            core.q("UPDATE seg SET text='Complete replacement ' || id")
            self.assertIn('summary', tasks.pi_summarize(summary, None))
            timed.assert_called_once()
            model.side_effect = None
            self.assertIn('chapters', tasks.pi_chapters(chapters, None))
            self.assertEqual(model.call_count, 2)

    def test_invalid_times_speaker_or_text_cannot_overwrite(self):
        for mutate in (lambda r: r['cues'][1].update(start=2),
                       lambda r: r['cues'][1].update(speaker='廖恒'),
                       lambda r: r.update(audio_seconds=20),
                       lambda r: r['segments'][0].__setitem__(2, 'invented')):
            result = copy.deepcopy(self.result)
            mutate(result)
            with self.assertRaises(ValueError):
                speech.save_result(self.task, result, self.media)
            self.assertEqual(self.subtitle.read_bytes(), b'original subtitles')
            self.assertEqual(core.q('SELECT speech FROM jobs', one=True)['speech'], '{}')

    def test_changed_media_rejected(self):
        self.media.write_bytes(b'replaced source')
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(self.subtitle.read_bytes(), b'original subtitles')

    def test_followup_keeps_original_source_stamp(self):
        task = dict(self.task, payload=json.dumps(self.task['payload']), worker='qa', updated=time.time())
        tasks.after_transcribe(task, self.result)
        payload = self.publish.call_args.kwargs['payload']
        self.assertEqual(payload['speech_stamp'], self.task['payload']['speech_stamp'])

    def test_unknown_and_overlap_stay_explicit_for_single_speaker_video(self):
        self.assertEqual(speech.labeled(dict(text='别人的插话', speaker='Unknown'), False), '[未确认] 别人的插话')
        self.assertEqual(speech.labeled(dict(text='同时说话', speaker='Overlap'), False), '[重叠发言] 同时说话')

    def test_database_failure_restores_previous_file_and_index(self):
        mutation = board.mutation
        @contextlib.contextmanager
        def failed_commit(**kwargs):
            with mutation(**kwargs) as db:
                yield db
                raise OSError('simulated durable commit failure')
        with patch.object(board, 'mutation', failed_commit), self.assertRaises(OSError):
            self.save()
        self.assertEqual(self.subtitle.read_bytes(), b'original subtitles')
        self.assertEqual(core.q('SELECT speech FROM jobs', one=True)['speech'], '{}')
        self.assertFalse(core.q("SELECT * FROM seg WHERE kind='job' AND ref=?", (self.jid,)))

    def test_structured_endpoint_owner_isolation_and_no_backup_leak(self):
        self.result['quality'].update(coverage='sparse', vad_seconds=2.4)
        self.save()
        def client(name, char):
            core.q('INSERT INTO users(name,pw,admin,created) VALUES(?,?,0,?)', (name, '', time.time()))
            core.q('INSERT INTO devices(id,user,ip,seen) VALUES(?,?,?,?)', (char * 32, name, '127.0.0.1', time.time()))
            c = core.app.test_client()
            c.set_cookie(web.DEVICE_COOKIE, char * 32)
            with c.session_transaction() as session:
                session['user'] = name
            return c
        alice, bob = client('alice', 'a'), client('bob', 'b')
        response = alice.get(f'/api/speech/{self.jid}/0')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['speech']['cues'], self.result['cues'])
        self.assertNotIn('previous_subtitle', response.text)
        self.assertEqual(bob.get(f'/api/speech/{self.jid}/0').status_code, 404)
        url = f'/api/jobs?only=1&ids={self.jid}&detail=1'
        with patch.object(library, 'media_info', return_value=[]):
            detail = alice.get(url).json['jobs'][0]
            self.assertEqual(detail['analysis']['speech']['0']['quality'], self.result['quality'])
            self.assertNotIn('speech', detail)
            self.assertNotIn('previous_subtitle', json.dumps(detail))
            self.assertEqual(bob.get(url).json['jobs'], [])
        web.privacy_set('user:alice', [], [self.jid])
        self.assertEqual(alice.get(f'/api/speech/{self.jid}/0').status_code, 404)
        self.assertEqual(alice.get(url).json['jobs'], [])


if __name__ == '__main__':
    unittest.main()

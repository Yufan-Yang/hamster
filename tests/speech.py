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
from shiguang import board, core, library, speech, tasks, web  # noqa: E402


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
        self.publish = self.stack.enter_context(patch.object(board, 'publish'))
        self.stack.enter_context(patch.object(board, 'drop_parent_result'))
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
        original_backup = track['previous_subtitle']
        self.assertTrue(self.save()['unchanged'])
        track = json.loads(core.q('SELECT speech FROM jobs', one=True)['speech'])['0']
        self.assertEqual(original_backup, track['previous_subtitle'])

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
        web.privacy_set('user:alice', [], [self.jid])
        self.assertEqual(alice.get(f'/api/speech/{self.jid}/0').status_code, 404)


if __name__ == '__main__':
    unittest.main()

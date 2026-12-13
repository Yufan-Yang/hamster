"""Subscription pause and resume against the real enqueue path and an isolated database."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('pause_source_fixtures', Path(__file__).with_name('sources.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import channels, core, migrations, pipeline  # noqa: E402


class PauseTests(unittest.TestCase):
    setUp = fixtures.SourceTests.setUp
    client = fixtures.SourceTests.client
    collection = fixtures.SourceTests.collection
    subscription = fixtures.SourceTests.subscription
    owner = 'user:alice'

    def sub(self, sid):
        return core.q('SELECT * FROM subs WHERE id=?', (sid,), one=True)

    def listing(self, *urls):
        return {'name': 'Updated channel', 'total': len(urls), 'avatar': '',
                'entries': [{'url': 'https://example.test/' + url, 'title': url} for url in urls]}

    def test_pausing_keeps_queued_jobs_seen_backfill_filter_and_next_run(self):
        sid = self.subscription()
        active_filter = json.dumps({'f':'title', 'op':'has', 'v':'lesson'})
        core.q('UPDATE subs SET filter=?,seen=?,backfill=10,everything=1 WHERE id=?',
               (active_filter, '["old"]', sid))
        jid = pipeline.add_job('https://example.test/queued', source=f'sub:{sid}', owner=self.owner)
        before = self.sub(sid)
        self.assertEqual(channels.next_check(before), before['checked'] + channels.SUB_INTERVAL)
        self.assertTrue(channels.set_paused(sid, True))
        self.assertFalse(channels.set_paused(sid, True))
        current = self.sub(sid)
        self.assertIsNone(channels.next_check(current))
        for key in ('checked','seen','backfill','filter','everything'):
            self.assertEqual(current[key], before[key], key)
        self.assertEqual(current['schedule_version'], before['schedule_version'] + 1)
        with patch.object(channels, 'list_channel') as listing:
            self.assertEqual(channels.check_sub(sid, everything=True), 0)
            listing.assert_not_called()
        self.assertEqual(core.q('SELECT status FROM jobs WHERE id=?', (jid,), one=True)[0], 'queued')
        core.DB.close()
        core.init_db()
        self.addCleanup(core.DB.close)
        self.assertEqual(self.sub(sid)['paused'], 1)

    def test_resume_checks_incrementally_and_keeps_duplicate_history(self):
        sid = self.subscription()
        listing = self.listing('new','old')
        old_key = core.link_key(listing['entries'][1]['url'])
        core.q('UPDATE subs SET seen=?,backfill=12 WHERE id=?', (json.dumps([old_key]), sid))
        channels.set_paused(sid, True)
        self.assertTrue(channels.set_paused(sid, False))
        self.assertIsNone(self.sub(sid)['checked'])
        self.assertIsNone(channels.next_check(self.sub(sid)))
        with patch.object(channels, 'list_channel', return_value=listing) as read:
            self.assertEqual(channels.check_sub(sid), 1)
            self.assertEqual(read.call_args.args[1], 30)
            self.assertEqual(channels.check_sub(sid), 0)
        before = self.sub(sid)
        self.assertFalse(channels.set_paused(sid, False))
        self.assertEqual(self.sub(sid)['checked'], before['checked'])
        job = core.q('SELECT title,backfill FROM jobs WHERE source=?', (f'sub:{sid}',))
        self.assertEqual([tuple(r) for r in job], [('new',0)])
        self.assertEqual(len(core.q('SELECT * FROM source_inbox_links WHERE source_id=?', (sid,))), 1)

    def test_worker_loop_ignores_paused_sources_and_expired_error_checks(self):
        paused = self.subscription()
        due = self.subscription(key='youtube:second')
        core.q("UPDATE subs SET checked=0,error='network' WHERE id=?", (paused,))
        core.q("UPDATE subs SET checked=NULL WHERE id=?", (due,))
        channels.set_paused(paused, True)
        with patch.object(channels, 'check_sub') as check, patch.object(channels.time, 'sleep', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                channels.sub_loop()
        self.assertEqual([call.args[0] for call in check.call_args_list], [due])

    def test_pause_and_resume_while_network_is_slow_discards_all_old_results_and_errors(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                sid = self.subscription(key='youtube:slow-' + str(fail))
                core.q('UPDATE subs SET seen=?,everything=1 WHERE id=?', ('["previous"]', sid))
                before = self.sub(sid)
                entered, release = threading.Event(), threading.Event()
                def delayed(*args):
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError('test failed to release listing')
                    if fail:
                        raise RuntimeError('superseded network error')
                    return self.listing('old-result')
                with patch.object(channels, 'list_channel', side_effect=delayed), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(channels.check_sub, sid)
                    try:
                        self.assertTrue(entered.wait(3))
                        channels.set_paused(sid, True)
                        channels.set_paused(sid, False)
                    finally:
                        release.set()
                    self.assertEqual(future.result(timeout=4), 0)
                after = self.sub(sid)
                self.assertIsNone(after['checked'])
                for field in ('name','seen','total','everything','error','backfill'):
                    self.assertEqual(after[field], before[field], field)
                self.assertFalse(core.q('SELECT id FROM jobs WHERE source=?', (f'sub:{sid}',)))

    def test_pause_at_enqueue_boundary_rolls_back_new_job_and_inbox(self):
        sid = self.subscription()
        original = pipeline.add_job_ex
        def interleave(*args, **kwargs):
            channels.set_paused(sid, True)
            return original(*args, **kwargs)
        with patch.object(channels, 'list_channel', return_value=self.listing('video')), \
                patch.object(pipeline, 'add_job_ex', side_effect=interleave):
            self.assertEqual(channels.check_sub(sid), 0)
        self.assertFalse(core.q('SELECT id FROM jobs'))
        self.assertFalse(core.q('SELECT id FROM source_inbox'))
        self.assertFalse(core.q('SELECT video_key FROM sub_scan_progress'))
        self.assertEqual(self.sub(sid)['seen'], '[]')

    def test_pause_between_two_enqueues_keeps_first_and_resume_completes_without_duplicate(self):
        sid = self.subscription()
        paused_after = []
        original = pipeline.add_job_ex
        def pause_after_first(*args, **kwargs):
            result = original(*args, **kwargs)
            if not paused_after:
                paused_after.append(result[0])
                channels.set_paused(sid, True)
            return result
        listing = self.listing('newer', 'older')
        with patch.object(channels, 'list_channel', return_value=listing):
            with patch.object(pipeline, 'add_job_ex', side_effect=pause_after_first):
                channels.check_sub(sid)
            jobs = core.q("SELECT id,title,status FROM jobs ORDER BY id")
            self.assertEqual([tuple(j) for j in jobs], [(paused_after[0], 'older', 'queued')])
            channels.set_paused(sid, False)
            channels.check_sub(sid)
            self.assertEqual(channels.check_sub(sid), 0)
        self.assertEqual([r[0] for r in core.q('SELECT title FROM jobs ORDER BY id')], ['older','newer'])
        self.assertEqual(core.q('SELECT count(*) FROM source_inbox_links', one=True)[0], 2)

    def test_manual_cancel_during_interrupted_backfill_survives_restart_and_resume(self):
        sid = self.subscription()
        core.q('UPDATE subs SET backfill=4 WHERE id=?', (sid,))
        listing = self.listing('newest','third','second','oldest')
        original = pipeline.add_job_ex
        admitted = []
        def stop_after_two(*args, **kwargs):
            result = original(*args, **kwargs)
            admitted.append(result[0])
            if len(admitted) == 2:
                channels.set_paused(sid, True)
            return result

        with patch.object(channels, 'list_channel', return_value=listing) as read:
            with patch.object(pipeline, 'add_job_ex', side_effect=stop_after_two):
                channels.check_sub(sid)
            self.assertEqual(len(admitted), 2)
            self.assertEqual(self.sub(sid)['seen'], '[]')
            self.assertEqual(self.alice.post(f'/api/jobs/{admitted[0]}/cancel').status_code, 200)
            core.DB.close()
            core.init_db()
            self.addCleanup(core.DB.close)
            channels.set_paused(sid, False)
            self.assertEqual(channels.check_sub(sid), 2)
            self.assertEqual([call.args[1] for call in read.call_args_list], [4,4])
            self.assertEqual(channels.check_sub(sid), 0)
        jobs = core.q('SELECT title,status,backfill FROM jobs ORDER BY id')
        self.assertEqual([tuple(row) for row in jobs], [('oldest','cancelled',1), ('second','queued',1),
                                                       ('third','queued',1), ('newest','queued',1)])
        self.assertEqual([row[0] for row in core.q('SELECT state FROM source_inbox')], ['read'] * 4)
        self.assertEqual(len(json.loads(self.sub(sid)['seen'])), 4)
        self.assertFalse(core.q('SELECT video_key FROM sub_scan_progress'))

    def test_refilter_remembers_its_own_cancellation_then_readds_when_rule_is_widened(self):
        sid = self.subscription()
        listing = self.listing('keep','skip')
        with patch.object(channels, 'list_channel', return_value=listing):
            self.assertEqual(channels.check_sub(sid), 2)
            original = pipeline.cancel_job
            def pause_after_refilter_cancel(*args, **kwargs):
                result = original(*args, **kwargs)
                channels.set_paused(sid, True)
                return result
            channels.set_filter(sid, {'f':'title','op':'not','v':'skip'})
            with patch.object(pipeline, 'cancel_job', side_effect=pause_after_refilter_cancel):
                channels.check_sub(sid)
            rows = core.q('SELECT title,status FROM jobs ORDER BY id')
            self.assertEqual([tuple(r) for r in rows], [('skip','cancelled'), ('keep','queued')])
            channels.set_filter(sid, None)
            channels.set_paused(sid, False)
            self.assertEqual(channels.check_sub(sid), 1)
            self.assertEqual(channels.check_sub(sid), 0)
        rows = core.q('SELECT title,status FROM jobs ORDER BY id')
        self.assertEqual([tuple(r) for r in rows], [('skip','cancelled'),('keep','queued'),('skip','queued')])
        self.assertFalse(core.q('SELECT video_key FROM sub_scan_progress'))

    def test_refilter_does_not_cancel_after_resume_or_after_job_started(self):
        original = pipeline.cancel_job
        for stale in (True, False):
            with self.subTest(stale=stale):
                sid = self.subscription(key='youtube:refilter-' + str(stale))
                slug = 'old-' + str(stale)
                jid = pipeline.add_job('https://example.test/' + slug, source=f'sub:{sid}', owner=self.owner)
                channels.set_filter(sid, {'f':'title', 'op':'has', 'v':'required'})
                def interleave(jid, **kwargs):
                    if stale:
                        channels.set_paused(sid, True)
                        channels.set_paused(sid, False)
                    else:
                        core.update(jid, status='downloading')
                    return original(jid, **kwargs)
                with patch.object(channels, 'list_channel', return_value=self.listing(slug)), \
                        patch.object(pipeline, 'cancel_job', side_effect=interleave):
                    self.assertEqual(channels.check_sub(sid), 0)
                state = core.q('SELECT status,cancel FROM jobs WHERE id=?',(jid,),one=True)
                self.assertEqual(tuple(state), ('queued' if stale else 'downloading', 0))
                self.assertEqual(self.sub(sid)['refilter'], int(stale))

    def test_pause_stops_remaining_bilibili_detail_lookups(self):
        sid = self.subscription(platform='bilibili', key='bilibili:123')
        channels.set_filter(sid, {'f':'title','op':'has','v':'part'})
        def pause_on_detail(url):
            channels.set_paused(sid, True)
            return None
        with patch.object(channels, 'list_channel', return_value=self.listing('part-a','part-b','part-c')), \
                patch.object(pipeline, 'bili_episode', side_effect=pause_on_detail) as detail:
            self.assertEqual(channels.check_sub(sid), 0)
            self.assertEqual(detail.call_count, 1)
        self.assertFalse(core.q('SELECT id FROM jobs'))

    def test_filter_saved_while_paused_keeps_last_check_until_resume(self):
        sid = self.subscription()
        checked = self.sub(sid)['checked']
        channels.set_paused(sid, True)
        channels.set_filter(sid, {'f':'title','op':'has','v':'lesson'})
        row = self.sub(sid)
        self.assertEqual((row['checked'],row['paused'],row['refilter']), (checked,1,1))
        channels.set_paused(sid, False)
        self.assertIsNone(self.sub(sid)['checked'])

    def test_late_success_cannot_overwrite_new_run_or_consume_full_backfill_request(self):
        sid = self.subscription()
        core.q("UPDATE subs SET everything=1 WHERE id=?", (sid,))
        stale = self.listing()
        stale['avatar'] = 'https://example.test/old.jpg'
        avatar_dir = self.path / 'avatars'
        def finish_newer(*args, **kwargs):
            channels.set_paused(sid, True)
            channels.set_paused(sid, False)
            core.q("UPDATE subs SET name='newer',checked=123,total=456 WHERE id=?", (sid,))
            return type('Response', (), {'ok':True, 'content':b'old picture'})()
        with patch.object(channels, 'list_channel', return_value=stale), patch.object(channels, 'AVATARS', avatar_dir), \
                patch.object(channels.requests, 'get', side_effect=finish_newer):
            self.assertEqual(channels.check_sub(sid), 0)
        after = self.sub(sid)
        self.assertEqual((after['name'], after['checked'], after['total'], after['everything']), ('newer',123,456,1))
        self.assertFalse(avatar_dir.exists())

    def test_upgrade_from_39_preserves_active_subscription_and_retry_schedule(self):
        sid = self.subscription()
        core.q("UPDATE subs SET seen='[\"old-video\"]' WHERE id=?", (sid,))
        core.q('DROP TRIGGER delete_sub_scan_progress')
        core.q('DROP TABLE sub_scan_progress')
        core.q('ALTER TABLE subs DROP COLUMN paused')
        core.q('ALTER TABLE subs DROP COLUMN schedule_version')
        core.q('PRAGMA user_version=39')
        migrations.run(core.DB)
        core.q("UPDATE subs SET error='retry' WHERE id=?", (sid,))
        row = self.sub(sid)
        self.assertEqual((row['paused'],row['schedule_version'],json.loads(row['seen'])), (0,0,['old-video']))
        self.assertFalse(core.q('SELECT video_key FROM sub_scan_progress'))
        self.assertEqual(channels.next_check(row), row['checked'] + channels.SUB_RETRY)


class PausePagingTests(unittest.TestCase):
    setUp = fixtures.SourceTests.setUp
    client = fixtures.SourceTests.client
    collection = fixtures.SourceTests.collection
    subscription = fixtures.SourceTests.subscription

    def session(self, on_page):
        session = Mock(wbi_key='fixture')
        def get(url, params, timeout):
            response = Mock(status_code=200, headers={'content-type': 'application/json'})
            if 'pn' in params:
                body = on_page(int(params['pn']))
            else:
                body = {'data': {'card': {'name': 'Catalogue', 'face': ''}}}
            response.status_code = body.get('code', 0) or 200
            response.json.return_value = body
            return response
        session.get.side_effect = get
        return session

    def test_pause_during_first_catalogue_page_stops_later_pages(self):
        sid = self.subscription(key='bilibili:123', platform='bilibili')
        pages = []
        def page(number):
            pages.append(number)
            if number == 1:
                channels.set_paused(sid, True)
            return {'code': 0, 'data': {'page': {'count': 90}, 'list': {'vlist': [{'bvid': 'BVfixture', 'title': 'fixture'}]}}}
        with patch.object(channels, 'bili_session', return_value=self.session(page)), patch.object(channels.time, 'sleep'):
            self.assertEqual(channels.check_sub(sid, everything=True), 0)
        self.assertEqual(pages, [1])
        self.assertEqual(tuple(core.q('SELECT paused,error,seen FROM subs WHERE id=?', (sid,), one=True)), (1, '', '[]'))
        self.assertFalse(core.q('SELECT 1 FROM jobs WHERE source=?', (f'sub:{sid}',)))

    def test_pause_and_resume_during_backoff_abandons_retry_and_stale_error(self):
        sid = self.subscription(key='bilibili:123', platform='bilibili')
        pages, waits = [], []
        def transient_page(number):
            pages.append(number)
            return {'code': 503}
        def interrupt_wait(seconds):
            waits.append(seconds)
            channels.set_paused(sid, True)
            channels.set_paused(sid, False)
        session = self.session(transient_page)
        with patch.object(channels, 'bili_session', return_value=session) as opened, \
                patch.object(channels.time, 'sleep', side_effect=interrupt_wait):
            self.assertEqual(channels.check_sub(sid, everything=True), 0)
        self.assertEqual(waits, [1])
        self.assertEqual(pages, [1])
        opened.assert_called_once()
        row = core.q('SELECT paused,checked,error FROM subs WHERE id=?', (sid,), one=True)
        self.assertEqual(tuple(row), (0, None, ''))


if __name__ == '__main__':
    unittest.main()

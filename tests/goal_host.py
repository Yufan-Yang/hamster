"""Real isolated DB, managed volume, task queue and silent synthetic media."""
from collections import namedtuple
import importlib.util
import json
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('host_fixtures', Path(__file__).with_name('playback_cache.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import board, core, goal_host as host, library, media_metadata  # noqa: E402

Disk = namedtuple('Disk', 'total used free')
GIB = 1 << 30


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires ffmpeg and ffprobe')
class Hosts(unittest.TestCase):
    setUpClass = classmethod(fixtures.PlaybackCacheTests.setUpClass.__func__)
    client = fixtures.PlaybackCacheTests.client
    collection = fixtures.PlaybackCacheTests.collection
    job = fixtures.PlaybackCacheTests.job

    def setUp(self):
        fixtures.PlaybackCacheTests.setUp(self)
        self.item = dict(id=self.jid, part=0, position=4, title='测试')
        self.items = [self.item]

    def test_diagnostics_missing_timeout_repeats_and_closed_scope(self):
        out = host.run('health', '', {}, {}, self.items)
        self.assertIn('证据', out['rows'][-1]['label'])
        self.assertIn('缺少', out['rows'][0]['detail'])
        self.assertIn('字节', out['rows'][2]['detail'])
        core.kv_set('health-audit:last', {'checked': time.time(), 'failures': [
            ['backend', 'TimeoutError with private URL'], ['backend', 'failed endpoint']]})
        out = host.run('health', '', {}, {}, self.items)
        self.assertIn('接口', out['summary'])
        self.assertNotIn('private', str(out))
        again = host.run('health', '', {}, out['memory'], self.items)
        self.assertEqual(again['memory'], out['memory'])
        self.assertIn('重复观测', again['summary'])
        core.kv_set('health-audit:last', {'checked': time.time(), 'failures': []})
        clean = host.run('health', '', {}, out['memory'], [])
        self.assertNotIn('播放恢复', clean['summary'])
        self.assertFalse(clean['memory'])
        with patch.object(core, 'MEDIA', self.media/'offline'):
            self.assertIn('不可用', host.run('health', '', {}, {}, [])['summary'])
            self.assertIn('不可用', host.run('space', '', {}, {}, [])['summary'])

    def test_recent_errors_preserve_only_the_last_timestamp_per_kind(self):
        for age in (60, 90, 86401):
            core.q("INSERT INTO incidents(sig,kind,title,last) VALUES(?, ?, 'internal name', ?)",
                   (str(age), 'backend' if age < 86400 else 'assets', time.time()-age))
        report = host.run('health', '', {}, {}, [])
        history = next(r['detail'] for r in report['rows'] if '24 小时' in r['label'])
        self.assertEqual(history.count('接口'), 1)
        self.assertNotIn('静态', history)
        self.assertNotIn('internal name', str(report))

    def test_backlog_honors_not_before(self):
        now = time.time()
        for target, date in [('old', now), ('later', now+120)]:
            core.q("""INSERT INTO tasks(kind,target,state,created,not_before,updated)
                      VALUES('compat_video',?,'queued',?,?,?)""", (target, now-900, date, now))
        out = host.run('health', '', {}, {}, [])
        self.assertIn('积压', out['summary'])
        self.assertIn('1 项等待', str(out))

    def test_read_only_estimate_hardlinks_symlinks_active_and_original(self):
        library.PLAY_CACHE.mkdir(parents=True)
        valid = library.browser_cache_path('a'*64)
        valid.write_bytes(b'cached')
        library.browser_cache_path('b'*64, True).symlink_to(self.source)
        library.browser_cache_path('c'*64).hardlink_to(valid)
        library.browser_cache_path('d'*64).write_bytes(b'cached once')
        (library.PLAY_CACHE / ('e'*64 + '.listen.part.mp4')).write_bytes(b'active')
        before = [(p.name, p.lstat().st_ino) for p in sorted(library.PLAY_CACHE.iterdir())]
        core.q("INSERT INTO jobs(url,status) VALUES('https://example.test','queued')")
        with patch.object(host, '_disk', return_value=Disk(10*GIB, 4*GIB, 6*GIB)):
            unknown = host.run('space', '预留5GB', {}, {}, [])
            self.assertIn('未知', unknown['summary'])
            core.q("INSERT INTO usage(ts,kind,amount) VALUES(?, 'download', ?)", (time.time(), 3*GIB))
            result = host.run('space', '预留 5 GB', {}, {}, [])
            self.assertIn('2.0GB', result['summary'])
            self.assertEqual(host._reserve('请预留5GB空间'), 5*GIB)
            self.assertIn('1 个音轨', str(result))
            self.assertIn('11B', str(result))
        self.assertEqual(before, [(p.name, p.lstat().st_ino) for p in sorted(library.PLAY_CACHE.iterdir())])
        self.assertEqual(self.source.read_bytes(), self.video.read_bytes())

    def test_preflight_flag_must_be_boolean_and_dispatch_defers_under_load_or_low_space(self):
        for config in ({}, {'allow_prepare': 'false'}, {'allow_prepare': 1}):
            result = host.run('prepare', '手机后台听', config, {}, self.items)
            self.assertIn('需生成', str(result))
        with patch.object(host, '_disk', return_value=Disk(10*GIB, 10*GIB, 1)):
            result = host.run('prepare', '后台听', {'allow_prepare': True, 'authorized': lambda: True}, {}, self.items)
            self.assertIn('不足', str(result))
        core.q("INSERT INTO watch(owner,job_id,updated) VALUES('user:alice',?,?)", (self.jid,time.time()))
        result = host.run('prepare', '后台听', {'allow_prepare': True, 'authorized': lambda: True}, {}, self.items)
        self.assertIn('播放优先', str(result))
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='browser_remux'"))

    def test_pause_before_publish_and_absent_callback_fail_closed(self):
        for config in ({'allow_prepare': True}, {'allow_prepare': True, 'authorized': lambda: False}):
            result = host.run('prepare', '后台听', config, {}, self.items)
            self.assertIn('停止准备', str(result))
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='browser_remux'"))

    def test_verification_bound_to_media_version_after_real_worker_and_replay(self):
        result = host.run('prepare', '预检手机播放', {}, {}, self.items)
        self.assertIn('1/1', result['summary'])
        self.assertIn('手机端待实测', result['summary'])
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='browser_remux'"))
        with patch.object(host, '_disk', return_value=Disk(10*GIB, GIB, 9*GIB)):
            for _ in range(2):
                result = host.run('prepare', '后台听', {'allow_prepare': True, 'authorized': lambda: True}, {}, self.items)
                self.assertIn('0/1', result['summary'])
        self.assertEqual(len(core.q("SELECT * FROM tasks WHERE kind='browser_remux'")), 1)
        task = board.claim_task('test-goal', ['browser_remux'])
        board.run_claimed(task, 'test-goal')
        result = host.run('prepare', '后台听', {'allow_prepare': True, 'authorized': lambda: True}, {}, self.items)
        self.assertIn('1/1', result['summary'])
        self.assertIn('音轨已验证', str(result))
        self.assertIsNone(board.claim_task('test-goal', ['browser_remux']))
        with media_metadata.source_file(self.source) as source:
            output = library.browser_cache_path(source['version'], True)
        output.write_bytes(b'corrupt')
        self.assertIn('0/1', host.run('prepare', '后台听', {}, {}, self.items)['summary'])
        output.unlink()
        output.symlink_to(self.source)
        self.assertIn('0/1', host.run('prepare', '后台听', {}, {}, self.items)['summary'])
        self.source.write_bytes(self.video.read_bytes())
        self.assertIn('需生成', str(host.run('prepare', '后台听', {}, {}, self.items)))

    def test_authorized_queue_is_bound_to_owner_and_active_goal(self):
        body = {'kind': 'prepare', 'ids': [self.jid], 'goal': '路上手机听课', 'allow_prepare': True}
        self.assertEqual(self.bob.post('/api/goals', json=body).status_code, 403)
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='goal_check'"))
        response = self.alice.post('/api/goals', json=body)
        self.assertEqual(response.status_code, 201, response.data)
        task = board.claim_task('test-prepare', ['goal_check'])
        with patch.object(host, '_disk', return_value=Disk(10*GIB, GIB, 9*GIB)):
            board.run_claimed(task, 'test-prepare')
        report = self.alice.get('/api/goals').get_json()['goals'][0]
        self.assertFalse(report['error'])
        self.assertIn('队列', str(report['result']))
        self.assertEqual(len(core.q("SELECT 1 FROM tasks WHERE kind='browser_remux'")), 1)
        self.assertFalse(self.bob.get('/api/goals').get_json()['goals'])

    def test_admin_reports_not_dispatched_or_visible_to_regular_users(self):
        for kind in ('health', 'space'):
            body = {'kind': kind, 'ids': [], 'goal': '检查'}
            self.assertEqual(self.alice.post('/api/goals', json=body).status_code, 403)
            created = self.admin.post('/api/goals', json=body)
            self.assertEqual(created.status_code, 201, created.data)
            task = board.claim_task('test-admin', ['goal_check'])
            board.run_claimed(task, 'test-admin')
            result = self.admin.get('/api/goals').get_json()['goals']
            report = next(row for row in result if row['id'] == created.get_json()['id'])
            self.assertFalse(report['error'])
            self.assertTrue(report['result']['rows'])
            self.assertFalse(self.alice.get('/api/goals').get_json()['goals'])

    def test_invalid_path_not_probed(self):
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(self.video)]), self.jid))
        with patch.object(media_metadata, 'inspect_file', side_effect=AssertionError('unmanaged file read')):
            result = host.run('prepare', '视频', {'allow_prepare': True}, {}, self.items)
        self.assertIn('无法核验', str(result))
        self.assertNotIn(str(self.video), str(result))


if __name__ == '__main__':
    unittest.main()

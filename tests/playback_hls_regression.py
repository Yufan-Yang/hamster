"""Versioned HLS preserves source bytes, range access and the original permissions."""
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crawl_home_search as fixtures  # noqa:E402
from shiguang import board, core, library, playback_cache as cache, web  # noqa:E402


class CacheTests(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def source(self):
        for target, key, value in ((core, 'MEDIA', self.path), (library, 'PLAY_CACHE', self.path / '.cache/play')):
            mock = patch.object(target, key, value)
            mock.start()
            self.addCleanup(mock.stop)
        jid = self.job('user:alice', 'Long lesson')
        source = self.path / 'video.mp4'
        source.write_bytes(struct.pack('>I4s', 16, b'ftyp') + b'12345678' + struct.pack('>I4s', 16, b'moov') + b'12345678')
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(source)]), jid))
        return jid, source

    def artifact(self, source):
        key = cache.signature(source)
        folder = cache.cache_root() / key
        folder.mkdir(parents=True)
        (folder / 'source.json').write_text(json.dumps({'signature': key}))
        (folder / 'index.m3u8').write_text('#EXTM3U\n#EXT-X-MAP:URI="media.mp4",BYTERANGE="8@0"\n#EXTINF:6,\n#EXT-X-BYTERANGE:8@8\nmedia.mp4\n#EXT-X-ENDLIST\n')
        (folder / 'media.mp4').write_bytes(b'0123456789abcdef')
        return key, folder

    def test_signed_manifest_and_ranges_work_without_cookies_even_externally(self):
        jid, source = self.source()
        key, _ = self.artifact(source)
        token = self.alice.get('/api/jobs', query_string={'only': 1, 'ids': jid}).json['jobs'][0]['media'][0]['src'].split('t=', 1)[1].split('&')[0]
        client = core.app.test_client()
        base = f'/hls/{jid}/0/{key}'
        external = {'SERVER_PORT': str(web.EXTERNAL_PORT)}
        manifest = client.get(base + '/index.m3u8?t=' + token, environ_overrides=external)
        self.assertEqual(manifest.status_code, 200)
        self.assertIn('mpegurl', manifest.content_type)
        self.assertIn(f'{base}/media.mp4?t={token}', manifest.text)
        self.assertNotIn('http://', manifest.text)
        media_url = next(line for line in manifest.text.splitlines() if line.startswith('/hls/'))
        response = client.get(media_url, headers={'Range': 'bytes=8-11'}, environ_overrides=external)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b'89ab')
        self.assertEqual(response.headers['Content-Range'], 'bytes 8-11/16')
        response.close()
        self.assertEqual(self.bob.get(base + '/index.m3u8').status_code, 404)
        self.assertEqual(client.get(base + '/media.mp4?t=0.bad').status_code, 404)
        before = source.read_bytes()
        with self.alice.get(f'/play/{jid}/0') as original:
            self.assertEqual(original.data, before)
        core.q('DELETE FROM jobs WHERE id=?', (jid,))
        self.assertEqual(client.get(media_url).status_code, 404)

    def test_source_change_and_symlink_never_serve_other_bytes_at_old_url(self):
        jid, source = self.source()
        key, folder = self.artifact(source)
        url = f'/hls/{jid}/0/{key}/media.mp4'
        source.write_bytes(source.read_bytes() + b'changed')
        self.assertIsNone(cache.ready(source))
        self.assertEqual(self.alice.get(url).status_code, 409)
        self.assertEqual(self.alice.get(f'/hls/{jid}/0/{key}/source.json').status_code, 404)
        (folder / 'media.mp4').unlink()
        (folder / 'media.mp4').symlink_to(source)
        self.assertIsNone(cache.ready(source))
        with self.assertRaisesRegex(ValueError, '变化'):
            cache.build(source, key)

    def test_background_schedule_dedup_and_metadata_keeps_original_source(self):
        jid, source = self.source()
        with patch.object(cache, 'LARGE_INDEX', 8):
            cache.schedule(jid)
            cache.schedule(jid)
        self.assertEqual(core.q("SELECT COUNT(*) n FROM tasks WHERE kind='prepare_playback'", one=True)['n'], 1)
        key, _ = self.artifact(source)
        with patch.object(library, 'duration_of', return_value=120), patch.object(library, 'vcodec_of', return_value='h264'):
            info = self.alice.get('/api/jobs', query_string={'only': 1, 'ids': jid}).json['jobs'][0]['media'][0]
        self.assertTrue(info['src'].startswith(f'/play/{jid}/0?'))
        self.assertIn(key, info['hls_src'])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg needed for real packet-copy test')
    def test_real_builder_preserves_packets_and_cancellation_does_not_publish(self):
        _, source = self.source()
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=64x64:rate=10',
                        '-f', 'lavfi', '-i', 'sine=frequency=500', '-t', '2', '-c:v', 'libx264', '-g', '10', '-c:a', 'aac', str(source)], check=True)
        key = cache.signature(source)
        def cancelled(_):
            return False
        with self.assertRaises(board.LostLease):
            cache.build(source, key, cancelled)
        self.assertIsNone(cache.ready(source))
        cache.build(source, key)
        target = cache.cache_root() / key / 'media.mp4'
        def packet_hashes(path, stream):
            raw = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', stream, '-show_packets',
                                           '-show_data_hash', 'sha256', '-show_entries', 'packet=data_hash', '-of', 'json', str(path)])
            return [p['data_hash'] for p in json.loads(raw)['packets']]
        self.assertEqual(packet_hashes(source, 'v'), packet_hashes(target, 'v'))
        self.assertEqual(packet_hashes(source, 'a'), packet_hashes(target, 'a'))
        self.assertEqual(cache.index_size(source) > 8, True)
        self.assertEqual(cache.ready(source), key)
        self.assertFalse(list(cache.cache_root().glob('.building-*')))


if __name__ == '__main__':
    unittest.main()

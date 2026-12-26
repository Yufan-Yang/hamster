"""Subtitle ownership across parts, separate jobs and signed playback grants."""
import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('subtitle_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import board, core, learning_map, library, pipeline, steward, tasks  # noqa: E402


class SubtitleBinding(unittest.TestCase):
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def setUp(self):
        fixtures.HomeSearchTests.setUp(self)
        self.media = self.path / 'media'
        self.media.mkdir()
        for target, name, value in ((core, 'MEDIA', self.media), (library, '_listings', {})):
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def video(self, *names, owner='user:alice'):
        paths = [self.media / name for name in names]
        for path in paths:
            path.write_bytes(b'synthetic media')
        jid = self.job(owner, names[0])
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps(list(map(str, paths))), jid))
        return jid

    def subtitle(self, name, text):
        path = self.media / name
        path.write_text(f'1\n00:00:01,000 --> 00:00:02,000\n{text}\n')
        return path

    def item(self, jid):
        response = self.alice.get('/api/jobs', query_string={'only': 1, 'ids': jid})
        self.assertEqual(response.status_code, 200)
        return response.json['jobs'][0]['media'][0]

    def index(self, jid, part=0):
        task = dict(id=123, target=f'job:{jid}:{part}', priority=0, payload=dict(job=jid, part=part))
        with patch.object(board, 'publish'), patch.object(learning_map, 'schedule'):
            return tasks.pi_index_subs(task, lambda *_: True)

    def indexed(self, jid):
        return [tuple(row) for row in core.q(
            "SELECT part,text FROM seg WHERE kind='job' AND ref=? AND src='字幕' ORDER BY part,t", (jid,))]

    def test_longest_stem_handles_dots_literal_glob_characters_audio_and_language_tags(self):
        files = ['[Talk].mp4', '[Talk].02.MKV', '[Talk].02.cut.m4a']
        self.video(*files)
        for side in ('[Talk].srt', '[Talk].ai-zh.VTT', '[Talk].en-orig.srt', '[Talk].02.zh.srt',
                     '[Talk].02.cut.ja.forced.srt', '[Talk]2.srt', '[Talk].02.ass'):
            self.subtitle(side, side)
        items = library.playable({'files': [str(self.media / name) for name in files]})
        self.assertEqual([[Path(x).name for x in item['subs']] for item in items], [
            ['[Talk].ai-zh.VTT', '[Talk].en-orig.srt', '[Talk].srt'],
            ['[Talk].02.zh.srt'], ['[Talk].02.cut.ja.forced.srt']])
        self.assertEqual(library.sub_lang(items[0]['subs'][-1], '[Talk]'), '')
        self.assertEqual(library.sub_lang(items[2]['subs'][0], '[Talk].02.cut'), 'ja.forced')
        self.assertEqual(library.bilingual_pair(items[0]), tuple(items[0]['subs'][:2]))

    def test_signed_grant_and_bilingual_track_never_read_a_siblings_subtitle(self):
        jid = self.video('Talk.mp4')
        self.video('Talk.02.mp4', owner='user:bob')
        self.subtitle('Talk.02.zh.srt', 'other account')
        self.subtitle('Talk.en.srt', 'English')
        self.subtitle('Talk.zh.srt', '中文')
        item = self.item(jid)
        self.assertEqual(item['subs'], ['en', 'zh'])
        guest = core.app.test_client()
        for url in [*item['subsrc'], item['bilingual']]:
            response = guest.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('other account', response.get_data(as_text=True))
            self.assertEqual(self.bob.get(url).status_code, 404)
        self.assertEqual(guest.get(item['subsrc'][0].replace('/0?', '/2?')).status_code, 404)

    def test_arriving_sibling_invalidates_cached_binding_and_preserves_old_index(self):
        jid = self.video('Talk.mp4')
        self.subtitle('Talk.02.zh.srt', 'second')
        old_url = self.item(jid)['subsrc'][0]
        stamp = self.media.stat().st_mtime_ns
        self.video('Talk.02.mp4', owner='user:bob')
        os.utime(self.media, ns=(stamp, stamp + 1_000_000_000))
        self.assertEqual(core.app.test_client().get(old_url).status_code, 404)
        self.assertEqual(self.item(jid)['subs'], [])
        core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,1,'字幕','original')", (jid,))
        self.assertEqual(self.index(jid), {'lines': 0})
        self.assertEqual(self.indexed(jid), [(0, 'original')])
        self.assertEqual(steward._subtitle_sources(self.media / 'Talk.mp4'), [])

    def test_index_steward_and_download_summary_agree_for_multiple_parts(self):
        jid = self.video('Talk.mp4', 'Talk.02.mp4')
        self.subtitle('Talk.02.zh.srt', 'second')
        self.subtitle('Talk2.srt', 'unrelated')
        first = self.media / 'Talk.mp4'
        self.assertEqual(pipeline._download_transcript(first), (None, ''))
        self.subtitle('Talk.zh.srt', 'first')
        for part, stem, text in ((0, 'Talk', 'first'), (1, 'Talk.02', 'second')):
            media = self.media / (stem + '.mp4')
            self.assertEqual(self.index(jid, part)['file'], stem + '.zh.srt')
            self.assertEqual([Path(x[0]).name for x in steward._subtitle_sources(media)], [stem + '.zh.srt'])
            self.assertEqual(pipeline._download_transcript(media), (text, '(from subtitles .zh.srt)'))
        self.assertEqual(self.indexed(jid), [(0, 'first'), (1, 'second')])
        task = dict(priority=0, payload=dict(owner='user:alice', job=jid, part=0))
        with patch.object(learning_map, 'schedule'):
            steward.import_subtitles(task, lambda *_: True)
        self.assertEqual(core.q('SELECT transcript FROM jobs WHERE id=?', (jid,), one=True)[0], 'first')

    def test_invalid_or_unsafe_track_cannot_replace_existing_index(self):
        jid = self.video('Talk.mp4')
        side = self.subtitle('Talk.srt', 'original')
        self.assertEqual(self.index(jid)['lines'], 1)
        stamp = side.stat()
        side.write_text('missing timestamps')
        os.utime(side, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.index(jid)['lines'], 0)
        side.unlink()
        side.symlink_to(self.subtitle('Other.srt', 'unrelated'))
        with self.assertRaises(ValueError):
            self.index(jid)
        self.assertEqual(self.indexed(jid), [(0, 'original')])
        self.assertEqual(pipeline._download_transcript(self.media / 'Talk.mp4'), (None, ''))

    def test_recheck_binding_before_publishing_index_when_new_media_arrives_during_read(self):
        jid = self.video('Talk.mp4')
        self.subtitle('Talk.02.zh.srt', 'other')
        core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,1,'字幕','original')", (jid,))

        def late_sibling(*_):
            (self.media / 'Talk.02.mp4').write_bytes(b'late arrival')
            return [(1, 'other')]

        with patch.object(library, '_cues', side_effect=late_sibling), self.assertRaisesRegex(ValueError, '已变化'):
            self.index(jid)
        self.assertEqual(self.indexed(jid), [(0, 'original')])


if __name__ == '__main__':
    unittest.main()

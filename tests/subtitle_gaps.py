"""Subtitle gaps must survive repeated utterances and rolling-caption cleanup."""
import ast
import functools
from pathlib import Path
import re
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
tree = ast.parse((ROOT / 'shiguang/library.py').read_text())
scope = {'Path': Path, 're': re, 'functools': functools}
exec(compile(ast.Module(body=[n for n in tree.body
                             if isinstance(n, ast.FunctionDef) and n.name in ('srt_cues', '_cues')],
                        type_ignores=[]), 'shiguang/library.py', 'exec'), scope)


class SubtitleGaps(unittest.TestCase):
    def cues(self, *rows):
        text = '\n\n'.join(f'{i}\n{a} --> {b}\n{line}'
                           for i, (a, b, line) in enumerate(rows, 1))
        return scope['srt_cues']('unused.srt', text=text)

    def test_identical_words_across_music_remain_separate(self):
        self.assertEqual(self.cues(('00:00:01,000', '00:00:03,000', '是的'),
                                   ('00:00:15,000', '00:00:17,000', '是的')),
                         [[1, 3, '是的'], [15, 17, '是的']])

    def test_rolling_identical_captions_merge(self):
        self.assertEqual(self.cues(('00:00:01,000', '00:00:04,000', '你好'),
                                   ('00:00:03,000', '00:00:05,000', '你好')),
                         [[1, 5, '你好']])

    def test_nested_duplicate_cannot_shorten_caption(self):
        self.assertEqual(self.cues(('00:00:01,000', '00:00:05,000', '你好'),
                                   ('00:00:02,000', '00:00:03,000', '你好')),
                         [[1, 5, '你好']])

    def test_different_speakers_keep_music_gap(self):
        self.assertEqual(self.cues(('00:00:01,000', '00:00:03,000', 'A 的观点'),
                                   ('00:00:15,000', '00:00:17,000', 'B 的观点')),
                         [[1, 3, 'A 的观点'], [15, 17, 'B 的观点']])

    def test_search_and_summary_index_keep_repeated_words_after_music(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.srt'
            path.write_text('1\n00:00:01,000 --> 00:00:03,000\n是的\n\n2\n00:00:15,078 --> 00:00:17,000\n是的\n')
            self.assertEqual(scope['_cues'](str(path), path.stat().st_mtime), [(1, '是的'), (15.078, '是的')])


if __name__ == '__main__':
    unittest.main()

"""Local pause corrections with synthetic clocks only. No model packages or media needed."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mac'))
from speech_engine import cue_rows, refine_pauses, restore_aligned_text  # noqa: E402


def word(text, start, end):
    return dict(text=text, start=start, end=end, speaker='Unknown', assignment='low_activity', _window=1)


class PauseRefinement(unittest.TestCase):
    def setUp(self):
        self.words = [word('甲', 2.48, 2.72), word('乙', 3.95, 4.15), word('丙，', 4.56, 4.8),
                      word('丁', 4.8, 5.6), word('戊。', 5.6, 5.84), word('己', 7.16, 7.32)]
        self.spans = [(2, 5), (5.4, 8)]
        self.probs = [[0.] * 4 for _ in range(125)]
        self.onsets = [5.424] * 9
        self.ends = [5.584] * 9
        self.calls = []

    def tail(self):
        tokens = [dict(text='丁', start=5.064, end=5.224), dict(text='庚', start=5.544, end=5.544)]
        merged, = restore_aligned_text('丁庚，', tokens, 0, (2, 8), self.spans)
        self.assertTrue(merged['_untimed_tail'])
        self.words[3].update(merged)
        self.words[4].update(start=6.5, end=6.7)

    def align(self, text, start, end):
        index = len(self.calls)
        self.calls.append((start, end))
        times = {w['text'][0]: (w['start'], w['end']) for w in self.words}
        if self.words[3].get('_untimed_tail'):
            times.update(丁=(5.024, 5.264), 庚=(5.504, self.ends[index]))
        else:
            times['丁'] = self.onsets[index], self.ends[index]
        return [dict(text=c, start=times[c][0] - start, end=times[c][1] - start)
                for c in text if c.isalnum()], start

    def check(self, **changes):
        expected = copy.deepcopy(self.words)
        expected[3].update(changes)
        self.assertEqual(refine_pauses(self.words, self.spans, self.probs, self.align, 10), int(bool(changes)))
        self.assertEqual(self.words, expected)

    def test_one_outlier_and_no_change_to_text_or_speaker(self):
        self.onsets[-1] = 4.8
        self.check(start=5.424)
        self.assertEqual(len(set(self.calls)), 9)
        self.assertTrue(all(0 <= a < b <= 10 and b - a <= 8 for a, b in self.calls))

    def test_weak_or_dispersed_votes_do_not_shift_a_word(self):
        self.onsets[:2] = [4.8] * 2
        self.check()
        self.calls.clear()
        self.onsets[:2] = [5.36, 5.52]
        self.ends[1] = 5.60
        self.check()

    def test_long_syllable_across_fading_activity_requires_unanimous_side(self):
        self.spans = [(2, 5.48), (6.04, 8)]
        self.words[3]['end'] = 6.32
        self.words[4].update(start=6.32, end=6.52)
        self.probs[70][0] = .21
        self.onsets, self.ends = [6.08] * 9, [6.32] * 9
        self.onsets[1] = 4.80
        self.check()
        self.onsets[1] = 6.08
        self.calls.clear()
        self.check(start=6.08)

    def test_pre_pause_syllable_keeps_latest_supported_ending(self):
        self.spans = [(2, 5.48), (6.04, 8)]
        self.words[3]['end'] = 6.32
        self.words[4].update(start=6.32, end=6.52)
        self.probs[70][0] = .15
        self.onsets, self.ends = [4.8] * 9, [4.88] * 5 + [4.8] * 4
        self.ends[1] = 6.32
        self.check()
        self.ends[1] = 5.08
        self.calls.clear()
        self.check(end=5.08)

    def test_two_characters_need_unanimous_support_to_end_before_a_pause(self):
        self.words[2].update(end=4.6)
        self.words[3].update(start=4.6, text='丁庚')
        for conflicting in (True, False):
            calls = []
            def align(text, start, end):
                calls.append(start)
                times = {w['text'][0]: (w['start'], w['end']) for w in self.words}
                times['丁'] = (4.6, 4.68)
                times['庚'] = (4.68, 5.48 if conflicting and len(calls) == 4 else 4.76)
                return [dict(text=c, start=times[c][0] - start, end=times[c][1] - start)
                        for c in text if c.isalnum()], start

            changed = refine_pauses(self.words, self.spans, self.probs, align, 10)
            self.assertEqual(changed, int(not conflicting))
            self.assertEqual(self.words[3]['end'], 5.6 if conflicting else 4.76)

    def test_short_word_at_a_window_boundary_does_not_preview_the_next_phrase(self):
        first = dict(word('甲', 4.40, 4.824), _window=1)
        second = dict(word('乙，', 5.192, 5.272), _window=2)
        third = dict(word('丙', 5.352, 5.432), _window=2)
        spans = [(4, 5), (5.272, 8)]
        rows = cue_rows([first, second, third], spans=spans)
        self.assertEqual([(v['start'], v['end'], v['text']) for v in rows],
                         [(4.40, 4.824, '甲'), (5.192, 5.432, '乙，丙')])
        self.assertEqual(len(cue_rows([first, dict(second, _window=1)], spans=spans)), 1)

    def test_no_inference_on_conflicting_or_unconfirmed_evidence(self):
        for edit in (lambda: self.probs[64].__setitem__(0, .12),
                     lambda: self.probs[69].__setitem__(slice(0, 2), [.82, .74]),
                     lambda: self.words[2].update(speaker='Overlap'),
                     lambda: (self.words[2].update(speaker='Speaker A'), self.words[4].update(speaker='Speaker B')),
                     lambda: self.words[3].update(speaker='Speaker A', assignment='model'),
                     lambda: self.words[3].update(assignment='unconfirmed_voice'),
                     lambda: self.words[2].update(_window=0),
                     lambda: self.words[3].update(timing='vad'),
                     lambda: self.probs.pop(),
                     lambda: self.spans.clear()):
            with self.subTest(edit=edit):
                self.setUp()
                edit()
                self.check()
                self.assertFalse(self.calls)

    def test_invalid_alignment_or_transcript_cannot_change_original(self):
        for bad in (lambda items: items.pop(), lambda items: items[0].update(text='异'),
                    lambda items: items[0].update(start=float('nan')),
                    lambda items: items[0].update(end=1000)):
            def broken(text, start, end):
                items, offset = self.align(text, start, end)
                bad(items)
                return items, offset

            expected = copy.deepcopy(self.words)
            self.assertEqual(refine_pauses(self.words, self.spans, self.probs, broken, 10), 0)
            self.assertEqual(self.words, expected)

    def test_keep_both_syllables_and_only_extend_proven_untimed_tail(self):
        self.tail()
        self.ends[:3] = [5.504] * 3
        self.check(end=5.584)

    def test_no_extension_without_marker_or_consensus_or_across_next_word(self):
        self.tail()
        del self.words[3]['_untimed_tail']
        self.check()
        self.assertFalse(self.calls)
        self.tail()
        self.ends[:4] = [5.504] * 4
        self.check()
        self.calls.clear()
        self.ends = [5.584] * 9
        self.words[4]['start'] = 5.56
        self.check()

    def test_malformed_retries_have_bounded_cost(self):
        words, spans = [], []
        for shift in range(0, 60, 10):
            words.extend(dict(w, start=w['start'] + shift, end=w['end'] + shift, _window=shift)
                         for w in self.words)
            spans.extend((a + shift, b + shift) for a, b in self.spans)
        align = Mock(side_effect=lambda _, start, end: ([], start))
        self.assertEqual(refine_pauses(words, spans, self.probs * 6, align, 60), 0)
        self.assertEqual(align.call_count, 2)

    def test_punctuation_with_partial_gap_preserves_word_edges(self):
        for gap, a, b, c, d in [(1.624, .584, .824, 1.384, 1.624), (1.432, .904, 1.144, 1.464, 1.704),
                                (1.304, .28, .68, 1., 1.16), (1.592, .696, 1.176, 1.256, 1.416),
                                (1.368, .664, .904, 1.304, 1.384)]:
            with self.subTest(gap=gap):
                left, right = word('一，', a, b), word('二', c, d)
                spans = [(0, 1), (gap, 2)]
                rows = cue_rows([left, right], spans=spans)
                self.assertEqual([(r['start'], r['end']) for r in rows], [(a, b), (c, d)])
                self.assertEqual(len(cue_rows([left, right])), 1)
                left['text'] = '一'
                self.assertEqual(len(cue_rows([left, right], spans=spans)), 1)


if __name__ == '__main__':
    unittest.main()

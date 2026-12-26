"""Offline regressions for silence, context overlap and uncertain speaker evidence."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

from ai_routing import load_functions

spec = importlib.util.spec_from_file_location('engine', Path(__file__).resolve().parents[1] / 'mac/speech_engine.py')
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class SpeechTiming(unittest.TestCase):
    def test_overlong_context_may_only_cover_one_complete_short_utterance(self):
        window = dict(start=8, end=9.65, left=2.29, right=10.29)
        word = dict(text='甲', start=6.77, end=10.13)
        def place(rows, spans):
            return list(engine.window_words(rows, window, spans, 12))
        interval = [(8, 9.65)]
        self.assertEqual(place([word], interval), [dict(text='甲', start=8, end=9.65, timing='vad')])
        for rows, spans in (([word], []), ([word], [(8, 8.7), (9, 9.65)]),
                            ([word, word], interval), ([dict(word, start=1)], interval),
                            ([dict(word, end=9.6)], interval), ([dict(word, end=11)], interval)):
            with self.subTest(rows=rows, spans=spans), self.assertRaisesRegex(ValueError, 'outside'):
                place(rows, spans)

    def test_short_vad_pause_keeps_later_words_out_of_the_first_cue(self):
        words = [dict(text='上句', start=15.08, end=16.04), dict(text='下句', start=16.68, end=17)]
        self.assertEqual(len(engine.cue_rows(words)), 1)
        rows = engine.cue_rows(words, spans=[(15, 16.248), (16.616, 17.1)])
        self.assertEqual([(r['start'],r['end'],r['text']) for r in rows],
                         [(15.08, 16.04, '上句'), (16.68, 17, '下句')])
        # The aligner's word edge can hang into the silence by a few frames.
        rows = engine.cue_rows([dict(words[0], end=16.32), dict(words[1], start=16.52)],
                               spans=[(15, 16.248), (16.616, 17.1)])
        self.assertEqual((rows[0]['end'], rows[1]['start']), (16.248, 16.616))

    def test_continuous_speech_has_bounded_lookahead_and_exact_text(self):
        words = [dict(text=str(i), start=i, end=i+1) for i in range(10)]
        rows = engine.cue_rows(words, spans=[(0, 10)])
        self.assertEqual([(r['start'], r['end'], r['text']) for r in rows],
                         [(0, 5, '01234'), (5, 10, '56789')])

    def test_music_is_not_removed_from_original_clock(self):
        windows = engine.speech_windows([[1, 5], [25, 30]], 40)
        self.assertEqual([(w['start'], w['end']) for w in windows], [(1, 5), (25, 30)])
        self.assertGreater(windows[1]['left'], windows[0]['right'])

    def test_context_ownership_does_not_overlap(self):
        windows = engine.speech_windows([[1, 51]], 60)
        self.assertEqual(windows[0]['end'], windows[1]['start'])
        self.assertGreater(windows[0]['right'], windows[1]['left'])

    def test_repeated_words_are_not_context_duplicates(self):
        a = dict(start=1, end=2, text='是的', _window=0)
        self.assertFalse(engine.same_overlap(a, dict(a, start=20, end=21, _window=1)))
        self.assertFalse(engine.same_overlap(a, dict(a)))
        self.assertTrue(engine.same_overlap(a, dict(a, start=1.1, _window=1)))

    def test_zero_duration_syllable_attaches_before_pause(self):
        items = [dict(text='咋', start=0, end=.2), dict(text='地', start=.2, end=.2),
                 dict(text='普通', start=1, end=1.3)]
        words = engine.restore_aligned_text('咋地。普通', items, 300)
        self.assertEqual(words[0]['text'], '咋地。')
        self.assertEqual(words[0]['end'], 300.2)
        self.assertEqual(words[1]['start'], 301)

    def test_unplaceable_tokens_fail_without_inventing_time(self):
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙丙', [dict(text='甲', start=0, end=.2),
                dict(text='乙', start=1, end=1), dict(text='丙', start=2, end=2.2)], 0)

    def test_missing_text_is_rejected(self):
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙', [dict(text='甲', start=0, end=.2)], 0)

    def test_context_only_zero_token_is_not_moved_into_owned_speech(self):
        items = [dict(text='想', start=0, end=0), dict(text='到', start=.88, end=.96)]
        words = engine.restore_aligned_text('想到', items, 300, (300.64, 324))
        self.assertEqual(words, [dict(start=300.88, end=300.96, text='到')])

    def test_final_zero_token_preserves_its_evidence_time(self):
        words = engine.restore_aligned_text('来了', [dict(text='来', start=0, end=.2),
                                                   dict(text='了', start=.52, end=.52)], 10)
        self.assertEqual(words, [dict(start=10, end=10.52, text='来了')])

    def test_zero_tokens_on_opposite_sides_of_pause_do_not_bridge_it(self):
        items = [dict(text='甲', start=.08, end=.24), dict(text='乙', start=.32, end=.32),
                 dict(text='丙', start=.80, end=.80), dict(text='丁', start=.80, end=.80),
                 dict(text='戊', start=.80, end=.80), dict(text='己', start=.88, end=1.2)]
        out = engine.restore_aligned_text('甲乙。丙丁戊己！', items, 0, (0, 2))
        self.assertEqual(out, [dict(text='甲乙。', start=.08, end=.32),
                               dict(text='丙丁戊己！', start=.80, end=1.2)])

    def test_mixed_boundary_run_has_one_owner_per_token(self):
        # A token exactly on the boundary belongs to the following window.
        items = [dict(text='甲', start=0, end=.24), dict(text='乙', start=.32, end=.32),
                 dict(text='丙', start=.64, end=.64), dict(text='丁', start=.80, end=.80),
                 dict(text='戊', start=1.12, end=1.36)]
        text = '甲乙丙，丁戊。'
        left = engine.restore_aligned_text(text, items, 12, (12, 12.8))
        right = engine.restore_aligned_text(text, items, 12, (12.8, 14))
        self.assertEqual(left, [dict(text='甲乙丙，', start=12, end=12.64)])
        self.assertEqual(right[0]['text'], '丁戊。')
        self.assertEqual(right[0]['start'], 12.8)
        self.assertEqual(''.join(w['text'] for w in left+right), text)

    def test_left_context_does_not_stretch_the_first_owned_word(self):
        for distant in (0, 5.36):
            items = [dict(text='甲', start=distant, end=distant),
                     dict(text='乙', start=5.76, end=5.76), dict(text='丙', start=5.76, end=6)]
            self.assertEqual(engine.restore_aligned_text('甲乙丙', items, 0, (5.712, 7)),
                             [dict(text='乙丙', start=5.76, end=6)])

    def test_mixed_tail_never_carries_context_into_the_last_word(self):
        items = [dict(text='甲', start=.08, end=.24), dict(text='乙', start=.24, end=.24)]
        items.extend(dict(text='字', start=.80, end=.80) for _ in range(4))
        self.assertEqual(engine.restore_aligned_text('甲乙。字字字字', items, 0, (0, .32)),
                         [dict(text='甲乙。', start=.08, end=.24)])

    def test_context_anchor_cannot_take_an_owned_word(self):
        items = [dict(text='甲', start=.08, end=.24), dict(text='乙', start=.24, end=.24),
                 dict(text='丙', start=.40, end=.56)]
        self.assertEqual(engine.restore_aligned_text('甲乙丙', items, 0, (.24, .8)),
                         [dict(text='乙丙', start=.24, end=.56)])
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙', items[:2], 0, (.24, .8))
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙', [items[0], dict(text='乙', start=.80, end=.80)], 0)

    def test_same_boundary_sample_in_two_different_offsets_has_one_owner(self):
        left, right = engine.speech_windows([[.16, 48]], 50)
        rows = []
        for window, a, b in ((left, 23.92, 24.4), (right, .4, .88)):
            words = engine.restore_aligned_text('甲', [dict(text='甲', start=a, end=b)],
                window['left'], (window['start'],window['end']))
            rows.append([word['text'] for word in words])
        self.assertEqual(rows, [[], ['甲']])

    def test_negative_gap_cannot_absorb_a_reversed_token(self):
        for times in (((4,4.3),(.3,.3),(5,5.5)), ((.3,.7),(6.1,6.1),(1,1.4)),
                      ((6,6),(2,3)), ((1,1.5),(0,0))):
            with self.subTest(times=times), self.assertRaisesRegex(ValueError, 'non-monotonic'):
                engine.restore_aligned_text('字'*len(times),
                    [dict(text='字', start=a, end=b) for a,b in times], 0)

    def test_isolated_short_utterance_uses_only_a_real_vad_span(self):
        items = [dict(text='甲', start=0, end=.8), dict(text='乙', start=.8, end=.8),
                 dict(text='丙', start=.88, end=.88)]
        bounds = 10.6, 12.4
        out = engine.restore_aligned_text('甲乙丙。', items, 10, bounds, [(10.6, 11.2)])
        self.assertEqual(out, [dict(start=10.6, end=11.2, text='乙丙。', timing='vad')])
        for spans in ([], [(9, 11.2)], [(10.6, 12.3)], [(10.9, 11.2)], [(10.6, 10.85)]):
            with self.subTest(spans=spans), self.assertRaises(ValueError):
                engine.restore_aligned_text('甲乙丙。', items, 10, bounds, spans)

    def test_leading_tail_has_an_anchor_and_two_distinct_utterances(self):
        items = [dict(text='甲', start=1.12, end=1.12), dict(text='乙', start=1.76, end=2)]
        out = engine.restore_aligned_text('甲。乙', items, 0, (0, 3), [(0, 1.488), (1.664, 3)])
        self.assertEqual(out, [dict(start=1.12, end=1.488, text='甲。', timing='vad'), items[1]])
        for spans in ([(0, 1.488)], [(0, 1.64), (1.7, 3)], [(0, 1.85)], [(.1, 1.48), (1.7, 3)]):
            with self.subTest(spans=spans), self.assertRaises(ValueError):
                engine.restore_aligned_text('甲。乙', items, 0, (0, 3), spans)

    def test_no_vad_fallback_across_existing_words_or_over_a_pause(self):
        items = [dict(text='甲', start=.08, end=.24), dict(text='乙', start=.24, end=.24),
                 dict(text='丙', start=.64, end=.64)]
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙丙', items, 0, (0, .8))
        words = engine.restore_aligned_text('甲丙', [items[0], items[2]], 0, (0, .8),
                                             [(.08, .28), (.56, .76)])
        self.assertEqual(words[0]['end'], .24)
        self.assertEqual(words[1], dict(text='丙', start=.56, end=.76, timing='vad'))
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙丙', [dict(text='甲', start=0, end=.3),
                dict(text='乙', start=.9, end=.9), dict(text='丙', start=1.5, end=2)],
                0, (0, 2), [(.2, 1.1)])
        with self.assertRaises(ValueError):
            engine.restore_aligned_text('甲乙', [dict(text='甲', start=.1, end=.1),
                dict(text='乙', start=.7, end=.7)], 0, (0, 1), [(0, 1)])

    def test_inference_key_uses_decoded_samples_and_recognition_inputs(self):
        base = engine.inference_key(b'a', {'asr':1}, {'title':'x'}, None)
        self.assertEqual(base, engine.inference_key(memoryview(b'a'), {'asr':1}, {'title':'x'}, None))
        for value in [(b'b', {'asr':1}, {'title':'x'}, None), (b'a', {'asr':2}, {'title':'x'}, None),
                      (b'a', {'asr':1}, {'title':'y'}, None), (b'a', {'asr':1}, {'title':'x'}, 5)]:
            self.assertNotEqual(base, engine.inference_key(*value))

    def test_failed_engine_reports_code_without_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'speech_engine.py').write_text(
                'import sys,json\njson.load(sys.stdin)\n'
                'print(json.dumps(dict(phase="failed",error="ALIGN_ZERO_DURATION",message="SECRET")),file=sys.stderr)\n'
                'sys.exit(1)\n')
            scope = load_functions('mac/mac_worker.py', {'transcribe_video'}, HERE=root, os=os,
                tempfile=tempfile, threading=threading, gaming=lambda: False, whoami=lambda: 'qa',
                task_heartbeat=Mock(), Busy=RuntimeError)
            task = dict(id=99, payload=dict(job=1, part=0, speech_stamp={'size': 1}))
            with self.assertRaisesRegex(RuntimeError, 'ALIGN_ZERO_DURATION') as raised:
                scope['transcribe_video'](task, 'unused', {'python': sys.executable, 'settings': {}})
            self.assertNotIn('SECRET', str(raised.exception))

    def test_uncertain_voice_not_forced_into_neighbor(self):
        def word(a, b, who, assignment):
            return dict(start=a, end=b, text='字', speaker=who, assignment=assignment)
        for middle in ('unconfirmed_voice', 'overlap'):
            words = [word(0, 1, 'Speaker A', 'model'), word(1, 1.2, 'Unknown', middle),
                     word(1.2, 2, 'Speaker A', 'model')]
            self.assertEqual(engine.bridge_low_activity(words)[1]['speaker'], 'Unknown')
        words = [word(0, 1, 'Speaker A', 'model'), word(1, 1.2, 'Unknown', 'low_activity'),
                 word(1.2, 2, 'Speaker B', 'model')]
        self.assertEqual(engine.bridge_low_activity(words)[1]['speaker'], 'Unknown')

    def test_agreeing_short_low_activity_can_bridge(self):
        words = [dict(start=a, end=b, text='字', speaker=s, assignment=k)
                 for a, b, s, k in [(0, 1, 'Speaker A', 'model'), (1, 1.2, 'Unknown', 'low_activity'),
                                    (1.2, 2, 'Speaker A', 'model')]]
        self.assertEqual(engine.bridge_low_activity(words)[1]['speaker'], 'Speaker A')

    def test_isolated_process_returns_evidence_and_keeps_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'speech_engine.py').write_text('import sys,json,time\njson.load(sys.stdin)\ntime.sleep(.1)\nprint(json.dumps({"schema":2,"language":"zh"}))\n')
            heartbeat = Mock()
            scope = load_functions('mac/mac_worker.py', {'transcribe_video'}, HERE=root, os=os,
                tempfile=tempfile, threading=threading, gaming=lambda: False, whoami=lambda: 'qa',
                task_heartbeat=heartbeat, Busy=RuntimeError)
            task = dict(id=99, payload=dict(job=1, part=0, speech_stamp={'size': 1}))
            result = scope['transcribe_video'](task, 'unused', {'python': sys.executable, 'settings': {}})
            self.assertEqual(result['source_stamp'], {'size': 1})
            heartbeat.assert_called()

    def test_cancellation_reaps_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'speech_engine.py').write_text('import sys,json,time\njson.load(sys.stdin)\ntime.sleep(60)\n')
            processes = []
            real_popen = subprocess.Popen
            def popen(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process
            scope = load_functions('mac/mac_worker.py', {'transcribe_video'}, HERE=root, os=os,
                tempfile=tempfile, threading=threading, gaming=lambda: True, whoami=lambda: 'qa',
                task_heartbeat=Mock(), Busy=RuntimeError)
            scope['subprocess'] = Mock(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired, PIPE=subprocess.PIPE)
            with self.assertRaisesRegex(RuntimeError, 'paused for gaming'):
                scope['transcribe_video'](dict(payload=dict(job=1, part=0, speech_stamp={})),
                                           'unused', {'python': sys.executable, 'settings': {}})
            self.assertIsNotNone(processes[0].poll())


if __name__ == '__main__':
    unittest.main()

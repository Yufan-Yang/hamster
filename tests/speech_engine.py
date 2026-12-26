"""Offline regressions for silence, context overlap and uncertain speaker evidence."""
import ast
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from ai_routing import load_functions

spec = importlib.util.spec_from_file_location('engine', Path(__file__).resolve().parents[1] / 'mac/speech_engine.py')
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class SpeechRecovery(unittest.TestCase):
    def test_short_window_cap_only_ends_loops_and_keeps_other_audio(self):
        audio = [b'a', b'b', b'c']
        calls = []
        def generate(ids, samples, limit):
            calls.append((ids, samples, limit))
            if limit == 96:
                return ['完成', '需扩展', '噪音' * 48], [2, 96, 96], [], [True] * 3
            return ['完整内容'], [170], [], [True]
        texts, counts, _ = engine.decode_sections([3, 4, 6], audio, generate)
        self.assertEqual(calls, [([3, 4, 6], audio, 96), ([4], [b'b'], 512)])
        self.assertEqual(texts[:2], ['完成', '完整内容'])
        self.assertEqual(counts, [2, 170, 96])
        self.assertTrue(engine.repetition_loop(texts[2]))

    def test_no_alignment_is_only_an_explicit_skip_with_negligible_activity(self):
        self.assertEqual(engine.coverage(93, [], [], 0), 'unrecognized')
        self.assertEqual(engine.coverage(4093, [], [1, 2], 2.63), 'unrecognized')
        for duration, windows, seconds in [(100, [1], 1.1), (600, [1, 2, 3], 2), (600, [1], 3.1)]:
            self.assertNotEqual(engine.coverage(duration, [], windows, seconds), 'unrecognized')
        self.assertEqual(engine.coverage(600, [1], [1], 1.5), 'sparse')
        self.assertEqual(engine.coverage(600, list(range(10)), [1], 25), 'normal')

    def test_repetition_filter_distinguishes_loops_from_ordinary_repetition(self):
        for text in ('', '走吧，走吧，再等一下。', '我说得很慢，' * 4, 'Please wait. ' * 3):
            self.assertFalse(engine.repetition_loop(text))
        for text in ('啊' * 24, '开头' + '再见' * 12 + '结尾', 'go\n' * 15):
            self.assertTrue(engine.repetition_loop(text))

    def test_good_windows_saved_before_isolated_retries_keep_original_ids_and_audio(self):
        ids, samples, saved = [3, 11, 24, 62], [object() for _ in range(4)], []
        by_id = dict(zip(ids, samples))

        def decode(indices, sections, attempt):
            self.assertEqual(sections, [by_id[i] for i in indices])
            if not attempt:
                self.assertEqual(indices, ids)
                return ['正常', '截断', '', '未完成'], [511, 512, 0, 3], [True, True, True, False]
            self.assertEqual(len(indices), 1)
            self.assertIn(indices[0], (11, 62))
            self.assertCountEqual(saved[:2], [(3, '正常'), (24, '')])
            return ['补全' + str(indices[0])], [5], [True]

        retried = engine.recognize_batch(ids, samples, decode, lambda i, text: saved.append((i, text)))
        self.assertCountEqual(retried, [11, 62])
        self.assertCountEqual(saved, [(3, '正常'), (24, ''), (11, '补全11'), (62, '补全62')])

    def test_incomplete_output_vectors_cannot_shift_neighboring_text(self):
        for field in range(3):
            with self.subTest(field=field):
                output = (['甲', '乙'], [1, 1], [True, True])
                output[field].pop()
                save = Mock()
                with self.assertRaisesRegex(ValueError, 'incomplete ASR batch'):
                    engine.recognize_batch([0, 4], [b'a', b'b'], Mock(return_value=output), save)
                save.assert_not_called()

    def test_asr_final_retry_uses_only_owned_audio_and_never_saves_a_loop(self):
        for final in ('', '一句话', '哈' * 50):
            with self.subTest(empty=not final, loop=len(final) > 24):
                save = Mock()
                def decode(ids, sections, attempt):
                    self.assertEqual(ids, [7])
                    self.assertEqual(sections, [b'core' if attempt == 3 else b'padded'])
                    return [final if attempt == 3 else '哈' * 25], [30], [True]

                call = lambda: engine.recognize_batch([7], [b'padded'], decode, save, {7: b'core'}.__getitem__)
                if len(final) > 24:
                    with self.assertRaisesRegex(ValueError, 'unresolved'):
                        call()
                    save.assert_not_called()
                else:
                    self.assertEqual(call(), [7])
                    save.assert_called_once_with(7, final)

    def test_punctuation_can_split_a_pause_with_word_centers_in_its_padded_edges(self):
        words = [dict(start=.1, end=.48, text='第一，'), dict(start=.60, end=.84, text='第二。')]
        spans = [(.04, .30), (.80, 1.2)]
        rows = engine.cue_rows(words, spans=spans)
        self.assertEqual([(c['start'], c['end'], c['text']) for c in rows],
                         [(.1, .48, '第一，'), (.60, .84, '第二。')])
        self.assertEqual(len(engine.cue_rows(words)), 1)
        words[0]['text'] = '第一'
        self.assertEqual(len(engine.cue_rows(words, spans=spans)), 1)
        words[0].update(text='第一，', end=.55)
        self.assertEqual(len(engine.cue_rows(words, spans=spans)), 1)

    def test_unresolved_retries_do_not_erase_success_or_publish_truncated_text(self):
        for bad in (('不可用', 512, True), ('超长', 513, True), ('未完成', 5, False), ('循环' * 12, 24, True)):
            with self.subTest(count=bad[1], complete=bad[2]):
                saved = []

                def decode(ids, audio, attempt):
                    if not attempt:
                        return ['重复' * 15, '保留'], [30, 3], [True, True]
                    self.assertEqual((ids, audio), ([7], [b'bad']))
                    return [bad[0]], [bad[1]], [bad[2]]

                with self.assertRaisesRegex(ValueError, 'unresolved ASR decoding loop') as caught:
                    engine.recognize_batch([7, 13], [b'bad', b'good'], decode, lambda *x: saved.append(x))
                self.assertEqual(saved, [(13, '保留')])
                self.assertNotIn(bad[0], str(caught.exception))

    def test_language_detection_retry_strips_model_header_without_translating_speech(self):
        # Exercise run's real decoder adapter without importing the optional ML stack.
        tree = ast.parse(Path(engine.__file__).read_text())
        run = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'run')
        adapter = next(n for n in ast.walk(run) if isinstance(n, ast.FunctionDef) and n.name == 'decode')
        model = Mock()
        scope = dict(vars(engine), asr=model, terms=['摄影'])
        exec(compile(ast.Module(body=[adapter], type_ignores=[]), engine.__file__, 'exec'), scope)
        modules = {'mlx_audio.lm.sample_utils': Mock(), 'mlx_audio.stt.utils': Mock()}
        modules['mlx_audio.stt.utils'].merge_hotwords.return_value = 'hint'
        tagged = 'language Japanese<asr_text>こんにちは'
        model.extract_language.return_value = ('Japanese', 'こんにちは')

        def generate(inputs, **options):
            self.assertEqual(inputs, [(b'clip', 17.0)])
            self.assertEqual(options['batch_size'], 1)
            self.assertEqual(options['max_tokens'], 96)
            if options['language'] is None:
                self.assertIsNone(options['system_prompt'])
                return [tagged], [8], None, [True]
            self.assertEqual(options['language'], 'Chinese')
            return ['循环' * 12], [24], None, [True]

        model._generate_chunks_batched.side_effect = generate
        save = Mock()
        with patch.dict(sys.modules, modules):
            self.assertEqual(engine.recognize_batch([17], [b'clip'], scope['decode'], save), [17])
        calls = model._generate_chunks_batched.call_args_list
        self.assertEqual(calls[0].kwargs['system_prompt'], 'hint')
        self.assertTrue(all(c.kwargs['system_prompt'] is None for c in calls[1:]))
        model.extract_language.assert_called_with(tagged)
        save.assert_called_once_with(17, 'こんにちは')

    window = dict(left=9, start=10, end=13, right=14)

    def raw(self):
        return dict(text='前甲乙。后', offset=9, items=[
            dict(text='前', start=.1, end=.4), dict(text='甲', start=1.25, end=1.5),
            dict(text='乙', start=2.5, end=2.5), dict(text='后', start=4.25, end=4.5)])

    def test_realign_rejects_shifted_ownership_then_accepts_only_exact_original_words(self):
        raw = self.raw()
        rejected = []

        def realign(text, start, end, pad):
            offset = start - (pad or 0)
            times = {'前': 9.25, '甲': 10.25, '乙': 11.5, '后': 13.25}
            if not rejected:
                # Valid transcript, but moving 乙 across the boundary would drop it.
                times['乙'] = 13.0
                rejected.append(True)
            return [dict(text=c, start=times[c]-offset, end=times[c]+.125-offset)
                    for c in text if c != '。'], offset

        words, retried = engine.align_window(raw, self.window, [], 15, realign)
        self.assertTrue(retried)
        self.assertEqual(''.join(w['text'] for w in words), '甲乙。')
        self.assertEqual([(w['start'], w['end']) for w in words], [(10.25, 10.375), (11.5, 11.625)])
        self.assertEqual(raw, self.raw())

    def test_recovery_cannot_replace_an_owned_word_even_with_valid_timestamps(self):
        for changed in ('甲错', '甲', '前甲乙后'):
            with self.subTest(changed=changed):
                retry = Mock(return_value=([dict(text=c, start=.2*i, end=.2*i+.125)
                                            for i, c in enumerate(changed)], 10))
                with self.assertRaises(ValueError):
                    engine.align_window(self.raw(), self.window, [], 15, retry)
                retry.assert_called()

    def test_dense_continuous_speech_can_realign_the_owned_text_without_context(self):
        for required in (.16, .64):
            def realign(text, start, end, pad):
                if (start, end) != (10, 13) or pad != required:
                    return [], start
                self.assertEqual(text, '甲乙。')
                return [dict(text='甲', start=pad+.25, end=pad+.5),
                        dict(text='乙', start=pad+1, end=pad+1.25)], start-pad
            words, retried = engine.align_window(self.raw(), self.window, [(8, 15)], 15, realign)
            self.assertTrue(retried)
            self.assertEqual(''.join(w['text'] for w in words), '甲乙。')
            self.assertAlmostEqual(words[0]['start'], 10.25)
            self.assertAlmostEqual(words[-1]['end'], 11.25)

    def test_realign_independent_utterances_keeps_punctuation_and_the_silent_gap(self):
        spans = [(10, 11.5), (12, 13)]
        raw = dict(text='甲乙。丙丁', offset=9, items=[
            dict(text='甲', start=0, end=2.25), dict(text='乙', start=2.25, end=2.375),
            dict(text='丙', start=3.125, end=3.25), dict(text='丁', start=3.5, end=3.75)])

        pads = {10: [], 12: []}
        def realign(text, start, end, pad):
            if (start, end) not in spans:
                return [], start  # full-window timing remains unusable
            self.assertEqual(text, '甲乙。' if start == 10 else '丙丁')
            pads[start].append(pad)
            if pad != (.08 if start == 10 else .32):
                # Aligning just the first character must never count as a success.
                return [dict(text=text[0], start=.125, end=.25)], start
            return [dict(text=text[0], start=.125 + pad, end=.25 + pad),
                    dict(text=text[1], start=.375 + pad, end=.625 + pad)], start - pad

        words, retried = engine.align_window(raw, self.window, spans, 15, realign)
        self.assertEqual(pads, {10: [None, .08], 12: [None, .08, .32]})
        self.assertTrue(retried)
        rows = engine.cue_rows(words, spans=spans)
        self.assertEqual([(r['start'], r['end'], r['text']) for r in rows],
                         [(10.125, 10.625, '甲乙。'), (12.125, 12.625, '丙丁')])

    def test_mismatched_or_missing_original_text_must_not_be_repaired_by_retiming(self):
        for text in ('前甲错。后', '前甲缺乙。后', '前甲乙。后缺', '缺前甲乙。后'):
            with self.subTest(text=text):
                raw = dict(self.raw(), text=text)
                retry = Mock(side_effect=AssertionError('text mismatch is not a timing failure'))
                with self.assertRaisesRegex(ValueError, 'differs|omitted|incomplete'):
                    engine.align_window(raw, self.window, [], 15, retry)
                retry.assert_not_called()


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
        self.assertEqual(out, [dict(text='甲乙。', start=.08, end=.32, _untimed_tail=True),
                               dict(text='丙丁戊己！', start=.80, end=1.2)])

    def test_mixed_boundary_run_has_one_owner_per_token(self):
        # A token exactly on the boundary belongs to the following window.
        items = [dict(text='甲', start=0, end=.24), dict(text='乙', start=.32, end=.32),
                 dict(text='丙', start=.64, end=.64), dict(text='丁', start=.80, end=.80),
                 dict(text='戊', start=1.12, end=1.36)]
        text = '甲乙丙，丁戊。'
        left = engine.restore_aligned_text(text, items, 12, (12, 12.8))
        right = engine.restore_aligned_text(text, items, 12, (12.8, 14))
        self.assertEqual(left, [dict(text='甲乙丙，', start=12, end=12.64, _untimed_tail=True)])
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

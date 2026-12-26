"""CPU subtitle fallback on synthetic PCM and timestamps. Never load a model."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shiguang import board, library, tasks  # noqa: E402


def segment(text, *times, start=0, end=90):
    return SimpleNamespace(text=text, start=start, end=end, words=[
        SimpleNamespace(start=a, end=b, word=token, probability=.97) for a, b, token in times])


def speech_span(a, b):
    return {"start": round(a * 16000), "end": round(b * 16000)}


def cues(*segments):
    return tasks._cpu_cues(iter(segments), range(90 * 16000), 0, 90)


class WordTiming(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("faster_whisper"), "optional CPU speech package")
    def test_real_whisper_restoration_does_not_keep_one_caption_for_70_seconds(self):
        from faster_whisper.transcribe import Segment, Word, restore_speech_timestamps
        # One second of speech, a long silence, and 230 ms of speech, concatenated by VAD.
        raw = Segment(id=0, seek=0, start=0, end=1.23, text="开始，结束。", tokens=[],
                      avg_logprob=0, compression_ratio=1, no_speech_prob=0, temperature=0,
                      words=[Word(0, 1, "开始，", .98), Word(1, 1.23, "结束。", .96)])
        restored, = restore_speech_timestamps([raw], [speech_span(0, 1), speech_span(70, 70.23)], 16000)
        self.assertEqual(restored.end - restored.start, 70.23)
        self.assertEqual(cues(restored), [[0, 1, "开始，"], [70, 70.23, "结束。"]])

    def test_preserves_original_punctuation_and_internal_spacing_but_not_its_silent_tail(self):
        part = segment(" 你好，Hello  world!  再见。 ", (1.123, 1.3, "你"), (1.3, 1.48, "好"),
                       (1.48, 1.48, "，"), (1.6, 1.8, "Hello"), (1.8, 2.2, " world!"),
                       (2.2, 2.5, "再见"), (2.5, 79, "。"))
        self.assertEqual(cues(part), [[1.123, 2.2, "你好，Hello  world!"], [2.2, 2.5, "再见。"]])

    def test_gap_and_maximum_duration_use_word_edges_not_equal_chunks(self):
        part = segment("甲乙丙丁戊", (0, 1, "甲"), (1, 3, "乙"), (3, 5, "丙"),
                       (5, 5.5, "丁"), (6, 6.3, "戊"))
        self.assertEqual(cues(part), [[0, 5, "甲乙丙"], [5, 5.5, "丁"], [6, 6.3, "戊"]])

    def test_opening_quotes_follow_the_next_utterance_after_a_pause(self):
        part = segment("他说：“你好！”", (1, 2, "他说"), (2, 2, "：“"), (10, 11, "你好"))
        self.assertEqual(cues(part), [[1, 2, "他说："], [10, 11, "“你好！”"]])

    def test_zero_duration_tokens_attach_locally_without_extending_the_cue(self):
        self.assertEqual(cues(segment("你好吗", (2, 2, "你"), (2, 2.3, "好"), (2.3, 2.3, "吗"))),
                         [[2, 2.3, "你好吗"]])
        with self.assertRaises(ValueError):
            cues(segment("你好", (2, 2, "你"), (73, 73.1, "好")))

    def test_suspicious_words_use_only_the_unique_speech_overlap_once_per_chunk(self):
        vad = Mock(return_value=[speech_span(60.1, 60.5), speech_span(76.2, 77.2)])
        with patch.dict(sys.modules, {"faster_whisper.vad": SimpleNamespace(get_speech_timestamps=vad)}):
            rows = cues(segment("甲乙", (0, 70.23, "甲"), (71, 78, "乙")))
        self.assertEqual(rows, [[60.1, 60.5, "甲"], [76.2, 77.2, "乙"]])
        vad.assert_called_once()
        self.assertEqual(vad.call_args.kwargs, tasks._CPU_VAD)

    def test_does_not_invent_timing_in_silence_or_when_multiple_spans_are_possible(self):
        for spans in ([], [speech_span(3, 3.5), speech_span(70, 70.23)], [speech_span(1, 6.01)]):
            vad = SimpleNamespace(get_speech_timestamps=Mock(return_value=spans))
            with self.subTest(spans=spans), patch.dict(sys.modules, {"faster_whisper.vad": vad}):
                with self.assertRaisesRegex(ValueError, "长词"):
                    cues(segment("甲", (0, 70.23, "甲")))

    def test_rejects_missing_lexical_text_impossible_times_and_unbounded_segments(self):
        for part in (segment("你好", (1, 2, "好")), segment("你好", (1, 2, "你")),
                     segment("甲乙", (2, 3, "甲"), (1, 2, "乙")), segment("甲", (3, 1, "甲")),
                     segment("甲", (1, float("nan"), "甲")), segment("甲", (89, 91, "甲")),
                     segment("甲", start=.1, end=70.33)):
            with self.subTest(part=part), self.assertRaises(ValueError):
                cues(part)
        self.assertEqual(cues(segment(" 测试 ", start=.08, end=1.98)), [[.08, 1.98, "测试"]])


@unittest.skipUnless(importlib.util.find_spec("numpy"), "numpy required for CPU transcription")
class CpuTranscription(unittest.TestCase):
    def setUp(self):
        import numpy  # noqa: F401 - keep native modules loaded across patch.dict(sys.modules)
        self.model = Mock()
        self.decode = Mock(side_effect=lambda path, start, length: bytes(2 * 16000 * min(length, self.duration - start)))
        self.beat = Mock(return_value=True)
        self.duration = 90
        for p in (patch.dict(sys.modules, faster_whisper=SimpleNamespace(WhisperModel=Mock(return_value=self.model))),
                  patch.object(tasks, "heavy_slot"), patch.object(board, "pi_idle", return_value=True),
                  patch.object(board, "task_media", return_value=(Path("synthetic.mkv"), None)),
                  patch.object(library, "decode_speech_pcm", self.decode),
                  patch.object(library, "duration_of", side_effect=lambda path: self.duration)):
            p.start()
            self.addCleanup(p.stop)

    def transcribe(self, *chunks, progress=None, kind="transcribe"):
        self.model.transcribe.side_effect = [(iter(parts), None) for parts in chunks]
        return tasks.pi_transcribe(dict(kind=kind, progress=progress, payload={"language": "zh"}), self.beat)

    def test_legacy_checkpoint_is_replaced_and_new_checkpoint_resumes_on_original_clock(self):
        self.duration = 96
        stale = {"by": "pi", "segs": [[0, 70.23, "旧"]], "until": 90, "language": "en"}
        self.beat.return_value = False
        with self.assertRaises(board.Paused):
            self.transcribe([segment("甲", (89, 89.5, "甲"))], progress=stale)
        checkpoint = self.beat.call_args.args[0]
        self.assertEqual(checkpoint["segs"], [[89, 89.5, "甲"]])
        self.beat.return_value = True
        result = self.transcribe([segment("乙", (1.123, 1.5, "乙"))], progress=checkpoint)
        self.assertEqual(result["segments"], [[89, 89.5, "甲"], [91.123, 91.5, "乙"]])
        self.assertEqual(checkpoint["segs"], [[89, 89.5, "甲"]])
        self.assertEqual(result["audio_seconds"], 96)
        self.assertEqual([c.args[1] for c in self.decode.call_args_list], [0, 90])
        for call in self.model.transcribe.call_args_list:
            self.assertTrue(call.kwargs["word_timestamps"] and call.kwargs["vad_filter"])
            self.assertEqual(call.kwargs["vad_parameters"], tasks._CPU_VAD)
            self.assertEqual(call.kwargs["language"], "zh")
            self.assertIn("简体中文", call.kwargs["initial_prompt"])

    def test_no_speech_is_not_success_but_leading_silent_chunk_is_allowed(self):
        for parts in ([], [segment("  ")], [segment("……")]):
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, "未识别"):
                self.transcribe(parts)
        self.beat.assert_not_called()
        self.duration = 96
        result = self.transcribe([], [segment("乙", (1.5, 2, "乙"))])
        self.assertEqual(result["segments"], [[91.5, 92, "乙"]])

    def test_decoder_failure_cannot_promote_only_the_first_chunk(self):
        self.duration = 96
        self.decode.side_effect = [bytes(90 * 32000), b""]
        with self.assertRaisesRegex(ValueError, "解码"):
            self.transcribe([segment("甲", (1, 1.4, "甲"))])

    def test_live_task_retains_its_original_segment_and_empty_result_handling(self):
        result = self.transcribe([segment(" 直播 ", start=1, end=60)], kind="live_transcribe")
        self.assertEqual(result["segments"], [[1, 60, "直播"]])
        self.assertNotIn("word_timestamps", self.model.transcribe.call_args.kwargs)
        self.assertNotIn("timing", self.beat.call_args.args[0])
        self.assertEqual(self.transcribe([], kind="live_transcribe")["segments"], [])


if __name__ == "__main__":
    unittest.main()

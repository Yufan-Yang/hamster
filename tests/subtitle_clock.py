"""Subtitle clocks and audio offsets, using a temporary container and no real models or jobs."""
import contextlib
import importlib.util
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shiguang import board, learning_map, library, tasks  # noqa: E402


class SubtitleClock(unittest.TestCase):
    def test_round_once_before_carrying_seconds_minutes_and_hours(self):
        for seconds, expected in (
            (0, '00:00:00,000'), (1.001, '00:00:01,001'), (1.9996, '00:00:02,000'),
            (59.9996, '00:01:00,000'), (3599.9996, '01:00:00,000'),
            (3600.001, '01:00:00,001'), (360000.0024, '100:00:00,002'),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(library.subtitle_timestamp(seconds), expected)
                self.assertEqual(library.subtitle_timestamp(seconds, '.'), expected.replace(',', '.'))
        with self.assertRaises(ValueError):
            library.subtitle_timestamp(0, '\n')

    def test_write_srt_preserves_permissions_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'synthetic.srt'
            path.touch(mode=0o600)
            library.write_srt(path, iter([(1.001, 59.9996, '甲'), (61.001, 3599.9996, '乙')]))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_text(), '1\n00:00:01,001 --> 00:01:00,000\n甲\n\n'
                                              '2\n00:01:01,001 --> 01:00:00,000\n乙\n')
            self.assertEqual(library.srt_cues(path), [[1.001, 60, '甲'], [61.001, 3600, '乙']])

    def test_webvtt_ids_settings_and_multiline_markup(self):
        text = ('WEBVTT\r\n\r\nsegment 1\r\n00:01.001 --> 00:03.005 align:start\r\n'
                '<v Voice>甲</v>\r\n<i>乙</i> 2 < 3\r\n\r\n'
                '2\r\n100:02:03,25 --> 100:02:05,999\r\n丙\r\n')
        self.assertEqual(library.srt_cues(None, text=text),
                         [[1.001, 3.005, '甲 乙 2 < 3'], [360123.25, 360125.999, '丙']])

    def test_oversized_hour_is_not_reinterpreted_and_unclosed_tags_stay_literal(self):
        suffix = '<' * 16000
        text = ('9' * 16000 + ':00:01,000 --> 00:00:02,000\n无效\n\n'
                '00:03.000 --> 00:04.000\n<i>保留</i>' + suffix)
        self.assertEqual(library.srt_cues(None, text=text), [[3, 4, '保留' + suffix]])

    def test_legacy_save_uses_same_clock_without_quantizing_index(self):
        task = dict(id=1, target='job:7:1', priority=50, payload=dict(job=7, part=1))
        result = dict(language='zh', segments=[[59.9996, 61.001, ' 例 '], [70, 71, ' ']])
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            path = Path(tmp) / 'synthetic.mkv'
            stack.enter_context(patch.object(board, 'parent_result', return_value=result))
            stack.enter_context(patch.object(board, 'task_media', return_value=(path, None)))
            for module, name in ((board, 'publish'), (board, 'drop_parent_result'), (library, 'plex_refresh'),
                                 (tasks, 'maybe_translate'), (learning_map, 'schedule')):
                stack.enter_context(patch.object(module, name))
            query = stack.enter_context(patch.object(tasks, 'q', side_effect=[[], None, None, {'analysis': '{}'}]))
            self.assertEqual(tasks.pi_save_subs(task, None), dict(lines=1, language='zh'))
            self.assertEqual(path.with_suffix('.zh.srt').read_text(), '1\n00:01:00,000 --> 00:01:01,001\n例\n')
            self.assertEqual(query.call_args_list[2].args[1], (7, 1, 59.9996, '例'))


@unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required for the synthetic container')
class SpeechAudioClock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.path = Path(tmp.name) / 'clock.mkv'
        # Track 1 starts after one second and has no packets at 88–92 s,
        # spanning the Pi's 90-second boundary. Track 2 is the silent default.
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:r=1:d=96',
            '-itsoffset', '1', '-f', 'lavfi', '-i', "aevalsrc=0.2:s=16000:n=1600:d=95,aselect='not(between(t,87,90.99))'",
            '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=stereo:d=96',
            '-map', '0:v:0', '-map', '1:a:0', '-map', '2:a:0', '-c:v', 'ffv1', '-g', '1', '-c:a', 'pcm_s16le',
            '-disposition:a:0', '0', '-disposition:a:1', 'default', str(cls.path),
        ], check=True, timeout=20)

    def test_gap_and_delayed_first_stream_survive_seeks(self):
        pcm = library.decode_speech_pcm(self.path, 0, 96)
        second = 16000 * 2
        self.assertEqual(len(pcm), 96 * second)
        self.assertFalse(any(pcm[:second]))
        self.assertTrue(any(pcm[second:2*second]))
        self.assertFalse(any(pcm[88*second:92*second]))
        self.assertTrue(any(pcm[92*second:]))
        self.assertTrue(library.decode_speech_pcm(self.path, 89, 5) == pcm[89*second:94*second])

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'numpy required by the Mac worker')
    def test_mac_task_audio_keeps_original_pts_for_both_engines(self):
        import numpy as np
        from ai_routing import load_functions
        from mac import speech_engine
        mka = self.path.with_suffix('.mka')
        with mka.open('wb') as output:
            subprocess.run(['ffmpeg', '-v', 'error', '-i', str(self.path), '-map', '0:a:0',
                            '-c', 'copy', '-f', 'matroska', '-'], stdout=output, check=True, timeout=20)
        decode = load_functions('mac/mac_worker.py', {'decode'}, np=np, FFMPEG='ffmpeg')['decode']
        expected = np.frombuffer(library.decode_speech_pcm(self.path, 0, 96), np.int16).astype(np.float32) / 32768
        self.assertTrue(np.array_equal(expected, decode(mka, task_clock=True, duration=96)))
        request = dict(audio=mka, settings={}, task_clock=True, duration=96)
        raw = subprocess.check_output(speech_engine.decode_command(request, '-'), timeout=20)
        self.assertTrue(np.array_equal(expected, np.frombuffer(raw, np.float32)))
        # Raw non-task files have not been normalized to the video origin.
        self.assertNotIn('-copyts', speech_engine.decode_command(dict(request, task_clock=False), '-'))

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'numpy is required by the speech paths')
    def test_full_and_chunked_transcription_receive_identical_clocks(self):
        import numpy as np
        model = Mock()
        model.transcribe.return_value = ([SimpleNamespace(start=1.001, end=2.9996, text=' 测试 ')],
                                         SimpleNamespace(language='zh'))
        stub = SimpleNamespace(WhisperModel=Mock(return_value=model))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, faster_whisper=stub))
            for module, name in ((library, 'update'), (library, 'check_cancel'), (library, 'log_usage'),
                                 (library, 'heavy_slot'), (tasks, 'heavy_slot')):
                stack.enter_context(patch.object(module, name))
            stack.enter_context(patch.object(library, '_whisper', model))
            stack.enter_context(patch.object(library, 'TRANSCRIBE_MAX_MIN', 2))
            stack.enter_context(patch.object(library, 'ffprobe', return_value={'format': {'duration': 96}}))
            stack.enter_context(patch.object(library, 'duration_of', return_value=96))
            stack.enter_context(patch.object(board, 'task_media', return_value=(self.path, None)))
            stack.enter_context(patch.object(board, 'pi_idle', return_value=True))
            library.transcribe(7, self.path, self.path)
            self.assertEqual(self.path.with_suffix('.zh.srt').read_text(), '1\n00:00:01,001 --> 00:00:03,000\n测试\n')
            tasks.pi_transcribe(dict(progress={}, payload={'language': 'zh'}), lambda _: True)
        full, first, second = [call.args[0] for call in model.transcribe.call_args_list]
        self.assertEqual((len(first), len(second)), (90 * 16000, 6 * 16000))
        self.assertTrue(np.array_equal(full, np.concatenate((first, second))))


if __name__ == '__main__':
    unittest.main()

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

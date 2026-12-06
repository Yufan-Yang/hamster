"""Local fallback evidence, routing, context and process-lifetime regressions."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from ai_routing import load_functions

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('qwen_runtime', ROOT / 'mac/qwen4.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class QwenTests(unittest.TestCase):
    source = 'SUBTITLES:\n[0:01:30] 先读取文件，再修改代码。\n[0:02:10] 运行测试验证结果。\n\nTASK: summarize'

    def setUp(self):
        self.scope = load_functions('shiguang/qwen.py', {'anchors', 'grounded', 'normalize'})
        self.answer = {'summary': '先读取文件，再修改代码。', 'key_points': ['先读取文件，再修改代码。', '运行测试验证结果。'],
                       'tags': ['文件'], 'chapters': [{'t': 90, 'title': '先读取文件'}, {'t': 130, 'title': '运行测试'}],
                       'point_times': [90, 130]}

    def valid(self, out):
        return self.scope['grounded'](out, self.source, self.answer)

    def test_correct_seconds_and_copied_evidence(self):
        self.assertEqual(list(self.scope['anchors'](self.source)), [90, 130])
        self.assertTrue(self.valid(self.answer))
        self.assertTrue(self.valid({**self.answer, 'summary': '先读取文件，再修改代码。\n运行测试验证结果。'}))
        self.assertFalse(self.valid({**self.answer, 'summary': '先读取文件，再修改代码。\n所有测试均已通过。'}))

    def test_wrong_time_plausible_time_and_wrong_quote_are_rejected(self):
        for field, value in [('point_times', [90, 150]), ('point_times', [130, 90]),
                             ('summary', '测试已经全部成功。'), ('summary', 'TASK: summarize'),
                             ('chapters', [{'t': True, 'title': '先读取文件'}]),
                             ('chapters', [{'t': 90, 'title': '运行测试'}]),
                             ('chapters', [{'t': 130, 'title': '运行测试'}, {'t': 90, 'title': '先读取文件'}])]:
            with self.subTest(field=field, value=value):
                self.assertFalse(self.valid({**self.answer, field: value}))

    def test_chapter_only_schema(self):
        out = {'chapters': self.answer['chapters'], 'points': []}
        self.assertTrue(self.scope['grounded'](out, self.source, out))
        self.assertFalse(self.scope['grounded']({**out, 'points': [90, 150]}, self.source, out))
        source = self.source + '\nKEY POINTS:\n1. 运行测试验证结果。'
        self.assertTrue(self.scope['grounded']({**out, 'points': [130]}, source, out))
        self.assertFalse(self.scope['grounded']({**out, 'points': [90]}, source, out))
        self.assertTrue(self.scope['grounded']({**out, 'points': [None]}, source, out))

    def test_times_come_from_evidence_not_model_arithmetic(self):
        bad = {**self.answer, 'chapters': [{'t': 150, 'title': '运行测试'}, {'t': 150, 'title': '先读取文件'}],
               'point_times': [999, 999, 999]}
        out = self.scope['normalize'](bad, self.source)
        self.assertTrue(self.valid(out))
        self.assertEqual(out['point_times'], [90, 130])
        self.assertEqual([c['t'] for c in out['chapters']], [90, 130])
        self.assertEqual(bad['point_times'], [999, 999, 999])
        self.assertFalse(self.valid(self.scope['normalize']({**bad, 'summary': '所有测试均已通过。'}, self.source)))

    def test_ambiguous_quote_cannot_create_a_false_anchor(self):
        source = 'SUBTITLES:\n[0:00:00] 重复的话\n[0:01:00] 重复的话'
        out = {'chapters': [{'t': 0, 'title': '重复的话'}], 'points': []}
        self.assertFalse(self.scope['grounded'](self.scope['normalize'](out, source), source, out))

    def test_existing_routes_first_and_invalid_local_falls_through(self):
        for local_valid in (True, False):
            calls = []
            def provider(name, out):
                def respond(*args, **kwargs):
                    calls.append(name)
                    return out
                return respond
            fake = types.ModuleType('qwen_route.qwen')
            fake.attempt = provider('qwen4', {'ok': True} if local_valid else None)
            scope = load_functions('shiguang/llm.py', {'llm_json'}, __package__='qwen_route',
                                   SUMMARY_LANG='Chinese', CODEX_VIA_MAC=True, codex_ready=lambda: True,
                                   codex_json=provider('codex', None), antigravity_ready=lambda: True,
                                   ANTIGRAVITY_MODELS={'summarize': 'hydrogen'},
                                   mac_json=provider('antigravity', None), deepseek_json=provider('deepseek', {'ok': True}))
            with patch.dict(sys.modules, {'qwen_route.qwen': fake}):
                self.assertEqual(scope['llm_json']('{fields}', 'x', {'ok': 'bool'}, 100, {}, 'summarize',
                                                   validate=lambda out: out.get('ok') is True), {'ok': True})
            self.assertEqual(calls, ['codex', 'antigravity', 'qwen4'] + ([] if local_valid else ['deepseek']))

    def test_scope_and_size_gate_do_not_call_runtime(self):
        fake = types.ModuleType('qwen_gate.llm')
        fake.mac_json = Mock()
        scope = load_functions('shiguang/qwen.py', {'attempt', 'anchors'}, __package__='qwen_gate', ready=lambda: True)
        with patch.dict(sys.modules, {'qwen_gate.llm': fake}):
            for purpose, source in [('ask', self.source), ('summarize', 'x' * 6501), ('chapters', 'untimed')]:
                self.assertIsNone(scope['attempt']('', source, self.answer, purpose, None, {}, lambda x: True))
        fake.mac_json.assert_not_called()

    def test_bad_configuration_and_payload_fail_before_loading(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(runtime.config(directory))
            (Path(directory) / 'qwen4.json').write_text(json.dumps({'enabled': True, 'binary': '/missing', 'model': '/missing'}))
            with self.assertRaises(ValueError):
                runtime.config(directory)
        with patch.object(runtime.subprocess, 'Popen') as start:
            with self.assertRaises(ValueError):
                runtime.answer({'purpose': 'ask', 'model': 'qwen4'}, Mock(), {})
            start.assert_not_called()

    def test_runtime_crash_always_reaps_process(self):
        proc = Mock()
        proc.poll.return_value = 1
        with patch.object(runtime.subprocess, 'Popen', return_value=proc), patch.object(runtime, 'memory_available', return_value=80):
            with self.assertRaises(RuntimeError):
                runtime.answer({'purpose': 'chapters', 'model': 'qwen4', 'fields': ['chapters'],
                                'system': 's', 'user': 'u'}, Mock(), {'binary': 'runtime', 'model': 'weights'})
        proc.wait.assert_called_once()

    def test_memory_pressure_prevents_loading(self):
        with patch.object(runtime, 'memory_available', return_value=20), patch.object(runtime.subprocess, 'Popen') as start:
            with self.assertRaises(RuntimeError):
                runtime.answer({'purpose': 'chapters', 'model': 'qwen4', 'fields': ['chapters'],
                                'system': 's', 'user': 'u'}, Mock(), {'binary': 'runtime', 'model': 'weights'})
            start.assert_not_called()

    def test_context_overflow_and_truncated_output_reap_runtime(self):
        for overflow in (True, False):
            proc = Mock()
            proc.poll.return_value = None
            def response(request, **kwargs):
                url = request.full_url
                value = {'status': 'ok'} if url.endswith('/health') else \
                    {'prompt': 'rendered'} if url.endswith('/apply-template') else \
                    {'tokens': [1] * (1800 if overflow else 10)} if url.endswith('/tokenize') else \
                    {'choices': [{'finish_reason': 'length', 'message': {'content': '{'}}]}
                return io.BytesIO(json.dumps(value).encode())
            opener = Mock()
            opener.open.side_effect = response
            with patch.object(runtime.subprocess, 'Popen', return_value=proc), \
                    patch.object(runtime, 'memory_available', return_value=80), \
                    patch.object(runtime.urllib.request, 'build_opener', return_value=opener):
                with self.assertRaises((runtime.Unavailable, ValueError)):
                    runtime.answer({'purpose': 'chapters', 'model': 'qwen4', 'fields': ['chapters'],
                                    'system': 's', 'user': 'u'}, Mock(), {'binary': 'runtime', 'model': 'weights'})
            proc.terminate.assert_called_once()
            proc.wait.assert_called_once()

    def test_load_timeout_reaps_runtime(self):
        proc = Mock()
        proc.poll.return_value = None
        with patch.object(runtime.subprocess, 'Popen', return_value=proc), \
                patch.object(runtime, 'memory_available', return_value=80), \
                patch.object(runtime.time, 'monotonic', side_effect=[0, 46]):
            with self.assertRaises(TimeoutError):
                runtime.answer({'purpose': 'chapters', 'model': 'qwen4', 'fields': ['chapters'],
                                'system': 's', 'user': 'u'}, Mock(), {'binary': 'runtime', 'model': 'weights'})
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()

    def test_speech_transcription_uses_same_local_model_lock(self):
        import threading
        lock = threading.Lock()
        def transcribe(audio, lang):
            self.assertTrue(lock.locked())
            return lang, audio
        fn = load_functions('mac/mac_worker.py', {'transcribe'}, LOCAL_MODEL_LOCK=lock, transcribe_audio=transcribe)
        self.assertEqual(fn['transcribe']([1], 'zh'), ('zh', [1]))
        self.assertFalse(lock.locked())


if __name__ == '__main__':
    unittest.main()

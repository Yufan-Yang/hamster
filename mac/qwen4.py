"""Bounded on-demand Qwen4 inference. No daemon remains after a task."""
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

MODEL = 'qwen4'


class Unavailable(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def memory_available():
    if sys.platform != 'darwin':
        return 100
    result = subprocess.run(['/usr/bin/memory_pressure', '-Q'], capture_output=True, text=True, timeout=3)
    match = re.search(r'free percentage:\s*(\d+)', result.stdout)
    return int(match[1]) if result.returncode == 0 and match else 0


def config(folder):
    p = Path(folder) / 'qwen4.json'
    if not p.is_file():
        return None
    c = json.loads(p.read_text())
    if not c.get('enabled'):
        return None
    if not all(Path(c.get(k, '')).is_file() for k in ('binary', 'model')):
        raise ValueError('Qwen4 model or runtime is missing')
    return c


def answer(payload, beat, settings, timeout=145):
    if payload.get('model') != MODEL or payload.get('purpose') not in ('summarize', 'chapters'):
        raise ValueError('unsupported Qwen4 task')
    if not isinstance(payload.get('fields'), list) or not payload['fields']:
        raise ValueError('missing fields')
    system, user = payload.get('system'), payload.get('user')
    if not isinstance(system, str) or not isinstance(user, str) or len((system + user).encode()) > 8500:
        raise ValueError('context limit')
    if memory_available() < 60:
        raise Unavailable('resource_busy')
    started = time.monotonic()
    deadline = started + timeout
    key = secrets.token_hex(24)
    address = 'http://127.0.0.1:1340'
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key}
    # Never inherit an external proxy for loopback inference.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path, value=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Qwen4 deadline')
        req = urllib.request.Request(address + path, headers=headers,
                                     data=json.dumps(value).encode() if value is not None else None)
        limit = 3 if path == '/health' else 10 if path in ('/apply-template', '/tokenize') else 120
        with opener.open(req, timeout=min(remaining, limit)) as r:
            return json.load(r)

    args = [settings['binary'], '-m', settings['model'], '--alias', MODEL,
            '--load-mode', 'mmap', '--lazy-mode', 'on', '--no-warmup', '-ngl', '0',
            '--no-op-offload', '-t', '6', '-tb', '6', '-b', '32', '-ub', '32',
            '-c', '2048', '-np', '1', '--fit', 'off', '--host', '127.0.0.1',
            '--port', '1340', '--no-webui', '--api-key', key]
    with tempfile.TemporaryFile() as logs:
        proc = subprocess.Popen(args, stdout=logs, stderr=logs)
        try:
            last_beat = 0
            while True:
                if proc.poll() is not None:
                    raise RuntimeError('Qwen4 runtime exited')
                now = time.monotonic()
                if now - last_beat >= 5:
                    if memory_available() < 10:
                        raise Unavailable('resource_busy')
                    beat()
                    last_beat = now
                if now > min(deadline, started + 45):
                    raise TimeoutError('Qwen4 loading deadline')
                try:
                    if request('/health').get('status') == 'ok':
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(.3)
            messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]
            template = request('/apply-template', {'messages': messages,
                                                  'chat_template_kwargs': {'enable_thinking': False}})['prompt']
            tokens = request('/tokenize', {'content': template, 'add_special': True})['tokens']
            if len(tokens) + 520 > 2048:
                raise Unavailable('context_limit')
            # Heartbeat independently while a synchronous HTTP response is generated.
            import threading
            done, lost = threading.Event(), []

            def heartbeat():
                while not done.wait(5):
                    try:
                        if memory_available() < 10:
                            raise Unavailable('resource_busy')
                        beat()
                    except Exception as exc:
                        lost.append(exc)
                        proc.terminate()
                        return
            thread = threading.Thread(target=heartbeat, daemon=True)
            thread.start()
            try:
                res = request('/v1/chat/completions', {
                    'model': MODEL, 'messages': messages, 'temperature': 0, 'max_tokens': 512,
                    'chat_template_kwargs': {'enable_thinking': False},
                    'response_format': {'type': 'json_object'}})
            except (OSError, ValueError):
                if lost:
                    raise lost[0]
                raise
            finally:
                done.set()
                thread.join(timeout=6)
            if lost:
                raise RuntimeError('Qwen4 task lease lost')
            choice = res['choices'][0]
            if choice.get('finish_reason') != 'stop':
                raise ValueError('incomplete Qwen4 response')
            out = json.loads(choice['message']['content'])
            if not isinstance(out, dict) or set(out) != set(payload['fields']):
                raise ValueError('invalid Qwen4 fields')
            usage = res.get('usage') or {}
            return {'engine': MODEL, 'model': MODEL, 'out': out,
                    'tokens_in': int(usage.get('prompt_tokens') or 0),
                    'tokens_out': int(usage.get('completion_tokens') or 0),
                    'seconds': round(time.monotonic() - started, 2)}
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

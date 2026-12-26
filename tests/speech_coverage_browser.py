"""Exercise the authorized, per-part subtitle hint on an isolated synthetic library."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare  # noqa: E402


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def run():
    with tempfile.TemporaryDirectory() as root:
        core, _ = prepare(root, 20, 40)
        cases = [
            ({'quality': {'coverage': 'sparse'}}, 'zh', True),
            ({'audio_seconds': 599, 'quality': {'words': 2, 'speech_windows': 4}}, 'zh', False),
            ({'audio_seconds': 600, 'quality': {'words': 5, 'speech_windows': 5}}, 'zh', True),
            ({'audio_seconds': 600, 'quality': {'words': 2}}, 'zh', False),
            ({'quality': {'coverage': 'sparse'}}, 'en', False),
            ({'audio_seconds': 600, 'quality': {'coverage': 'normal', 'words': 1, 'speech_windows': 2}}, 'zh', False),
            ({'quality': {'coverage': 'unrecognized'}}, None, True),
            ({'quality': {'coverage': 'unrecognized'}}, 'zh', False),
        ]
        files = []
        for part, (_, language, _) in enumerate(cases):
            media = core.MEDIA / f'part-{part}.mp4'
            if files:
                shutil.copyfile(files[0], media)
            else:
                subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                                'color=c=black:s=160x90:r=10', '-t', '2', '-c:v', 'libx264', '-threads', '1',
                                str(media)], check=True, timeout=30)
            if language:
                media.with_suffix(f'.{language}.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\nFixture\n')
            files.append(str(media))
        analysis = {'speech': {str(i): case[0] for i, case in enumerate(cases)}}
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) "
               "VALUES('user:performance-qa','https://example.test/coverage','Coverage','done',?,?,?,?)",
               (json.dumps(files), json.dumps(analysis), time.time(), time.time()))
        jid = core.q('SELECT MAX(id) FROM jobs', one=True)[0]
        server = make_server('127.0.0.1', 0, core.app, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                chrome = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
                browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium')
                                             or (chrome if Path(chrome).is_file() else None), args=['--mute-audio'])
                context = browser.new_context(service_workers='block')
                assert context.request.post(url + '/api/login', data={'name': 'performance-qa',
                                                                     'password': 'disposable-qa-password'}).ok
                page = context.new_page()
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(url)
                page.wait_for_function('workspaceLoaded && !workspaceLoading')
                for width in (390, 1440):
                    page.set_viewport_size({'width': width, 'height': 950})
                    for part, (_, language, expected) in enumerate(cases):
                        page.evaluate('([id,part]) => openWatch(id,part)', [jid, part])
                        note = page.locator('#subtitleCoverage')
                        assert not note.is_visible()
                        page.locator('#playbackSettings > summary').click()
                        menu = page.get_by_role('combobox', name='字幕语言')
                        assert menu.is_visible() == bool(language)
                        assert note.count() == int(expected), (width, part)
                        if not language:
                            assert note.is_visible() and note.inner_text() == '未识别到可用对白，未生成字幕'
                        elif expected:
                            assert menu.get_attribute('aria-describedby') == 'subtitleCoverage'
                            assert note.is_visible() and note.inner_text() == '检测到的语音很少，字幕可能不完整'
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                assert not errors, errors
                browser.close()
                print('PASS subtitle coverage visibility, part switching and layout at 390px and 1440px')
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

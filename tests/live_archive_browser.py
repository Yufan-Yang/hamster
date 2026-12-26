"""Seek a generated MKV through the archive with a real browser and two isolated accounts."""
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def check(browser, base, rid, second_id, mkv):
    owner = browser.new_context(service_workers='block', viewport={'width': 390, 'height': 844})
    other = browser.new_context(service_workers='block')
    for ctx, name in ((owner, 'performance-qa'), (other, 'other')):
        assert ctx.request.post(base + '/api/login', data={'name': name, 'password': 'disposable-qa-password'}).ok
    url = f'{base}/api/live/recordings/{rid}/media'
    headers = {'Range': 'bytes=0-31'}
    response = owner.request.get(url, headers=headers)
    assert response.status == 206, response.status
    assert 'no-store' in response.headers['cache-control']
    match = re.fullmatch(r'bytes 0-31/([0-9]+)', response.headers.get('content-range', ''))
    assert match and int(match[1]) > 32, response.headers.get('content-range')
    assert response.headers['content-length'] == '32' and len(response.body()) == 32
    assert response.headers['content-type'].startswith('video/mp4') and response.body()[4:8] == b'ftyp'
    total = int(match[1])
    head = owner.request.head(url)
    assert head.ok and int(head.headers['content-length']) == total
    tail = owner.request.get(url, headers={'Range': 'bytes=-16'})
    assert tail.status == 206 and tail.headers['content-range'] == f'bytes {total-16}-{total-1}/{total}'
    assert len(tail.body()) == 16
    assert other.request.get(url, headers=headers).status in (403, 404)
    assert other.request.get(url).status in (403, 404)
    other.close()

    errors = []
    page = owner.new_page()
    page.set_default_timeout(10000)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
    page.goto(base)
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    page.locator('#workspaceNav').get_by_text('直播记录', exact=True).click()
    session = page.locator('.lv-session').filter(has_text='归档测试')
    session.locator('summary').click()
    session.get_by_role('button').first.click()
    video = page.locator('#liveModal video')
    expect(video).to_be_visible()
    page.wait_for_function("""() => {
        const v = document.querySelector('#liveModal video');
        return v?.readyState >= 2 && Number.isFinite(v.duration) && Math.abs(v.duration - 20) < .5;
    }""")
    video.evaluate('v => {v.muted=true; return v.play()}')
    page.wait_for_function("document.querySelector('#liveModal video').currentTime > 0")
    video.evaluate('v => {v.pause(); v.currentTime=12}')
    page.wait_for_function("""() => {
        const v = document.querySelector('#liveModal video');
        return !v.error && !v.seeking && v.readyState >= 2 && Math.abs(v.currentTime - 12) < .2;
    }""")
    controls = page.get_by_role('group', name='同场录播')
    previous = controls.get_by_role('button', name='上一段')
    following = controls.get_by_role('button', name='下一段')
    expect(previous).to_be_disabled()
    following.click()
    expect(following).to_be_disabled()
    expect(controls).to_contain_text('第 2 / 2 段')
    expect(video).to_have_attribute('src', f'/api/live/recordings/{second_id}/media')
    page.wait_for_function("document.querySelector('#liveModal video')?.readyState >= 2")
    previous.click()
    expect(video).to_have_attribute('src', f'/api/live/recordings/{rid}/media')
    expect(previous).to_be_disabled()
    page.go_back()
    expect(page.locator('#liveModal')).to_have_count(0)
    # A warm cache must not bypass a missing original. Restore it and retry in place.
    saved = mkv.rename(mkv.with_suffix('.missing'))
    try:
        assert owner.request.get(url, headers=headers).status == 404
        session.get_by_role('button').first.click()
        retry = page.locator('#liveModal').get_by_role('button', name='重新加载')
        expect(retry).to_be_visible()
    finally:
        saved.rename(mkv)
    retry.click()
    page.wait_for_function("document.querySelector('#liveModal video')?.readyState >= 2")
    expect(retry).to_have_count(0)
    page.locator('#liveModal').get_by_role('button', name='关闭').click()
    expect(page.locator('#liveModal')).to_have_count(0)
    assert session.evaluate('el => el.open') and not errors, errors
    owner.close()
    print('PASS archive owner-only MP4 ranges, duration, play, seek to 12s, close and retry')


def run():
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    with tempfile.TemporaryDirectory(prefix='live-archive-') as folder:
        core, _ = prepare(folder, 15, 30)
        from shiguang import live, library
        core.LIVE_ARCHIVE_ONLY = True
        assert live.ROOT.resolve().is_relative_to(Path(folder).resolve())
        assert library.PLAY_CACHE.resolve().is_relative_to(Path(folder).resolve())
        live.ROOT.mkdir(exist_ok=True, parents=True)
        mkv = live.ROOT / 'archive.mkv'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=12',
                        '-t', '20', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'ultrafast', '-g', '12',
                        '-threads', '1', str(mkv)], check=True, timeout=30)
        owner = 'user:performance-qa'
        core.q("INSERT INTO live_sessions(key,source_id,owner,title,started) VALUES('qa',7,?,'归档测试',?)",
               (owner, time.time()))
        core.q("INSERT INTO live_recordings(owner,source_id,session_key,seq,duration,path) VALUES(?,7,'qa',1,20,?)",
               (owner, str(mkv)))
        second = live.ROOT / 'second.mkv'
        shutil.copyfile(mkv, second)
        core.q("INSERT INTO live_recordings(owner,source_id,session_key,seq,offset,duration,path) VALUES(?,7,'qa',2,20,20,?)",
               (owner, str(second)))
        rid, second_id = [row[0] for row in core.q("SELECT id FROM live_recordings WHERE session_key='qa' ORDER BY seq")]
        server = make_server('127.0.0.1', 0, core.app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                chrome = os.environ.get('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
                browser = (pw.webkit.launch(executable_path=os.environ['WEBKIT']) if os.environ.get('WEBKIT')
                           else pw.chromium.launch(executable_path=chrome))
                check(browser, f'http://127.0.0.1:{server.server_port}', rid, second_id, mkv)
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

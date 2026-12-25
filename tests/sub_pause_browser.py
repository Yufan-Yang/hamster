#!/usr/bin/env python3
"""Exercise pause/resume through Chromium and real local HTTP, using a disposable subscription feed."""
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix='shiguang-sub-pause-', dir=os.environ.get('QA_TMPDIR'))
STATE = Path(TEMP.name)
os.environ.update(DB_PATH=str(STATE / 'test.db'), STATE_DIR=str(STATE / 'state'), MEDIA_ROOT=str(STATE / 'media'),
                  GRABBER_PASSWORD='', TELEGRAM_BOT_TOKEN='', LLM_API_KEY='', PLEX_TOKEN='', COMPUTE_TOKEN='qa-only')
sys.path.insert(0, str(ROOT))
from shiguang import channels, core, web  # noqa: E402

OWNER = 'a' * 32
CHANNEL = '摄影教室'
EXISTING_URL = 'https://example.test/episode/1'
NEW_URL = 'https://example.test/episode/2'


def seed():
    core.MEDIA.mkdir(parents=True)
    core.init_db()
    web.setup_app()
    now = time.time()
    seen = json.dumps([core.link_key(EXISTING_URL)])
    core.q('INSERT INTO subs(owner,name,platform,key,url,checked,created,backfill,seen) VALUES(?,?,?,?,?,?,?,?,?)',
           (OWNER, CHANNEL, 'youtube', 'studio', 'https://example.test/studio', now, now, 5, seen))
    sid = core.q('SELECT id FROM subs', one=True)['id']
    core.q("INSERT INTO jobs(owner,source,url,key,title,status,created,updated) VALUES(?,?,?,?,?,'queued',?,?)",
           (OWNER, f'sub:{sid}', EXISTING_URL, core.link_key(EXISTING_URL), '已排队的一集', now, now))
    return sid


def queued_jobs(sid):
    return [dict(row) for row in core.q('SELECT id,owner,url,key,title,status,cancel,updated FROM jobs WHERE source=? ORDER BY id',
                                        (f'sub:{sid}',))]


def run_browser(page, url, sid):
    feed = {'name': CHANNEL, 'avatar': '', 'total': 2,
            'entries': [{'url': NEW_URL, 'title': '刚更新的一集'}, {'url': EXISTING_URL, 'title': '已排队的一集'}]}
    nav = page.locator('#libraryPages').get_by_role('button', name='追更', exact=True)
    card = page.locator(f'#subs [data-source-sub="{sid}"]')
    pause = card.get_by_role('button', name='暂停追更', exact=True)
    resume = card.get_by_role('button', name='恢复追更', exact=True)
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))

    def click_action(button, action):
        with page.expect_response(lambda response: response.request.method == 'POST'
                                  and urlsplit(response.url).path == f'/api/subs/{sid}/{action}') as response:
            button.click()
        assert response.value.ok, (action, response.value.status, response.value.text())

    before = queued_jobs(sid)
    assert len(before) == 1 and before[0]['status'] == 'queued'
    page.goto(url)
    nav.click()
    expect(card).to_contain_text(CHANNEL)
    click_action(pause, 'pause')
    expect(card).to_contain_text('已暂停')
    expect(resume).to_be_visible()

    page.reload()
    nav.click()
    expect(card).to_contain_text('已暂停')
    expect(resume).to_be_visible()
    assert queued_jobs(sid) == before
    # Run a real scheduler check; only the external platform's feed is replaced.
    with patch.object(channels, 'list_channel', return_value=feed) as listing:
        channels.check_sub(sid)
        listing.assert_not_called()
        assert queued_jobs(sid) == before
        click_action(resume, 'resume')
        expect(pause).to_be_visible()
        expect(resume).to_have_count(0)
        assert queued_jobs(sid) == before
        channels.check_sub(sid)
        listing.assert_called_once()
    after = queued_jobs(sid)
    assert len(after) == 2 and after[0] == before[0] and after[1]['url'] == NEW_URL and after[1]['status'] == 'queued', after
    page.reload()
    nav.click()
    expect(pause).to_be_visible()
    expect(card).to_contain_text('下载中/排队 2')
    assert not errors, errors
    print('PASS subscription card pauses and resumes across reloads; old queued job survives and new feed item queues once.')


def main():
    sid = seed()
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server = make_server('127.0.0.1', 0, core.app, threaded=True)
    url = f'http://127.0.0.1:{server.server_port}'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        executable = os.environ.get('CHROMIUM') or shutil.which('chromium')
        if not executable and sys.platform == 'darwin':
            installed = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
            executable = str(installed) if installed.exists() else None
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=executable, args=['--disable-gpu'])
            try:
                context = browser.new_context(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True,
                                              service_workers='block')
                context.add_cookies([{'name': web.DEVICE_COOKIE, 'value': OWNER, 'url': url}])
                context.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(url).netloc
                              else route.abort())
                page = context.new_page()
                page.set_default_timeout(15000)
                run_browser(page, url, sid)
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        core.DB.close()
        TEMP.cleanup()


if __name__ == '__main__':
    main()

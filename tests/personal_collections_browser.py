#!/usr/bin/env python3
"""Desktop and mobile Chromium acceptance with a real local HTTP server and disposable library.

Run with the application's Python environment, Playwright, ffmpeg and Chromium.
CHROMIUM can name an installed Chromium or Chrome binary. QA_TMPDIR selects the test-output directory.
"""
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(tempfile.mkdtemp(prefix='shiguang-collections-browser-', dir=os.environ.get('QA_TMPDIR')))
os.environ.update(DB_PATH=str(OUT / 'qa.db'), STATE_DIR=str(OUT / 'state'), MEDIA_ROOT=str(OUT / 'media'),
                  GRABBER_PASSWORD='', COMPUTE_TOKEN='qa-only', TELEGRAM_BOT_TOKEN='', LLM_API_KEY='', PLEX_TOKEN='')
sys.path.insert(0, str(ROOT))
from shiguang import core, web  # noqa: E402

USER = '测试-collections'
PASSWORD = 'temporary-qa-password'
OWNER = 'user:' + USER
FIRST = '摄影布光基础'
SECOND = '风味咖啡指南'
SECRET = '私人影片样本'
NAMED = '周末观看'
PRIVATE_NAME = '私密回顾'
results = []
errors = []


def seed():
    core.MEDIA.mkdir(parents=True)
    core.init_db()
    web.setup_app()
    core.q('INSERT INTO users(name,pw,created) VALUES(?,?,?)', (USER, generate_password_hash(PASSWORD), time.time()))
    template = OUT / 'sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=160x90:r=2',
                    '-t', '4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', str(template)], check=True, timeout=45)
    paths = {}
    for n, title in enumerate((FIRST, SECOND, SECRET), start=1):
        path = core.MEDIA / f'fixture-{n}.mp4'
        shutil.copyfile(template, path)
        now = time.time()
        core.q("INSERT INTO jobs(owner,url,title,status,analysis,created,updated,files) VALUES(?,?,?,'done',?,?,?,?)",
               (OWNER, f'https://example.test/fixture/{n}', title, json.dumps({'title': title, 'library':'Videos'}),
                now, now, json.dumps([str(path)])))
        paths[title] = path
        core.q('INSERT INTO probes(path,mtime,duration,vcodec) VALUES(?,?,4,?)', (str(path), path.stat().st_mtime, 'h264'))
    hidden = core.q('SELECT id FROM jobs WHERE title=?', (SECRET,), one=True)[0]
    web.privacy_set(OWNER, [], [hidden])
    return paths


def open_page(context, url):
    page = context.new_page()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_default_timeout(15000)
    page.goto(url, wait_until='domcontentloaded')
    return page


def login(page):
    page.locator('#avatar').click()
    page.locator('#username').fill(USER)
    page.locator('#password').fill(PASSWORD)
    page.locator('#authBtn').click()
    expect(card(page, FIRST)).to_be_visible()


def card(page, title):
    return page.locator('#grid .card').filter(has=page.get_by_text(title, exact=True))


def open_lists(page):
    page.get_by_role('button', name='稍后看与合集', exact=True).click()
    expect(page.locator('#pcCollection')).to_be_enabled()


def choose_list(page, name):
    option = page.locator('#pcCollection option').filter(has_text=name)
    page.locator('#pcCollection').select_option(option.get_attribute('value'))
    expect(page.locator('#pcCollection')).to_be_enabled()


def close_panel(page, selector):
    page.locator(selector).get_by_role('button', name='关闭', exact=True).click()
    expect(page.locator(selector)).to_be_hidden()


def make_list(page, name):
    page.locator('#pcNew').click()
    page.locator('#pcName').fill(name)
    page.locator('#pcSaveName').click()
    expect(page.locator('#pcCollection option:checked')).to_contain_text(name)
    expect(page.locator('#pcCollection')).to_be_enabled()


def quick_save(page, title):
    with page.expect_response(lambda r: r.url.endswith('/api/collections/later/items') and r.request.method == 'POST') as response:
        card(page, title).get_by_role('button', name='＋ 稍后看', exact=True).click()
    assert response.value.ok


def archive(page, title):
    page.locator('#organize summary').click()
    page.locator('#manageBtn').click()
    card(page, title).click()
    page.locator('#selRemove').click()
    page.locator('#removeGo').click()
    expect(card(page, title)).to_have_count(0)


def desktop(page):
    for title in (FIRST, SECOND):
        quick_save(page, title)
    open_lists(page)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([FIRST, SECOND])
    page.locator('#pcMembers').get_by_role('button', name='上移 ' + SECOND, exact=True).click()
    expect(page.locator('#pcMembers .pc-title')).to_have_text([SECOND, FIRST])
    make_list(page, NAMED)
    choose_list(page, '稍后看')
    page.locator('#pcSelectAll').check()
    expect(page.locator('#pcSelected')).to_contain_text('2')
    page.locator('#pcMove').click()
    expect(page.locator('#pcMembers .pc-member')).to_have_count(0)
    choose_list(page, NAMED)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([SECOND, FIRST])
    expect(page.locator('#pcError')).to_be_hidden()
    page.screenshot(path=str(OUT / 'desktop.png'))
    close_panel(page, '#personalCollectionsSheet')
    results.append('desktop quick save, manual order and bulk move')


def mobile(page, paths):
    # This separate browser context logs into the same account, as a second device would.
    open_lists(page)
    choose_list(page, NAMED)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([SECOND, FIRST])
    assert page.locator('.personal-collections-sheet').evaluate('(e) => e.scrollWidth <= e.clientWidth + 1')
    page.screenshot(path=str(OUT / 'mobile.png'))
    close_panel(page, '#personalCollectionsSheet')
    archive(page, SECOND)
    open_lists(page)
    choose_list(page, NAMED)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([FIRST])
    close_panel(page, '#personalCollectionsSheet')
    if not page.locator('#libraryTools').evaluate('e=>e.open'):page.locator('#libraryTools summary').click()
    page.get_by_role('button', name='回收站', exact=True).click()
    row = page.locator('#trashList .trash-row').filter(has_text=SECOND)
    row.get_by_role('checkbox').check()
    with page.expect_response(lambda r: r.url.endswith('/api/trash/preview') and r.request.method == 'POST') as preview:
        page.locator('#trashSelected').click()
    estimate = preview.value.json()
    disk = paths[SECOND].stat()
    assert estimate['file_bytes'] == disk.st_size and estimate['reclaimable_bytes'] == disk.st_blocks * 512
    expected_size = page.evaluate('(size) => bytes(size)', disk.st_size)
    expect(page.locator('#trashPreview')).to_contain_text('已知文件大小 ' + expected_size)
    expect(page.locator('#trashPreview')).to_contain_text('预计可释放')
    expect(page.locator('#trashPreview')).to_contain_text('自动清理')
    assert paths[SECOND].is_file()
    assert page.locator('.trash-sheet').evaluate('(e) => e.scrollWidth <= e.clientWidth + 1')
    page.screenshot(path=str(OUT / 'trash-preview.png'))
    page.locator('#trashCancel').click()
    row.get_by_role('button', name='恢复', exact=True).click()
    expect(row).to_have_count(0)
    close_panel(page, '#trashSheet')
    open_lists(page)
    choose_list(page, NAMED)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([SECOND, FIRST])
    close_panel(page, '#personalCollectionsSheet')
    archive(page, SECOND)
    if not page.locator('#libraryTools').evaluate('e=>e.open'):page.locator('#libraryTools summary').click()
    page.get_by_role('button', name='回收站', exact=True).click()
    row.get_by_role('button', name='永久删除', exact=True).click()
    expect(page.locator('#trashPreview')).to_contain_text('预计可释放')
    page.locator('#trashDeleteGo').click()
    expect(page.locator('#trashReceipt')).to_contain_text('已永久删除 1 条记录')
    assert not paths[SECOND].exists() and paths[FIRST].is_file() and paths[SECRET].is_file()
    close_panel(page, '#trashSheet')
    results.append('mobile cross-device order, archive, cancel preview, restore, confirmed deletion')


def show_private_library(page):
    page.locator('#avatar').click(click_count=3, delay=50)
    page.locator('#unlockPw').fill(PASSWORD)
    page.locator('#unlockPw').press('Enter')
    page.locator('#revealBox').check()
    expect(card(page, SECRET)).to_be_attached()
    page.locator('#privacySheet').get_by_role('button', name='完成', exact=True).click()


def privacy(page):
    expect(card(page, SECRET)).to_have_count(0)
    show_private_library(page)
    quick_save(page, SECRET)
    open_lists(page)
    expect(page.locator('#pcMembers .pc-title')).to_have_text([SECRET])
    make_list(page, PRIVATE_NAME)
    private_id = page.locator('#pcCollection').input_value()
    close_panel(page, '#personalCollectionsSheet')
    page.locator('#privState').get_by_role('button', name='隐藏', exact=True).click()
    expect(card(page, FIRST)).to_be_visible()
    open_lists(page)
    expect(page.locator('#pcCollection option').filter(has_text=PRIVATE_NAME)).to_have_count(0)
    expect(page.locator('#pcMembers .pc-member')).to_have_count(0)
    assert page.context.request.get(page.url.rstrip('/') + '/api/collections/' + private_id).status == 404
    close_panel(page, '#personalCollectionsSheet')
    results.append('private list name, titles and counts vanish on lock')


def revoked_trash_preview(page, paths):
    show_private_library(page)
    archive(page, SECRET)
    if not page.locator('#libraryTools').evaluate('e=>e.open'):page.locator('#libraryTools summary').click()
    page.get_by_role('button', name='回收站', exact=True).click()
    row = page.locator('#trashList .trash-row').filter(has_text=SECRET)
    row.get_by_role('checkbox').check()
    expect(page.locator('#trashSelected')).to_be_enabled()

    # Isolate the preview endpoint's denial from the independent background lock.
    # Abort/epoch-fence in-flight progress responses before revoking this token.
    page.evaluate('pauseJobChanges(); clearTimeout(pollTimer)')
    # Revoke the isolated server token while the browser still holds its old private view.
    token = page.evaluate('privacyToken')
    removed = web.privacy_tokens.pop(token)
    assert removed['owner'] == OWNER and removed['reveal']
    with page.expect_response(lambda r: r.url.endswith('/api/trash/preview') and r.request.method == 'POST') as preview:
        page.locator('#trashSelected').click()
    assert preview.value.status == 403
    expect(page.locator('#trashSheet')).to_be_hidden()
    expect(page.locator('#trashList .trash-row')).to_have_count(0)
    expect(page.locator('#trashPreview')).to_have_text('')
    expect(page.locator('#trashReceipt')).to_have_text('')
    assert SECRET not in page.locator('#trashSheet').text_content()
    assert paths[SECRET].is_file()
    assert core.q('SELECT count(*) FROM job_trash WHERE owner=?', (OWNER,), one=True)[0] == 1
    results.append('revoked server token denies preview and discards private trash DOM and selection')


def main():
    paths = seed()
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server = make_server('127.0.0.1', 0, core.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as playwright:
            chrome = os.environ.get('CHROMIUM') or shutil.which('chromium')
            if not chrome and sys.platform == 'darwin':
                installed = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
                chrome = str(installed) if installed.exists() else None
            browser = playwright.chromium.launch(executable_path=chrome, headless=True, args=['--disable-gpu'])
            try:
                for small in (False, True):
                    context = browser.new_context(viewport={'width':390 if small else 1280, 'height':844 if small else 900},
                                                  is_mobile=small, has_touch=small, service_workers='block')
                    page = None
                    try:
                        context.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).hostname == '127.0.0.1' else route.abort())
                        page = open_page(context, url)
                        login(page)
                        if small:
                            mobile(page, paths)
                            privacy(page)
                            revoked_trash_preview(page, paths)
                        else:
                            desktop(page)
                    except Exception:
                        if page is not None and not page.is_closed():
                            page.screenshot(path=str(OUT / 'failure.png'), timeout=3000)
                        raise
                    finally:
                        context.close()
                assert not errors, errors
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        report = {'passed': len(results) == 4 and not errors, 'scenarios': results, 'page_errors': errors}
        (OUT / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print('Browser report:', OUT, report, flush=True)


if __name__ == '__main__':
    main()

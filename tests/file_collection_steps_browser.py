"""Back out of file destination, trash and collection actions in a disposable library."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def exercise(page, jid):
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    page.evaluate('openFiles()')
    dlg = page.locator('dialog.file-manager')
    dlg.get_by_label('Source 详情', exact=True).click()
    favorite = dlg.locator('aside').get_by_text('收藏', exact=True)
    if favorite.is_visible():
        favorite.click()
    expect(dlg.locator('aside').get_by_text('取消收藏', exact=True)).to_be_visible()
    favorites = dlg.locator('nav').get_by_text('收藏', exact=True)
    favorites.click()
    dlg.locator('.folder').get_by_text('Source', exact=True).click()
    dlg.locator('[data-more]').click()
    expect(dlg.locator('.file-row')).to_have_count(104)
    dlg.locator('.file-path summary').click()
    dlg.get_by_text('多选文件', exact=True).click()
    check = dlg.get_by_label('选择 one.txt')
    move = dlg.get_by_text('批量移动', exact=True)
    expect(move).to_be_disabled()
    check.check()
    expect(move).to_be_enabled()
    assert dlg.evaluate('d => d.scrollTop > 0 && d.scrollWidth <= d.clientWidth + 1')
    assert move.evaluate("""button => {
        const r = button.getBoundingClientRect();
        return button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }""")
    dlg.locator('.file-crumbs button').first.click()
    expect(check).to_be_checked()
    move.click()
    dlg.locator('.file-crumbs button').first.click()
    dlg.locator('.folder').get_by_text('Destination', exact=True).click()
    dlg.get_by_text('移到这里', exact=True).click()
    dlg.get_by_text('取消批量操作', exact=True).click()
    expect(check).to_be_checked()
    page.keyboard.press('Escape')
    expect(check).to_have_count(0)
    expect(dlg.locator('.file-row')).to_have_count(104)
    dlg.get_by_text('one.txt', exact=True).click()
    page.go_back()
    expect(dlg.locator('aside')).to_be_hidden()
    page.go_back()
    expect(favorites).to_have_attribute('aria-pressed', 'true')
    expect(dlg.get_by_role('button', name='Source', exact=True)).to_be_focused()
    dlg.locator('[data-close]').click()
    page.evaluate('openTrash()')
    row = page.locator('#trashList [data-select]').first
    row.check()
    expect(page.locator('#trashEmpty')).to_be_hidden()
    expect(page.locator('#trashSelected')).to_contain_text('删除所选')
    page.locator('#trashSelected').click()
    expect(page.locator('#trashConfirm')).to_be_visible()
    page.go_back()
    expect(page.locator('#trashConfirm')).to_be_hidden()
    expect(row).to_be_checked()
    page.locator('#trashClearSelection').click()
    expect(row).not_to_be_checked()
    expect(page.locator('#trashEmpty')).to_be_visible()
    page.locator('.trash-heading button').click()
    expect(page.locator('#trashSheet')).to_be_hidden()
    page.evaluate('id=>openPersonalCollections([id])', jid)
    page.locator('#pcNew').click()
    name = '新合集' + str(page.viewport_size['width'])
    page.locator('#pcName').fill(name)
    expect(page.locator('#pcAdd')).to_be_hidden()
    page.get_by_role('button', name='创建并加入').click()
    expect(page.locator('#personalCollectionsSheet')).to_be_hidden()
    page.evaluate('openPersonalCollections()')
    selector = page.locator('#pcCollection')
    created = selector.locator('option').filter(has_text=name)
    expect(created).to_contain_text('· 1')
    selector.select_option(created.get_attribute('value'))
    expect(page.locator(f'#pcMembers [data-member="{jid}"]')).to_be_visible()
    page.locator('#personalCollectionsSheet').get_by_text('关闭', exact=True).click()
    page.evaluate('id=>saveForLater(id)', jid)
    page.evaluate('openPersonalCollections()')
    member = page.locator('#pcMembers input').first
    member.check()
    page.locator('#pcRefresh').click()
    expect(member).to_be_enabled()
    expect(member).to_be_checked()
    page.locator('#pcNew').click()
    page.keyboard.press('Escape')
    expect(page.locator('#pcForm')).to_be_hidden()
    expect(member).to_be_checked()
    if page.viewport_size['width'] == 390:
        assert page.evaluate('id => !state.jobs.some(item => item.id === id)', jid)
    page.locator('#pcMembers .pc-title').first.click()
    expect(page.locator('#watchBody video')).to_be_visible()
    if page.viewport_size['width'] == 390:
        assert page.evaluate('id => !state.jobs.some(item => item.id === id && !item.resume_only)', jid)
        page.go_back()
    else:
        page.locator('#watch .wbar button').first.click()
    expect(page.locator('#watch')).to_be_hidden()
    expect(member).to_be_checked()
    expect(page.locator('#pcMembers .pc-title').first).to_be_focused()
    page.locator('#pcSelected button').click()
    expect(member).not_to_be_checked()
    expect(page.locator('#pcRemove')).to_be_hidden()


def run():
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(GRABBER_FILE_OPERATIONS='copy,move', GRABBER_FILE_ROOTS='{"qa":"performance-qa"}')
        core, _ = prepare(directory, 20, 10)
        from shiguang import file_browser, file_index, trash
        root = core.MEDIA / 'Files' / 'qa'
        (root / 'Source').mkdir(parents=True)
        (root / 'Destination').mkdir()
        source = root / 'Source' / 'one.txt'
        source.write_text('Fixture')
        for n in range(103):
            (source.parent / f'item{n:03}.txt').write_text('Fixture')
        for rid in file_browser.sync_roots(core.DB):
            while file_index.scan_batch(core.DB, rid) == 'scanning':
                pass
        movie = core.MEDIA / 'short.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:r=5',
                        '-t', '3', '-c:v', 'libx264', '-threads', '1', str(movie)], check=True)
        core.q("INSERT INTO jobs(owner,url,title,status,files,created,updated) VALUES"
               "('user:performance-qa','https://example.test/step','Test','done',?,?,?)",
               (json.dumps([str(movie)]), time.time(), time.time()))
        jid = core.q("SELECT MAX(id) FROM jobs", one=True)[0]
        trash.trash_job(core.q("SELECT MIN(id) FROM jobs WHERE owner='user:performance-qa'", one=True)[0])
        server = make_server('127.0.0.1', 0, core.app, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                chrome = os.getenv('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
                browser = (pw.webkit.launch(executable_path=os.environ['WEBKIT']) if os.getenv('WEBKIT')
                           else pw.chromium.launch(executable_path=chrome, args=['--mute-audio']))
                for width in (390, 1440):
                    context = browser.new_context(service_workers='block', viewport={'width': width, 'height': 840})
                    context.route('**/*', lambda r: r.continue_() if r.request.url.startswith(url + '/') else r.abort())
                    assert context.request.post(url + '/api/login', data={'name': 'performance-qa', 'password': 'disposable-qa-password'}).ok
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    page.set_default_timeout(5500)
                    page.goto(url + ('/?q=Series' if width == 390 else ''))
                    exercise(page, jid)
                    assert source.is_file() and not any((root / 'Destination').iterdir())
                    assert not errors, errors
                    print('PASS file, trash, collection and playback return', width)
                    context.close()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

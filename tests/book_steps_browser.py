"""Book settings, interrupted saves and imports using an isolated library."""
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def check(browser, base, core, width):
    title = '书架测试' + str(width)
    core.q("INSERT INTO books(id,owner,title,author,fmt,view,status,created,updated) "
           "VALUES(?,'user:performance-qa',?,'原作者','txt','flow','ready',?,?)",
           (width, title, time.time(), time.time()))
    ctx = browser.new_context(service_workers='block', viewport={'width':width, 'height':844},
                              is_mobile=width < 700, has_touch=width < 700)
    assert ctx.request.post(base + '/api/login', data={'name':'performance-qa', 'password':'disposable-qa-password'}).ok
    page = ctx.new_page()
    page.set_default_timeout(5500)
    errors, held = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
    page.goto(base)
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    el = page.locator
    el('#workspaceNav').get_by_role('button', name='书架', exact=True).click()
    card = el('#bookGrid .book').filter(has_text=title)
    card.locator('.bmore').click()
    edit = base + '/api/books/' + str(width)
    page.route(edit, lambda route: route.fulfill(status=503, json={'error':'保存失败'}), times=1)
    el('#bkTitle').fill('新名字')
    el('#bkAuthor').fill('新作者')
    el('#bkSave').click()
    expect(el('#toast')).to_have_text('保存失败')
    expect(el('#bkTitle')).to_have_value('新名字')
    want = el('#bkReading').get_by_text('想读', exact=True)
    want.click()
    expect(want).to_have_class('on')
    expect(el('#bkTitle')).to_have_value('新名字')
    expect(el('#bkAuthor')).to_have_value('新作者')
    assert core.q('SELECT title FROM books WHERE id=?', (width,), one=True)[0] == title

    # Deliver an actual SQLite-backed save only after a second edit starts.
    page.route(edit, lambda route: held.append(route))
    with page.expect_request(edit):
        el('#bkSave').click()
    expect(el('#bkSave')).to_be_disabled()
    el('#bkTitle').fill('继续写')
    el('#bkAuthor').fill('另一位作者')
    route = held.pop()
    route.fulfill(response=route.fetch())
    expect(el('#bkSave')).to_be_enabled()
    expect(el('#bookSheet h2')).to_have_text('新名字')
    expect(el('#bkTitle')).to_have_value('继续写')
    expect(el('#bkAuthor')).to_have_value('另一位作者')
    with page.expect_request(edit):
        el('#bkReading').get_by_text('读完了', exact=True).click()
    if width == 390:
        page.go_back(wait_until='commit')
    else:
        el('#bookSheet').get_by_role('button', name='关闭', exact=True).click()
    expect(el('#bookSheet')).to_be_hidden()
    route = held.pop()
    route.fulfill(response=route.fetch())
    expect(el('#bookGrid .book').filter(has_text='新名字').locator('.badge.tr')).to_be_visible()
    expect(el('#bookSheet')).to_be_hidden()

    # Block all imports. A completion must not erase the next URL.
    page.route(base + '/api/books', lambda route: held.append(route) if route.request.method == 'POST' else route.continue_())
    link = el('#bookUrl')
    download = el('#books').get_by_role('button', name='下载', exact=True)
    link.fill('https://example.test/one.epub')
    with page.expect_request(lambda r: r.url == base + '/api/books' and r.method == 'POST'):
        download.click()
    expect(download).to_be_disabled()
    link.fill('https://example.test/two.epub')
    held.pop().fulfill(json={'ids':[1234]})
    expect(download).to_be_enabled()
    expect(link).to_have_value('https://example.test/two.epub')
    assert not errors, errors
    ctx.close()
    print('PASS', width, 'book save errors, drafts, late status update and next URL')


if __name__ == '__main__':
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix='book-steps-') as folder:
        core, _ = prepare(folder, 15, 30)
        with make_server('127.0.0.1', 0, core.app, threaded=True) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    chrome = os.environ.get('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
                    browser = (pw.webkit.launch(executable_path=os.environ['WEBKIT']) if os.environ.get('WEBKIT')
                               else pw.chromium.launch(executable_path=chrome))
                    for width in (390, 1440):
                        check(browser, f'http://127.0.0.1:{server.server_port}', core, width)
                    browser.close()
            finally:
                server.shutdown()
                core.DB.close()

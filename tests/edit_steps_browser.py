"""Delay note and follow responses while the user continues editing or navigates away."""
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from urllib.parse import unquote

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def check(browser, base, width):
    ctx = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block',
                              is_mobile=width < 700, has_touch=width < 700)
    assert ctx.request.post(base + '/api/login', data={'name':'performance-qa', 'password':'disposable-qa-password'}).ok
    ids = [ctx.request.post(base + '/api/notes', form={'text': text}).json()['note']['id']
           for text in ['第一条', '第二条']]
    first, second = ['#note' + str(i) for i in ids]
    page = ctx.new_page()
    page.set_default_timeout(6000)
    page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(base + '/') else r.abort())
    pending, errors = [], []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route('**/api/add', lambda route: pending.append(route))
    page.route(f'**/api/notes/{ids[0]}', lambda route: pending.append(route))
    page.goto(base)
    el = page.locator

    def button(selector, text):
        return el(selector).get_by_role('button', name=text, exact=True)

    def ready():
        page.wait_for_function('workspaceLoaded && !workspaceLoading && !undoingOverlay')

    def post(action, path='add', owner='performance-qa'):
        with page.expect_request('**/api/' + path) as sent:
            action.click()
        assert unquote(sent.value.headers.get('x-storage-owner', '')) == 'user:' + owner
        assert len(pending) == 1
        return pending.pop()

    def follow(route):
        with page.expect_response('**/api/add'):
            route.fulfill(json={'subs':[{'how':'new'}]})

    ready()
    button('#workspaceNav', '随记').click()
    button(first, '编辑').click()
    el(first + ' textarea').fill('第一条已保存')
    held = post(button(first, '保存'), f'notes/{ids[0]}')
    button(second, '编辑').click()
    draft = el(second + ' textarea')
    draft.fill('第二条还有内容没写完')
    with page.expect_response('**/api/notes'):
        held.fulfill(response=held.fetch())
    expect(draft).to_have_value('第二条还有内容没写完')
    button(second, '取消').click()
    expect(el(first + ' .ntext')).to_have_text('第一条已保存')

    # An edit on the original card can also have a newer unsaved version.
    button(first, '编辑').click()
    field = el(first + ' textarea')
    field.fill('已提交的修改')
    held = post(button(first, '保存'), f'notes/{ids[0]}')
    field.fill('保存后又补了一句')
    with page.expect_response('**/api/notes'):
        held.fulfill(response=held.fetch())
    expect(field).to_have_value('保存后又补了一句')
    button(first, '取消').click()
    button('#workspaceNav', '片库').click()
    el('#librarySubs').click()
    ready()
    add = button('#subs', '添加追更')
    channel = el('#subUrl')
    channel.fill('https://example.test/one')
    held = post(add)
    channel.fill('https://example.test/two')
    follow(held)
    expect(add).to_be_enabled()
    expect(channel).to_have_value('https://example.test/two')

    button('#subs', '设置下载条件').click()
    keyword = el('#fedTree input').first
    keyword.fill('摄影')
    held = post(add)
    keyword.fill('摄影和剪辑')
    follow(held)
    expect(add).to_be_enabled()
    expect(keyword).to_have_value('摄影和剪辑')
    held = post(add)
    button('#workspaceNav', '随记').click()
    ready()
    follow(held)
    expect(el('#subs .subadd button')).to_be_enabled()
    expect(el('#notes')).to_be_visible()
    assert 'tab=notes' in page.url

    # A normal submission from the shared sheet should navigate through history.
    el('header [aria-label="添加"]').click()
    el('#addText').fill('https://example.test/another')
    held = post(el('#addForm [type=submit]'))
    follow(held)
    expect(el('#addSheet')).to_be_hidden()
    expect(el('#subs')).to_be_visible()
    assert 'tab=subs' in page.url
    page.go_back(wait_until='commit')
    expect(el('#notes')).to_be_visible()
    assert 'tab=notes' in page.url and not errors, errors
    ready()

    # Another tab signs in under a different account while the POST is in flight.
    submit = el('#addForm [type=submit]')
    el('header [aria-label="添加"]').click()
    el('#addText').fill('https://example.test/old-user')
    old = post(submit)
    assert ctx.request.post(base + '/api/login', data={'name':'other', 'password':'disposable-qa-password'}).ok
    page.evaluate('refresh()')
    page.wait_for_function("state.user === 'other'")
    expect(el('#addSheet')).to_be_hidden()
    expect(el('#addText')).to_have_value('')
    el('header [aria-label="添加"]').click()
    el('#addText').fill('https://example.test/new-user')
    new = post(submit, owner='other')
    follow(old)
    expect(el('#addSheet')).to_be_visible()
    expect(el('#addText')).to_have_value('https://example.test/new-user')
    expect(submit).to_be_disabled()
    new.fulfill(status=503, json={'error':'测试失败'})
    expect(submit).to_be_enabled()
    expect(el('#addText')).to_have_value('https://example.test/new-user')
    assert not errors, errors
    ctx.close()
    print('PASS', width, 'note edits, follow drafts, filters and response-safe navigation')


if __name__ == '__main__':
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    with tempfile.TemporaryDirectory() as folder:
        core, _ = prepare(folder, 15, 30)
        with make_server('127.0.0.1', 0, core.app, threaded=True) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    chrome = os.environ.get('CHROMIUM') or shutil.which('chromium')
                    if os.environ.get('WEBKIT'):
                        browser = pw.webkit.launch(executable_path=os.environ['WEBKIT'])
                    else:
                        browser = pw.chromium.launch(**({'executable_path':chrome} if chrome else {'channel':'chrome'}))
                    for width in (390, 1440):
                        check(browser, f'http://127.0.0.1:{server.server_port}', width)
                    browser.close()
            finally:
                server.shutdown()
                core.DB.close()

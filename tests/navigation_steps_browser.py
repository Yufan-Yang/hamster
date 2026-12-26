"""Cross-page history, recovery and keyboard focus in a disposable library."""
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def check(browser, url, width):
    ctx = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block',
                              is_mobile=width < 700, has_touch=width < 700)
    assert ctx.request.post(url + '/api/login', data={'name': 'performance-qa', 'password': 'disposable-qa-password'}).ok
    page = ctx.new_page()
    page.set_default_timeout(6500)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    el = page.locator

    def manage(name):
        el('#libraryTools summary').click()
        el('#libraryTools').get_by_role('button', name=name, exact=True).click()

    def back(selector):
        page.go_back(wait_until='commit')
        expect(el(selector)).to_be_hidden()
        assert page.url.startswith(url)

    def nav(tab):
        el('#workspaceNav').get_by_role('button', name=tab, exact=True).click()

    # Use each section's search scope. Returning from a dialog should not fire
    # the page route, issue a new list request or reset a typed filter.
    el('#librarySubs').click()
    expect(el('.subrow')).to_have_count(2)
    search = el('#search')
    search.fill('教室')
    search.press('Enter')
    expect(el('.subrow:visible')).to_have_count(1)
    expect(el('.subrow:visible .name')).to_contain_text('摄影教室')
    el('#sourceInbox').click()
    el('#sourcesTabAll').click()
    expect(el('#sourcesOverview')).to_be_visible()
    back('#sourcesSheet')
    expect(search).to_have_value('教室')
    expect(el('.subrow:visible')).to_have_count(1)
    assert '教室' not in page.evaluate('JSON.stringify(history.state)+decodeURI(location.href)')
    search.fill('YouTube')
    expect(el('.subrow:visible')).to_have_count(2)
    search.fill('none')
    expect(el('#subMatches')).to_contain_text('没有匹配')
    if width>=1024:
        nav('片库')
    else:
        el('#libraryBrowse').click()
    expect(search).to_have_value('')
    el('[data-lq-entry]').click()
    expect(el('[data-lq-body]')).to_be_visible()
    back('[data-lq-body]')
    expect(el('#grid')).to_be_visible()
    nav('书架')
    expect(el('#books')).to_be_visible()
    page.go_back(wait_until='commit')
    expect(el('#grid')).to_be_visible()
    page.wait_for_function("chip==='all' && !workspaceLoading && !restoringNavigation")

    # Closing a sheet manually must not leave a dead step before the previous tab.
    nav('随记')
    el('header [aria-label="添加"]').click()
    el('#addSheet').get_by_role('button', name='关闭').click()
    page.wait_for_function("$('#addSheet').hidden && !history.state?.overlay")
    back('#notes')
    expect(el('#grid')).to_be_visible()
    if width < 700:
        manage('问拾光')
    else:
        el('#headerActions').get_by_role('button', name='问拾光', exact=True).click()
    el('#askText').fill('保留这个问题')
    el('#goalEntry').click()
    expect(el('#goalPanel')).to_be_visible()
    back('#goalPanel')
    expect(el('#askText')).to_have_value('保留这个问题')
    back('#askSheet')

    # Forward cannot replay a transient dialog or its contents. Its marker
    # must still work if the user explicitly opens a fresh dialog here.
    page.go_forward(wait_until='commit')
    page.wait_for_function('!restoringNavigation && !workspaceLoading')
    el('header [aria-label="添加"]').click()
    expect(el('#addSheet')).to_be_visible()
    back('#addSheet')

    # Verify a failed response can be retried inside the sheet. AI activity
    # precedes usage in the DOM but should receive the click and Escape first.
    for name, kind, endpoint in [('每周总结', 'weekly', '**/api/weekly'), ('资源使用', 'usage', '**/api/usage?*')]:
        panel = el('#' + kind + 'Body')
        page.route(endpoint, lambda route: route.fulfill(status=403, json={'error':'denied'}), times=1)
        manage(name)
        expect(panel.get_by_role('alert')).to_be_visible()
        panel.get_by_role('button', name='重试').click()
        expect(panel).not_to_have_attribute('aria-busy', 'true')
        expect(panel.get_by_role('alert')).to_have_count(0)
        if kind == 'usage':
            activity = panel.get_by_role('button', name='AI 运行明细')
            activity.click()
            el('#aiActivitySheet').get_by_role('button', name='关闭', exact=True).click()
            expect(activity).to_be_focused()
            activity.click()
            page.keyboard.press('Escape')
            expect(el('#aiActivitySheet')).to_be_hidden()
            expect(activity).to_be_focused()
        back('#' + kind + 'Sheet')
        expect(el('#libraryTools summary')).to_be_focused()

    # Commit on the test server, lose the reply, and retry the same note. The
    # second reply must not erase the next draft typed during that request.
    nav('随记')
    page.wait_for_function('state.features.note_idempotency && !workspaceLoading')
    submitted, delayed = [], []

    def receive(route):
        response = route.fetch()
        assert response.ok
        submitted.append(response.json()['note']['id'])
        if len(submitted) == 1:
            route.abort()
        else:
            delayed.append((route, response))
            page.evaluate("window.retryHeld = true")

    page.route('**/api/notes/submit', receive)
    draft = el('#noteText')
    draft.fill('网络重试 ' + str(width))
    with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/api/notes/submit')):
        el('#noteGo').click()
    expect(el('#noteGo')).to_be_enabled()
    expect(draft).to_have_value('网络重试 ' + str(width))
    el('#noteGo').click()
    draft.fill('下一条草稿')
    page.wait_for_function('window.retryHeld')
    assert len(submitted) == 2 and submitted[0] == submitted[1], submitted
    delayed[0][0].fulfill(response=delayed[0][1])
    expect(el('#noteGo')).to_be_enabled()
    expect(draft).to_have_value('下一条草稿')
    nav('片库')
    page.wait_for_function('!workspaceLoading')

    # The same record can occur in both lists. Editing must remain local to
    # the clicked card, even when the anniversary block offsets every index.
    def note(n, text):
        return {'id':n, 'created':time.time() - 31536000*n, 'text':text, 'media':[]}

    today, old = note(1, '普通随记'), note(2, '往年记录')
    page.route('**/api/notes', lambda route: route.fulfill(json={'notes':[today,old], 'onthisday':[old], 'more':False}))
    nav('随记')
    for card, value in [('#note1', '普通随记'), ('#anniversary2', '往年记录'), ('#note2', '往年记录')]:
        el(card).get_by_role('button', name='编辑').click()
        expect(el(card + ' textarea')).to_have_value(value)
        expect(el('#noteList textarea')).to_have_count(1)
        el(card).get_by_role('button', name='取消').click()
        expect(el('#noteList textarea')).to_have_count(0)
    delayed = []
    page.route('**/api/books/998', lambda route: delayed.append(route))
    with page.expect_request('**/api/books/998'):
        page.evaluate("window.pendingRead = openReader(998); void 0")
    nav('片库')
    assert delayed
    delayed[0].fulfill(json={'book':{'id':998, 'title':'迟到的书', 'version':1, 'status':'ready', 'view':'flow'}})
    page.evaluate('window.pendingRead')
    page.wait_for_function("!workspaceLoading && chip === 'all'")
    expect(el('#reader')).to_be_hidden()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    assert not errors, errors
    print('PASS', width, 'search, history, filter exit, report recovery, focus, note retry, draft and card identity')
    ctx.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        core, _ = prepare(folder, 80, 100)
        now = time.time()
        for i, name in enumerate(['摄影教室', '历史课堂']):
            core.q('INSERT INTO subs(owner,name,platform,key,url,checked,created,backfill,seen) VALUES(?,?,?,?,?,?,?,?,?)',
                   ('user:performance-qa', name, 'youtube', 'channel-'+str(i), 'https://example.test/'+str(i), now, now, 5, '[]'))
        logging.getLogger('werkzeug').setLevel(logging.ERROR)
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

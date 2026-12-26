"""Menu history, independent section searches, and account device scope in an isolated library."""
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


def check(browser, url, core, width):
    ctx = browser.new_context(viewport={'width':width, 'height':844}, is_mobile=width<700,
                              has_touch=width<700, service_workers='block')
    assert ctx.request.post(url+'/api/login', data={'name':'performance-qa','password':'disposable-qa-password'}).ok
    device = next(d for d in ctx.request.get(url+'/api/account').json()['devices'] if d['current'])
    alias = '测试手机'+str(width)
    core.q("INSERT INTO phones(name,device,created) VALUES(?,?,?)", (alias,device['id'],time.time()))
    ids = [r[0] for r in core.q("SELECT id FROM jobs WHERE owner='user:performance-qa' AND title LIKE 'Standalone%' ORDER BY id DESC LIMIT 3")]
    core.q('UPDATE jobs SET device=? WHERE id=?', (device['label'],ids[0]))
    core.q('UPDATE jobs SET device=? WHERE id=?', ('📱 '+alias,ids[1]))
    core.q("UPDATE jobs SET device=?,status='cancelled' WHERE id=?", (alias,ids[2]))
    core.q("UPDATE jobs SET device=? WHERE owner='user:other'", (alias,))
    errors = []
    page = ctx.new_page()
    page.set_default_timeout(4800)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*',lambda route: route.continue_() if route.request.url.startswith(url+'/') else route.abort())
    el = page.locator

    def nav(name):
        el('#workspaceNav').get_by_role('button', name=name, exact=True).click()
        ready()

    def ready():
        page.wait_for_function('workspaceLoaded && !workspaceLoading && !restoringNavigation && !undoingOverlay')

    def shot(name):
        if os.getenv('NAV_SHOTS'):
            page.wait_for_timeout(200)
            page.screenshot(path=os.path.join(os.environ['NAV_SHOTS'],f'{name}-{width}.png'))

    page.goto(url)
    ready()
    shot('start')
    nav('书架')
    for selector in ['#libraryTools', '#searchExtras']:
        if el(selector).is_hidden():
            continue
        el(selector+' summary').click()
        expect(el(selector+' .tool-menu')).to_be_visible()
        if selector=='#libraryTools':
            shot('tools')
        page.go_back(wait_until='commit')
        expect(el(selector+' .tool-menu')).to_be_hidden()
        expect(el('#books')).to_be_visible()
        expect(el(selector+' summary')).to_be_focused()
        assert 'tab=books' in page.url
    nav('片库')
    for selector in ['#organize','#searchExtras']:
        el(selector+' summary').click()
        if selector=='#organize':
            shot('sort')
        page.go_back(wait_until='commit')
        expect(el(selector+' .tool-menu')).to_be_hidden()
        expect(el('#grid')).to_be_visible()
        expect(el(selector+' summary')).to_be_focused()
    # Switching sections from beneath an open menu must not leave a dummy history step.
    el('#libraryTools summary').click()
    nav('随记')
    page.go_back(wait_until='commit')
    expect(el('#grid')).to_be_visible()
    expect(el('#libraryTools .tool-menu')).to_be_hidden()
    ready()
    el('#organize summary').click()
    el('#manageBtn').click()
    ready()
    el('#grid .cover-open').first.click()
    expect(el('#selRemove')).to_be_enabled()
    el('[data-lq-entry]').click()
    expect(el('[data-lq-body]')).to_be_visible()
    expect(el('#selbar')).to_be_hidden()
    expect(el('#selRemove')).to_be_disabled()
    assert page.evaluate('!selecting && !selected.size && !history.state?.overlay')
    page.go_back(wait_until='commit')
    expect(el('#grid')).to_be_visible()
    expect(el('#selbar')).to_be_hidden()
    ready()
    el('[data-lq-entry]').click()
    expect(el('[data-lq-body]')).to_be_visible()
    nav('片库')
    expect(el('[data-lq-body]')).to_be_hidden()
    assert 'browse=1' not in page.url
    nav('书架')
    nav('片库')
    expect(el('[data-lq-body]')).to_be_hidden()
    el('#search').fill('Standalone')
    el('#search').press('Enter')
    ready()
    nav('随记')
    expect(el('#search')).to_have_value('')
    assert 'Standalone' not in page.url
    el('#search').fill('随记里的搜索')
    el('#search').press('Enter')
    ready()
    nav('书架')
    expect(el('#search')).to_have_value('')
    page.go_back(wait_until='commit')
    expect(el('#search')).to_have_value('随记里的搜索')
    ready()

    el('#avatar').click()
    current = el('#accountBody .dev-main').filter(has_text='当前设备').first
    expect(current).to_contain_text('2 个内容')
    current.click()
    expect(el('#workspaceTitle')).to_have_text('设备内容')
    ready()
    assert 'tab=device' in page.url
    assert alias not in page.evaluate('JSON.stringify(history.state)+decodeURI(location.href)')
    assert set(page.evaluate('shown.map(j=>j.id)'))==set(ids[:2])
    el('#search').fill('Standalone')
    el('#search').press('Enter')
    ready()
    assert set(page.evaluate('shown.map(j=>j.id)'))==set(ids[:2])
    page.go_back(wait_until='commit')
    expect(el('#notes')).to_be_visible()
    expect(el('#search')).to_have_value('随记里的搜索')
    ready()
    page.go_forward(wait_until='commit')
    page.wait_for_function("chip==='device' && !workspaceLoading && shown.length===2")
    assert set(page.evaluate('shown.map(j=>j.id)'))==set(ids[:2])

    # A different device can have the same URL. An off-screen selection must
    # never survive that transition or become actionable after going Back.
    label = '第二台设备'+str(width)
    core.q("INSERT INTO devices(id,user,label,ip,seen) VALUES(?,'performance-qa',?,'127.0.0.1',?)",
           (f'{width:032x}',label,time.time()))
    core.q("UPDATE jobs SET device=? WHERE owner='user:performance-qa' AND coalesce(device,'') NOT IN (?, ?, ?)",
           (label,device['label'],'📱 '+alias,alias))
    el('#avatar').click()
    el('#accountBody .dev-main').filter(has_text=label).click()
    page.wait_for_function("!workspaceLoading && shown.length===30")
    el('#more').click()
    page.wait_for_function("!workspaceLoading && shown.length===60")
    el('#organize summary').click()
    el('#manageBtn').click()
    ready()
    el('#grid .cover-open').first.click()
    expect(el('#selRemove')).to_be_enabled()
    el('#avatar').click()
    current.click()
    page.wait_for_function("chip==='device' && !workspaceLoading && shown.length===2")
    expect(el('#selbar')).to_be_hidden()
    expect(el('#selRemove')).to_be_disabled()
    assert page.evaluate('selected.size===0')
    page.go_back(wait_until='commit')
    page.wait_for_function("!workspaceLoading && shown.length===60")
    expect(el('#selbar')).to_be_hidden()
    el('#organize summary').click()
    el('#manageBtn').click()
    expect(el('#selbar')).to_be_visible()
    page.go_back(wait_until='commit')
    expect(el('#selbar')).to_be_hidden()
    expect(el('#organize summary')).to_be_focused()
    assert page.evaluate("chip==='device' && selected.size===0")
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
    assert not errors,errors
    ctx.close()
    print('PASS',width,'menus, section search, filter exit, device group, Back and Forward',flush=True)


if __name__ == '__main__':
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory() as folder:
        os.environ['GRABBER_CONTENT_SEARCH']='1'
        core,_=prepare(folder,120,120)
        core.LIVE_ARCHIVE_ONLY=True
        with make_server('127.0.0.1',0,core.app,threaded=True) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                with sync_playwright() as pw:
                    chrome = os.environ.get('CHROMIUM') or shutil.which('chromium')
                    if os.environ.get('WEBKIT'):
                        browser = pw.webkit.launch(executable_path=os.environ['WEBKIT'])
                    else:
                        browser = pw.chromium.launch(**({'executable_path':chrome} if chrome else {}))
                    for width in (390,1440):
                        check(browser,f'http://127.0.0.1:{server.server_port}',core,width)
                    browser.close()
            finally:
                server.shutdown()

"""Check account navigation, slow responses and password handling in a disposable library."""
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def check(browser, base, width):
    ctx = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block',
                              is_mobile=width < 700, has_touch=width < 700)
    page = ctx.new_page()
    page.set_default_timeout(5500)
    page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(base + '/') else r.abort())
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto(base)
    page.wait_for_function('workspaceLoaded && !workspaceLoading')
    el = page.locator
    sheet = el('#accountSheet')
    name = 'account-qa-' + str(width)
    password = 'isolated-test-password'

    def back():
        page.go_back(wait_until='commit')
        assert page.url.startswith(base + '/')

    def fill_password():
        el('#pwOld').fill(password)
        el('#pwNew').fill(password + '-new')
        el('#pwNew2').fill(password + '-new')

    # The typed username can move between forms. A password must never travel with it.
    el('#avatar').click()
    el('#username').fill(name)
    el('#password').fill(password)
    sheet.get_by_text('注册一个').click()
    expect(el('#password')).to_have_value('')
    el('#password').fill(password)
    el('#password2').fill(password)
    sheet.get_by_role('button', name='显示密码').click()
    back()
    expect(el('#password2')).to_have_count(0)
    expect(el('#username')).to_have_value(name)
    expect(el('#password')).to_have_value('')
    expect(el('#password')).to_have_attribute('type', 'password')
    sheet.get_by_text('注册一个').click()
    el('#password').fill(password)
    el('#password2').fill(password)
    el('#authBtn').click()
    page.wait_for_function('n => state.user === n && !workspaceLoading', arg=name)
    expect(sheet).to_be_hidden()

    # Slow profile requests must be dismissible before the first byte arrives.
    pending = []
    page.route('**/api/account', lambda r: pending.append(r), times=1)
    with page.expect_request('**/api/account'):
        el('#avatar').click()
    expect(sheet.get_by_role('status')).to_be_visible()
    page.keyboard.press('Escape')
    expect(sheet).to_be_hidden()
    pending.pop().fulfill(status=200, json={'user': name, 'devices': [], 'counts': {}, 'shortcut_key': 'stale'})
    page.route('**/api/account', lambda r: r.fulfill(status=503, json={}), times=1)
    el('#avatar').click()
    sheet.get_by_role('button', name='重试').click()
    expect(el('#accountDevices button.dev-main').first).to_be_visible()
    expect(el('#shortcutKey')).to_be_hidden()
    assert not page.evaluate("document.querySelector('#shortcutKey').textContent === 'stale'")

    # Back cancels the password step only. No submitted value survives cancellation.
    el('#pwBtn').click()
    fill_password()
    back()
    expect(sheet).to_be_visible()
    expect(el('#pwBtn')).to_be_focused()
    assert el('#pwForm input').evaluate_all('a => a.every(x => !x.value)')
    el('#pwBtn').click()
    fill_password()
    submit = sheet.get_by_role('button', name='保存新密码')
    page.route('**/api/password', lambda r: r.abort(), times=1)
    submit.click()
    expect(el('#pwErr')).to_be_visible()
    expect(submit).to_be_enabled()
    submit.click()
    expect(el('#pwForm')).to_be_hidden()
    expect(el('#pwBtn')).to_be_focused()
    el('#pwBtn').click()
    fill_password()
    sheet.get_by_role('button', name='关闭').click()
    expect(sheet).to_be_hidden()
    assert el('#accountBody input').evaluate_all('a => a.every(x => !x.value)')
    expect(el('#shortcutKey')).to_be_empty()
    expect(el('#avatar')).to_be_focused()

    # Device selection replaces the account overlay. Back returns to the tab
    # where the account was opened; forward reuses the same private scope.
    el('#workspaceNav').get_by_role('button', name='随记', exact=True).click()
    expect(el('#notes')).to_be_visible()
    el('#avatar').click()
    device = sheet.locator('button.dev-main').first
    expect(device).to_be_visible()
    label = device.locator('b').inner_text()
    if width == 390:
        device.click()
    else:
        device.press('Enter')
    expect(sheet).to_be_hidden()
    page.wait_for_function("chip === 'device' && !workspaceLoading")
    expect(el('#workspaceDescription')).to_contain_text(label)
    assert 'tab=device' in page.url
    assert label not in page.evaluate('JSON.stringify(history.state) + decodeURI(location.href)')
    back()
    page.wait_for_function("chip === 'notes' && !restoringNavigation")
    expect(el('#notes')).to_be_visible()
    expect(sheet).to_be_hidden()
    page.go_forward(wait_until='commit')
    page.wait_for_function("chip === 'device' && !restoringNavigation && !workspaceLoading")
    expect(el('#workspaceDescription')).to_contain_text(label)
    expect(sheet).to_be_hidden()
    assert not errors, errors
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    ctx.close()
    print('PASS', width, 'account, register, back, delayed profile, retry, password, device back/forward')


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
                        browser = pw.chromium.launch(**({'executable_path': chrome} if chrome else {'channel': 'chrome'}))
                    for width in (390, 1440):
                        check(browser, f'http://127.0.0.1:{server.server_port}', width)
                    browser.close()
            finally:
                server.shutdown()
                core.DB.close()

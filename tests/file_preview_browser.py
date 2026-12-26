"""Verify the file preview and transient read failures in an isolated local library."""
import os
from pathlib import Path
import sys
import tempfile
import threading

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def check_preview(page, dialog, grid):
    if grid:
        dialog.locator('[data-layout]').click()
    name = '资料-076.txt'
    trigger = dialog.get_by_role('button', name=name, exact=True)
    assert trigger.locator('.file-icon span').evaluate("n => n.offsetHeight < 20 && n.scrollWidth <= n.clientWidth + 1")
    trigger.evaluate("el => el.scrollIntoView({block:'center'})")
    before = trigger.bounding_box()['y']
    assert dialog.evaluate('d => d.scrollTop > 0')
    trigger.click()
    dialog.frame_locator('iframe').get_by_text('仅用于预览', exact=True).wait_for()
    dialog.evaluate('d => Promise.all(d.getAnimations({subtree:true}).map(a=>a.finished.catch(()=>{})))')
    close = dialog.locator('[data-close]')
    collapse = dialog.get_by_role('button', name='收起详情')
    # Do not let a Playwright click scroll a hidden control into view for this check.
    for control in (close, collapse):
        assert control.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
        }"""), (page.viewport_size, control.bounding_box())
    menu = dialog.locator('aside .file-tools')
    toggle = menu.locator('summary')
    original = toggle.bounding_box()
    toggle.click()
    menu.get_by_role('button', name='重命名').wait_for()
    assert all(abs(toggle.bounding_box()[axis] - original[axis]) < 2 for axis in ('x','y'))
    page.keyboard.press('Escape')
    menu.get_by_role('button', name='重命名').wait_for(state='hidden')
    collapse.click()
    assert trigger.evaluate('el => el === document.activeElement')
    assert abs(trigger.bounding_box()['y'] - before) < 2, (page.viewport_size, grid, before, trigger.bounding_box())
    assert dialog.evaluate('d => d.scrollWidth <= d.clientWidth + 1')


def run():
    with tempfile.TemporaryDirectory() as folder:
        os.environ['GRABBER_FILE_ROOTS'] = '{"个人资料":"performance-qa"}'
        os.environ['GRABBER_FILE_OPERATIONS'] = 'mkdir,rename,move,copy,upload,trash,restore'
        core, _ = prepare(folder, 12, 24)
        from shiguang import file_browser, file_index
        personal = core.MEDIA / 'Files' / '个人资料'
        personal.mkdir(parents=True)
        for i in range(90):
            (personal / f'资料-{i:03}.txt').write_text('仅用于预览', encoding='utf-8')
        rid, = file_browser.sync_roots(core.DB)
        while file_index.scan_batch(core.DB, rid) == 'scanning':
            pass
        server = make_server('127.0.0.1', 0, core.app, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=core.CHROMIUM)
                for width, height in [(320,568), (390,844), (768,1024), (1440,900)]:
                    context = browser.new_context(service_workers='block', viewport=dict(width=width,height=height),
                                                  is_mobile=width < 700, has_touch=width < 700)
                    assert context.request.post(base+'/api/login', data={
                        'name':'performance-qa', 'password':'disposable-qa-password'}).ok
                    page = context.new_page()
                    page.set_default_timeout(6000)
                    errors, methods = [], []
                    page.on('pageerror', lambda exc: errors.append(str(exc)))
                    page.on('request', lambda req: methods.append(req.method) if req.url.startswith(base+'/api/files') else None)
                    page.route('**/*', lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
                    page.goto(base)
                    page.wait_for_function('workspaceLoaded && !workspaceLoading')
                    page.route(base+'/api/files', lambda r:r.fulfill(status=503, json={}), times=1)
                    page.click('#libraryTools > summary')
                    page.click('#browseFiles')
                    dialog = page.locator('dialog.file-browser')
                    dialog.get_by_role('alert').wait_for()
                    assert not dialog.locator('[data-layout]').is_visible()
                    assert not dialog.locator('.file-tree').is_visible()
                    dialog.get_by_role('button', name='重新读取').click()
                    dialog.locator('.file-items button').first.wait_for()
                    dialog.evaluate('d => Promise.all(d.getAnimations().map(a=>a.finished))')
                    for grid in (False, True):
                        check_preview(page, dialog, grid)
                    dialog.locator('[data-close]').click()
                    dialog.wait_for(state='detached')
                    assert not errors, errors
                    assert set(methods) == {'GET'}, methods
                    context.close()
                    print(width, 'preview, return and recovery OK')
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

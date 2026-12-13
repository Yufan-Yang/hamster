"""Verify staged home access and rollback with a real disposable login."""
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


def run():
    with tempfile.TemporaryDirectory() as folder:
        core, _ = prepare(folder, 300, 1000)
        server = make_server('127.0.0.1', 0, core.app, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        errors = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ['CHROMIUM'])
                context = browser.new_context(service_workers='block')
                assert context.request.post(base+'/api/login', data={
                    'name':'performance-qa', 'password':'disposable-qa-password'}).ok
                page = context.new_page()
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(base+'/') else r.abort())
                def timing(request):
                    return request.url==base+'/api/performance/client'
                with page.expect_request(timing) as first:
                    page.goto(base+'/?ui=classic',wait_until='domcontentloaded')
                initial=first.value.post_data_json
                assert initial['initial']==1 and initial['outcome']=='ready'
                with page.expect_request(timing) as later:
                    page.evaluate('refresh()')
                interaction=later.value.post_data_json
                assert interaction['initial']==0 and interaction['outcome']=='ready'
                assert initial['id']!=interaction['id']
                print('PASS navigation marked once, foreground refresh excluded')
                for users, query, expected in [
                    ('["other"]', '?ui=next', False),
                    ('["performance-qa"]', '?ui=next', True),
                    ('[]', '', False),
                    ('invalid', '?ui=next', False),
                    ('["performance-qa"]', '', True),
                    ('["performance-qa"]', '?ui=classic', False)]:
                    os.environ['GRABBER_WORKSPACE_USERS'] = users
                    page.goto(base+'/'+query, wait_until='domcontentloaded')
                    page.wait_for_function('workspaceLoaded && !workspaceLoading')
                    assert page.evaluate('document.body.classList.contains("workspace-next")') == expected
                    if query != '?ui=classic':
                        assert page.locator('#shellSwitch').is_hidden()
                        page.evaluate('enableWorkspaceShell(true)')
                        assert page.evaluate('workspaceShell.enabled') == expected
                    else:
                        assert page.locator('#shellSwitch').is_visible()
                    if expected and query == '?ui=next':
                        os.environ['GRABBER_WORKSPACE_USERS'] = '[]'
                        page.evaluate('refresh()')
                        page.wait_for_function('state.features.workspace_shell===false')
                        assert not page.evaluate('document.body.classList.contains("workspace-next")')
                        assert page.locator('#shellHome').is_hidden()
                        assert page.locator('#shellSwitch').is_hidden()
                        print('PASS live withdrawal on refresh')
                    print('PASS', users, query or 'saved preference', expected)
                browser.close()
                assert not errors, errors
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

"""Measure cold shell response bodies, including service-worker installation, on a disposable server."""
from collections import Counter
import json
import os
from pathlib import Path
import shutil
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
    with tempfile.TemporaryDirectory(prefix='shell-loading-') as folder:
        core, _ = prepare(folder, 30, 60)
        responses, errors = [], []

        def measure(environ, respond):
            path = environ['PATH_INFO']

            def record(status, headers, exc_info=None):
                if path in ('/', '/sw.js', '/favicon.ico') or path.startswith('/static/'):
                    responses.append((path, int(dict(headers).get('Content-Length', 0)) if status.startswith('200') else 0))
                return respond(status, headers, exc_info)
            return core.app(environ, record)

        server = make_server('127.0.0.1', 0, measure, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium')
                                             or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
                ctx = browser.new_context()
                assert ctx.request.post(origin+'/api/login', data={
                    'name': 'performance-qa', 'password': 'disposable-qa-password'}).ok
                page = ctx.new_page()
                page.on('pageerror', lambda err: errors.append(str(err)))
                page.goto(origin)
                page.wait_for_function('workspaceLoaded && !workspaceLoading')
                page.wait_for_function('!!navigator.serviceWorker.controller')
                client = page.evaluate("""() => {
                    const resources = performance.getEntriesByType('resource').filter(
                        e => ['script','link','css'].includes(e.initiatorType) && new URL(e.name).pathname.startsWith('/static/'));
                    return {requests: resources.length, bytes: resources.reduce((n, e) => n+e.encodedBodySize, 0),
                            html_bytes: performance.getEntriesByType('navigation')[0].encodedBodySize};
                }""")
                duplicates = {k:n for k,n in Counter(path for path,size in responses if size).items() if n > 1}
                print(json.dumps(dict(page=client, shell_requests=len(responses),
                                      shell_bytes=sum(size for _,size in responses),
                                      duplicate_paths=len(duplicates))))
                assert not any(path.startswith('/static/') for path in duplicates), duplicates
                # Save a real local reading entry, then open it without any network access.
                await_cache = """async () => {
                    const store = idb.forOwner(storageOwner);
                    const book = {id:9001, version:1, title:'离线阅读样例', status:'ready', format:'txt'};
                    await store.put('data',book.id,{pack:{v:1,view:'flow',chapters:[{t:'第一章',h:'<p>本地阅读内容</p>',n:6}]}});
                    await store.put('meta',book.id,{book,id:book.id,v:1,complete:true,pinned:true,size:100,used:Date.now()});
                }"""
                page.evaluate(await_cache)
                ctx.set_offline(True)
                page.reload(wait_until='load')
                page.get_by_text('离线阅读样例', exact=True).first.click(timeout=12000)
                page.locator('#rdFlow').get_by_text('本地阅读内容').wait_for(timeout=5000)
                page.evaluate("""async () => {
                    const paths = (await Promise.all((await caches.keys()).map(async name =>
                        (await (await caches.open(name)).keys()).map(r=>r.url)))).flat();
                    const pdf = await import(paths.find(p=>p.includes('/pdfjs/pdf.min.mjs')));
                    pdf.GlobalWorkerOptions.workerSrc = paths.find(p=>p.includes('/pdfjs/pdf.worker.min.mjs'));
                    const worker = new pdf.PDFWorker({name:'offline-qa'});
                    try { await worker.promise; } finally { worker.destroy(); }
                }""")
                assert not errors, errors
                print('PASS offline reload, cached reading and PDF worker startup')
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

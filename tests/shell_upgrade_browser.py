"""Exercise an interrupted shell upgrade without relying on a prior checkout or a live host."""
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
from werkzeug.wrappers import Response

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


# Model the previous worker's path-only cache and eager navigation write. In particular
# a new index can be saved before the browser has installed its stylesheet bundle.
LEGACY = 'shiguang-shell-legacy'
WORKER = """
const files = %s, cacheName = %s;
self.addEventListener('install', event => {
  event.waitUntil(caches.open(cacheName).then(c=>c.addAll(files)).then(()=>self.skipWaiting()));
});
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
  const key = new URL(event.request.url).pathname;
  if (event.request.method !== 'GET' || !files.includes(key)) return;
  const network = fetch(event.request).catch(()=>null);
  if (key === '/') event.waitUntil(network.then(r => {
    if (!r?.ok) return;
    const copy = r.clone();
    return caches.open(cacheName).then(c=>c.put(key,copy));
  }));
  event.respondWith(network.then(r=>r && r.status < 500 ? r : caches.match(key,{cacheName})));
});
"""


def check_styles(page, sheets, *, fallback=False):
    # Check application, not just entries in CacheStorage.
    page.wait_for_function("""count => {
        const style = getComputedStyle(document.documentElement);
        return Array.from({length:count}, (_,i)=>style.getPropertyValue('--sheet-'+i).trim()==='ok').every(Boolean)
            && style.getPropertyValue('--sheet-order').trim()===String(count-1);
    }""", arg=len(sheets))
    if fallback:
        order = page.evaluate("""paths => Array.from(document.styleSheets)
            .filter(s=>s.href).map(s=>new URL(s.href).pathname).filter(p=>paths.includes(p))""", sheets)
        assert order == sheets, order


def update_worker(page):
    page.evaluate("""async () => {
        const reg = await navigator.serviceWorker.ready;
        await reg.update();
        const next = reg.installing || reg.waiting || reg.active;
        if (['activated','redundant'].includes(next.state)) return;
        await new Promise((resolve, reject) => {
            const timer = setTimeout(()=>reject(Error('worker did not settle')), 8000);
            next.addEventListener('statechange', () => {
                if (!['activated','redundant'].includes(next.state)) return;
                clearTimeout(timer);
                resolve();
            });
        });
    }""")


def run():
    with tempfile.TemporaryDirectory(prefix='shell-upgrade-') as folder:
        core, _ = prepare(folder, 12, 24)
        from shiguang import web
        site = Path(folder) / 'site'
        shutil.copytree(ROOT / 'static', site / 'static')
        shutil.copyfile(ROOT / 'index.html', site / 'index.html')
        worker = (site / 'static/sw.js').read_text()
        cache = json.loads(re.search(r'const CACHE = (".*?");', worker)[1])
        shell = json.loads(re.search(r'const SHELL = (\[.*?\]);', worker, re.S)[1])
        bundle = next(p for p in shell if p.startswith('/static/sections.css?'))
        manifest = (site / 'static/sections.css').read_text()
        sheets = re.findall(r'@import "(/static/[\w-]+\.css)\?', manifest)
        assert sheets
        for i, path in enumerate(sheets):
            with (site / path.lstrip('/')).open('a') as f:
                f.write(f'\n:root{{--sheet-{i}:ok;--sheet-order:{i}}}\n')
        legacy_paths = sorted({p.split('?')[0] for p in shell if p != bundle} | set(sheets))
        legacy_worker = WORKER % (json.dumps(legacy_paths), json.dumps(LEGACY))
        missing = site / sheets[-1].lstrip('/')
        original = missing.read_bytes()
        phase = 'legacy'

        def serve(env, start):
            path = env['PATH_INFO']
            if phase == 'legacy' and path in ('/', '/sw.js'):
                body = legacy_worker if path == '/sw.js' else "<script>navigator.serviceWorker.register('/sw.js')</script>"
                mime = 'text/javascript' if path == '/sw.js' else 'text/html'
                return Response(body, mimetype=mime, headers={'Cache-Control':'no-store'})(env, start)
            if phase == 'interrupted' and path == '/static/sections.css':
                return Response(status=503, headers={'Cache-Control':'no-store'})(env, start)
            if phase == 'future' and path == '/':
                return Response('<title>future</title>', mimetype='text/html', headers={'Cache-Control':'no-store'})(env, start)
            return core.app(env, start)

        server = make_server('127.0.0.1', 0, serve, threaded=True, request_handler=Quiet)
        base = f'http://127.0.0.1:{server.server_port}'
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(web, 'HERE', site), sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=core.CHROMIUM)
                for failure in ('interrupted', 'partial'):
                    phase = 'legacy'
                    ctx = browser.new_context()
                    page = ctx.new_page()
                    page.set_default_timeout(8000)
                    errors = []
                    page.on('pageerror', lambda err: errors.append(str(err)))
                    devtools = ctx.new_cdp_session(page)
                    page.goto(base)
                    page.wait_for_function('!!navigator.serviceWorker.controller')
                    phase = failure
                    if failure == 'partial':
                        missing.unlink()
                    assert ctx.request.get(base + bundle).status == 503, failure
                    page.reload()
                    update_worker(page)
                    assert page.evaluate("""async legacy => {
                        const response = await caches.match('/', {cacheName:legacy});
                        return response && (await response.text()).includes('/static/sections.css');
                    }""", LEGACY)
                    assert not page.evaluate("async name=>!!(await caches.match('/',{cacheName:name}))", cache)
                    # Keep only CacheStorage. Fresh HTTP entries would mask a missing fallback.
                    devtools.send('Network.clearBrowserCache')
                    ctx.set_offline(True)
                    page.reload()
                    check_styles(page, sheets, fallback=True)
                    print('PASS legacy offline fallback after', failure, 'upgrade')

                    if failure == 'partial':
                        missing.write_bytes(original)
                    phase = 'healthy'
                    ctx.set_offline(False)
                    page.reload()
                    update_worker(page)
                    assert not page.evaluate('name=>caches.has(name)', LEGACY)
                    saved = page.evaluate("""async name => (await (await caches.open(name)).keys())
                        .map(r=>new URL(r.url)).map(u=>u.pathname+u.search)""", cache)
                    assert set(saved) == set(shell), set(saved) ^ set(shell)
                    # A later online navigation must not replace an installed offline snapshot.
                    phase = 'future'
                    page.reload()
                    assert page.title() == 'future'
                    devtools.send('Network.clearBrowserCache')
                    ctx.set_offline(True)
                    page.reload()
                    check_styles(page, sheets)
                    assert page.title() != 'future'
                    assert not errors, errors
                    print('PASS complete upgrade and offline snapshot after subsequent navigation')
                    ctx.close()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

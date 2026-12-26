"""Exercise transitions, interruptions and keyboard focus against a disposable library."""
from pathlib import Path
import os
import shutil
import sys
import tempfile
import threading
import unittest

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args):
        pass


class Motion(unittest.TestCase):
    def test_motion(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        core, _ = prepare(tmp.name, 72, 120)
        self.addCleanup(core.DB.close)
        server = make_server("127.0.0.1", 0, core.app, threaded=True, request_handler=Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as pw:
            chrome = os.environ.get('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
            browsers = [pw.chromium.launch(executable_path=chrome)]
            if os.environ.get('TEST_WEBKIT'):
                browsers.append(pw.webkit.launch(executable_path=os.getenv('WEBKIT')))
            for browser in browsers:
                for width in (1440, 390):
                    with self.subTest(engine=browser.browser_type.name, width=width):
                        ctx = browser.new_context(service_workers='block', viewport=dict(width=width, height=844),
                                                  reduced_motion='no-preference', has_touch=width < 500)
                        self.assertTrue(ctx.request.post(base+'/api/login', data=dict(name='performance-qa',
                            password='disposable-qa-password')).ok)
                        page = ctx.new_page()
                        page.set_default_timeout(6000)
                        errors = []
                        page.on('pageerror', lambda e: errors.append(str(e)))
                        page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
                        page.goto(base)
                        page.wait_for_function('workspaceLoaded && !workspaceLoading')
                        self.check_surface(page, width)
                        self.assertFalse(errors)
                        ctx.close()
                browser.close()

    def check_surface(self, page, width):
        # Force a fresh grid in this frame, then reorder and append as in background refreshes.
        count, last = page.evaluate("""() => {
          const grid = $('#grid');
          grid.dataset.ids = '';
          render();
          const cards = [...grid.querySelectorAll(':scope > .enter')];
          const ends = cards.map(el=>el.getAnimations()[0]?.effect.getComputedTiming().endTime || 0);
          return [cards.length, Math.max(...ends)];
        }""")
        self.assertGreater(count, 0)
        self.assertLessEqual(count, 8)
        self.assertGreater(last, 0)
        self.assertLessEqual(last, 241)
        self.assertTrue(page.evaluate("""() => {
          const grid=$('#grid'), before=grid.dataset.ids;
          grid.dataset.ids=JSON.stringify(JSON.parse(before).reverse());
          render();
          return grid.dataset.ids===before && !grid.querySelector('.enter');
        }"""))
        notes = page.locator('#workspaceNav button').filter(has_text='随记')
        notes.focus()
        notes.press('Enter')
        page.wait_for_selector('#notes:visible')
        self.assertTrue(notes.evaluate("b => b === document.activeElement && b.matches('.on')"))
        if width == 390:
            page.wait_for_function("""() => {
              const n = $('#workspaceNav'), marker = getComputedStyle(n,'::before');
              return Math.abs(new DOMMatrix(marker.transform).m41 - n.querySelector('.on').offsetLeft)<1;
            }""")
        page.locator('#workspaceNav button').first.click()
        page.wait_for_selector('#grid .card')
        # The horizontal centering transform must survive both entry and dismissal.
        self.assertLess(page.evaluate("""async () => {
          toast('已加入稍后看');
          const el=$('#toast');
          const offset=()=>{const b=el.getBoundingClientRect();return Math.abs((b.left+b.right-innerWidth)/2)};
          const poses=[offset()];
          for(const a of el.getAnimations()) {a.pause();a.currentTime=80;}
          poses.push(offset());
          for(const a of el.getAnimations()) a.finish();
          hide(el);
          if(!el.hidden) poses.push(offset());
          return Math.max(...poses);
        }"""), 1)
        page.wait_for_selector('#toast', state='hidden')
        add = page.locator('header [aria-label="添加"]')
        add.focus()
        add.press('Enter')
        page.wait_for_selector('#addSheet:not([hidden])')
        page.evaluate("Promise.all($('#addSheet').getAnimations().map(a=>a.finished))")
        self.assertTrue(page.evaluate("""() => {
          const el=$('#addSheet');
          hide(el);
          const animated = !!el.getAnimations().find(a=>a.transitionProperty==='opacity');
          openAdd();
          return animated && !el.hidden && !el.classList.contains('closing');
        }"""))
        page.wait_for_timeout(245)
        self.assertTrue(page.locator('#addSheet').is_visible())
        page.keyboard.press('Escape')
        page.wait_for_function("$('#addSheet').hidden && document.activeElement.matches('header [aria-label=添加]')")
        page.emulate_media(reduced_motion='reduce')
        self.assertTrue(page.evaluate("""() => {
          openAdd();
          const el=$('#addSheet'), active=el.getAnimations({subtree:true}).length;
          hide(el);
          return !active && el.hidden && !el.classList.contains('closing');
        }"""))
        self.assertTrue(page.evaluate("""() => {
          for (const id of ['controw','controwRead','watchBody']) {
            const el=document.getElementById(id);
            el.textContent='previous owner'; el.dataset.html='previous owner';
          }
          toast('previous owner'); document.body.style.overflow='hidden';
          setStorageOwner('signed-out-motion');
          return !$('#toast').textContent && !document.body.style.overflow &&
            ['controw','controwRead','watchBody'].every(id=>!document.getElementById(id).textContent)
            && !$('#controw').dataset.html && !$('#controwRead').dataset.html;
        }"""))


if __name__ == "__main__":
    unittest.main()

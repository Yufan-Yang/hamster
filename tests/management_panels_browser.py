"""Browser checks for device privacy and refresh races. Every request stays in local fixtures."""
from pathlib import Path
import os
import shutil
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / 'static'


class ManagementPanels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = sync_playwright().start()
        exe = os.environ.get('CHROMIUM') or shutil.which('chromium')
        cls.browser = cls.driver.chromium.launch(**({'executable_path': exe} if exe else {'channel': 'chrome'}))

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.driver.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={'width': 360, 'height': 720}, service_workers='block')
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(2500)
        self.page.route('**/*', lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        self.page.goto('http://fixture.test/')
        self.page.evaluate("""() => {
          window.$ = s => document.querySelector(s);
          window.storageOwner = 'fixture'; window.state = {}; window.privateViewEpoch=0;
          window.privacyToken = ''; window.STAGES = {}; window.waitingDownloadRetry = () => false;
          window.toast = () => {}; window.esc = String; window.calls = [];
          window.fetch = (url, opts={}) => new Promise(resolve => {
            calls.push({url, opts, finish: (data,status=200) => resolve(new Response(JSON.stringify(data), {status}))});
          });
        }""")

    def test_transfer_navigation_supersedes_poll(self):
        p = self.page
        p.add_script_tag(path=str(STATIC / 'transfers.js'))
        p.evaluate("() => { openTransfers(); }")
        p.click('[data-transfer-tab=failed]')
        p.evaluate("""() => calls[0].finish({storage_owner:'fixture',counts:{all:1},items:[
                     {id:1,title:'Old page',status:'done'}]})""")
        self.assertEqual(p.evaluate("calls.length"), 2)
        self.assertTrue(p.evaluate("calls[1].url.includes('state=failed')"))
        self.assertFalse(p.locator('[data-transfer="1"]').count())
        p.evaluate("""() => calls[1].finish({storage_owner:'fixture',counts:{all:1},items:[
                     {id:2,title:'Current page',status:'failed'}]})""")
        p.locator('[data-transfer="2"]').wait_for()

    def test_transfer_rejection_survives_list_refresh(self):
        p = self.page
        p.add_script_tag(path=str(STATIC / 'transfers.js'))
        p.evaluate("""() => {
            window.feed={storage_owner:'fixture',counts:{all:1},items:[
              {id:1,title:'Retry',status:'failed',can_retry:true,updated:10}]};
            openTransfers(); calls[0].finish(feed);
        }""")
        p.click('[data-transfer-action=retry]')
        p.evaluate("calls[1].finish({storage_owner:'fixture',error:'任务已过期'},409)")
        p.wait_for_function('calls.length === 3')
        p.evaluate('calls[2].finish(feed)')
        p.wait_for_function('!transferView.flight')
        self.assertEqual(p.locator('[data-transfer-error]').inner_text(), '任务已过期')

    def test_sources_keep_focus_during_unchanged_poll(self):
        p = self.page
        html = (ROOT / 'index.html').read_text()
        start = html.index('<div class="sheet-bg" id="sourcesSheet"')
        p.evaluate('(html) => document.body.innerHTML=html', html[start:html.index('\n</div>', start)+7])
        p.add_script_tag(path=str(STATIC / 'sources.js'))
        p.evaluate("""() => {
            window.feed={items:[{id:2,title:'Test',sources:[]}],total:1,storage_owner:'fixture'};
            window.finish = i => { calls[i].finish({items:[],storage_owner:'fixture'});calls[i+1].finish(feed); };
            window.start=openSources(); finish(0);
        }""")
        p.evaluate('window.start')
        p.locator('[data-inbox-pick]').focus()
        p.evaluate('() => { window.check=document.activeElement;window.poll=refreshSources(true);finish(2); }')
        p.evaluate('window.poll')
        self.assertTrue(p.evaluate('check.isConnected && document.activeElement===check'))
        self.assertTrue(p.locator('.inbox-actions').is_hidden())
        p.locator('[data-inbox-pick]').check()
        self.assertTrue(p.locator('.inbox-actions').is_visible())
        p.evaluate("""() => {
            window.nextPoll = refreshSources();
            calls[4].finish({items:[],storage_owner:'other'});
            calls[5].finish(feed);
        }""")
        p.evaluate('window.nextPoll')
        self.assertTrue(p.locator('#sourcesSheet').is_hidden())
        self.assertEqual(p.locator('[data-inbox-pick]').count(), 0)

    def start_capture(self):
        p = self.page
        html = (STATIC / 'devices.html').read_text()
        p.evaluate('(html) => document.body.innerHTML=html', html.split('<body>')[1].split('</body>')[0])
        p.add_script_tag(path=str(STATIC / 'devices.js'))
        p.evaluate("""() => {
            window.tv = {admin:true,name:'Test TV',adb:true,packages:{},checked_at:1};
            calls[0].finish(tv);
        }""")
        p.click('#screenshot')

    def test_late_capture_cannot_return_after_pagehide(self):
        self.start_capture()
        p = self.page
        p.evaluate("() => { dispatchEvent(new Event('pagehide')); calls[1].finish({}); }")
        p.wait_for_function('!tvAction')
        self.assertTrue(p.locator('#screenPanel').is_hidden())
        self.assertFalse(p.locator('#screen').get_attribute('src'))

    def test_device_revoked_permissions_clear_capture(self):
        self.start_capture()
        p = self.page
        p.evaluate("calls[1].finish({})")
        p.locator('#screenPanel').wait_for()
        p.click('#refresh')
        p.evaluate("calls[2].finish({...tv,admin:false})")
        p.wait_for_function('document.querySelector("#screenshot").hidden')
        self.assertTrue(p.locator('#screenPanel').is_hidden())
        self.assertFalse(p.locator('#screen').get_attribute('src'))


if __name__ == '__main__':
    unittest.main()

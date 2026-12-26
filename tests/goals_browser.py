"""Chrome flows against an isolated Flask library. No network services or actual model."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler


class Quiet(WSGIRequestHandler):
    def log_request(self, *args):
        pass


class GoalUI(unittest.TestCase):
    def open_goals(self, page, width):
        if width == 390:
            page.click('#libraryTools > summary')
        page.locator('#headerActions').get_by_role('button', name='问拾光', exact=True).click()
        page.click('#goalEntry')

    def run_goal(self, page, board):
        page.click('#goalForm [type=submit]')
        page.wait_for_selector('#goalPanel article, #goalError:not(:empty)')
        self.assertFalse(page.inner_text('#goalError'))
        task = board.claim_task('test-ui',['goal_check'])
        self.assertIsNotNone(task)
        board.run_claimed(task,'test-ui')
        page.wait_for_selector('#goalPanel [data-action=play]')

    def check_access_changes(self, page, width, url, owner):
        endpoint = url + '/api/goals'
        # Privacy and ordinary edit conflicts leave the user in control of this sheet.
        page.route(endpoint, lambda r:r.fulfill(status=403,json={'error':'请回到普通片库'}),times=1)
        self.open_goals(page, width)
        retry = page.locator('#goalList [data-action=retry]')
        retry.wait_for()
        self.assertNotIn('正在读取',page.inner_text('#goalList'))
        self.assertIn('普通片库',page.inner_text('#goalError'))
        page.route(endpoint, lambda r:r.fulfill(status=409,json={'error':'任务已更新'}),times=1)
        retry.click()
        page.get_by_text('任务已更新',exact=True).wait_for()
        with page.expect_request(endpoint) as overview:
            with page.expect_request(endpoint+'/media?q=') as media:
                retry.click()
        for req in [overview.value,media.value]:
            self.assertEqual(req.headers.get('x-storage-owner'),owner)
        page.wait_for_selector('#goalMatches input')
        # A stale tab must never display results from a different account, even on HTTP 200.
        for status, body in [(200,{'storage_owner':'other','items':[]}),
                             (409,{'owner_changed':True}), (401,{'login_required':True})]:
            page.route(endpoint+'/media?*', lambda r:r.fulfill(status=status,json=body),times=1)
            page.fill('#goalSearch','测试')
            page.locator('#askSheet').wait_for(state='hidden')
            self.assertEqual(page.locator('#goalPanel').inner_html(),'')
            self.assertIn('刷新',page.inner_text('#toast'))
            self.open_goals(page, width)
            page.wait_for_selector('#goalMatches input')

    def test_delegate_and_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(DB_PATH=tmp+'/qa.db',STATE_DIR=tmp+'/state',MEDIA_ROOT=tmp+'/media',
                              GRABBER_PASSWORD='', LLM_API_KEY='', TELEGRAM_BOT_TOKEN='')
            from shiguang import board, core, web
            self.assertEqual(Path(core.DB_PATH), Path(tmp)/'qa.db')
            core.STATE.mkdir(parents=True,exist_ok=True)
            core.MEDIA.mkdir(parents=True,exist_ok=True)
            for name, color in [('第一讲','navy'),('第二讲','green')]:
                subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'color=c={color}:s=160x90:r=8',
                                '-f','lavfi','-i','anullsrc=r=16000:cl=mono','-t','120','-c:v','libx264',
                                '-g','8','-threads','1','-c:a','aac',str(core.MEDIA / (name+'.mp4'))],
                               check=True,timeout=30)
            core.init_db()
            self.addCleanup(core.DB.close)
            web.setup_app()
            server = make_server('127.0.0.1', 0, core.app, threaded=False, request_handler=Quiet)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            url = 'http://127.0.0.1:'+str(server.server_port)
            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=os.environ.get('CHROMIUM',core.CHROMIUM))
                for width in [1440,390]:
                    page = browser.new_page(viewport=dict(width=width,height=840), reduced_motion='reduce',service_workers='block')
                    errors = []
                    page.on('pageerror',lambda e: errors.append(str(e)))
                    page.route('**/*',lambda route:route.continue_() if urlsplit(route.request.url).hostname=='127.0.0.1' else route.abort())
                    page.set_default_timeout(6000)
                    page.goto(url,wait_until='domcontentloaded')
                    page.wait_for_function("storageOwner !== 'unidentified'")
                    owner = page.evaluate("storageOwner")
                    ids = []
                    for name, pos in [('第一讲',10),('第二讲',28)]:
                        key = str(width)+name
                        files = json.dumps([str(core.MEDIA / (name+'.mp4'))])
                        core.q("""INSERT INTO jobs(owner,url,key,status,title,files,created,updated)
                            VALUES(?,?,?,'done',?,?,1,1)""",(owner,'https://example.test/'+key,key,'示例'+name,files))
                        jid = core.q('SELECT max(id) n FROM jobs',one=True)['n']
                        ids.append(jid)
                        core.q('INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES(?,?,0,?,120,0,1)',(owner,jid,pos))
                    self.check_access_changes(page, width, url, owner)
                    self.assertEqual(page.locator('#goalKind option').count(),8)
                    # Every ordinary task opens its own editor in the same surface.
                    for value in page.locator('#goalKind option').evaluate_all('(opts)=>opts.map(o=>o.value)'):
                        page.select_option('#goalKind', value)
                        self.assertLessEqual(page.locator('#goalPanel').evaluate('el=>el.scrollWidth-el.clientWidth'),2)
                    self.assertFalse(page.locator('#goalPrepare').count() and page.is_checked('#goalPrepare'))
                    page.select_option('#goalKind', 'course')
                    page.fill('#goalText','每周复习这门课程')
                    page.fill('#goalMinutes','1')
                    page.locator(f'#goalMatches input[value="{ids[0]}"]').check()
                    self.run_goal(page, board)
                    self.assertIn('示例第一讲',page.inner_text('#goalPanel'))
                    self.assertLessEqual(page.locator('#goalPanel').evaluate('el => el.scrollWidth-el.clientWidth'),2)
                    page.click('#goalPanel [data-action=play]')
                    video = page.locator('#watchBody video')
                    page.wait_for_function("() => { const v = document.querySelector('#watchBody video'); return v && !v.paused && v.currentTime >= 10; }")
                    video.evaluate('v => { v.currentTime = 69.5; }')
                    page.wait_for_function("() => document.querySelector('#watchBody video').paused")
                    self.assertAlmostEqual(video.evaluate('v => v.currentTime'),70,delta=1)
                    page.click('#watch .wbar [aria-label=返回]')
                    self.open_goals(page, width)
                    page.click('#goalPanel [data-action=toggle]')
                    page.click('#goalPanel [data-action=pause]')
                    page.wait_for_selector('#goalPanel [data-action=resume]')
                    page.click('#goalEntry')
                    self.assertTrue(page.locator('#askText').is_visible())
                    page.click('#goalEntry')
                    page.click('#goalPanel [data-action=toggle]')
                    page.on('dialog',lambda d:d.accept())
                    page.click('#goalPanel [data-action=end]')
                    page.wait_for_selector('#goalForm')
                    page.click('#goalPanel [data-action=cancel]')
                    page.click('#goalEntry')
                    page.select_option('#goalKind', 'queue')
                    page.fill('#goalText','看两讲')
                    page.fill('#goalMinutes','5')
                    for jid in reversed(ids):
                        page.locator(f'#goalMatches input[value="{jid}"]').check()
                    self.run_goal(page, board)
                    play = page.locator('#goalPanel [data-action=play]')
                    self.assertEqual(play.count(),2)
                    play.first.click()
                    page.wait_for_function("id => watching?.id === id && document.querySelector('#watchBody video')?.currentTime >= 69",arg=ids[0])
                    # Let Chrome deliver ended and open a new player from the second resume point.
                    video.evaluate('v => { v.currentTime = v.duration - .5; }')
                    page.wait_for_function("""id => {
                        const v = document.querySelector('#watchBody video');
                        return watching?.id === id && v && !v.paused && v.currentTime >= 28;
                    }""",arg=ids[1])
                    self.assertLess(video.evaluate('v => v.currentTime'),32)
                    self.assertEqual(errors,[])
                    page.close()
                browser.close()


if __name__ == '__main__':
    unittest.main()

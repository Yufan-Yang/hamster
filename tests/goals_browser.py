"""Chrome flows against an isolated Flask library. No network services or actual model."""
from pathlib import Path
import json
import os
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
    def test_delegate_and_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(DB_PATH=tmp+'/qa.db',STATE_DIR=tmp+'/state',MEDIA_ROOT=tmp+'/media',
                              GRABBER_PASSWORD='', LLM_API_KEY='', TG_TOKEN='')
            from shiguang import board, core, web
            self.assertEqual(Path(core.DB_PATH), Path(tmp)/'qa.db')
            core.STATE.mkdir(parents=True,exist_ok=True)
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
                    files = json.dumps([tmp+'/test.mp4'])
                    core.q("""INSERT INTO jobs(owner,url,key,status,title,files,created,updated)
                        VALUES(?,?,?,'done','示例第一讲',?,1,1)""",(owner,'https://example.test/'+str(width),str(width),files))
                    jid = core.q('SELECT max(id) n FROM jobs',one=True)['n']
                    core.q('INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES(?,?,0,10,720,0,1)',(owner,jid))
                    page.evaluate('openAsk()')
                    page.click('#goalEntry')
                    page.wait_for_selector('#goalMatches input')
                    self.assertEqual(page.locator('#goalKind option').count(),8)
                    # Every ordinary task opens its own editor in the same surface.
                    for value in page.locator('#goalKind option').evaluate_all('(opts)=>opts.map(o=>o.value)'):
                        page.select_option('#goalKind', value)
                        self.assertLessEqual(page.locator('#goalPanel').evaluate('el=>el.scrollWidth-el.clientWidth'),2)
                    self.assertFalse(page.locator('#goalPrepare').count() and page.is_checked('#goalPrepare'))
                    page.select_option('#goalKind', 'course')
                    page.fill('#goalText','每周复习这门课程')
                    page.locator('#goalMatches input').first.check()
                    page.click('#goalForm [type=submit]')
                    page.wait_for_selector('#goalPanel article, #goalError:not(:empty)')
                    self.assertFalse(page.inner_text('#goalError'))
                    task = board.claim_task('test-ui',['goal_check'])
                    self.assertIsNotNone(task)
                    board.run_claimed(task,'test-ui')
                    page.wait_for_selector('#goalPanel [data-action=play]')
                    self.assertIn('示例第一讲',page.inner_text('#goalPanel'))
                    self.assertLessEqual(page.locator('#goalPanel').evaluate('el => el.scrollWidth-el.clientWidth'),2)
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
                    self.assertEqual(errors,[])
                    # Check media events without granting access to real video or the live player.
                    page.evaluate('''() => {
                      const el = document.createElement('video');
                      document.body.append(el);
                      let stopped = false;
                      el.pause = () => { stopped = true; };
                      Object.defineProperty(el,'duration',{value:1200});
                      const prior = watching;
                      const player = watching = {id:1,part:0};
                      const plan = {owner:storageOwner, privacy:privateViewEpoch, row:{end:120}, queue:[]};
                      window.followGoalPlan(plan,player,el);
                      el.currentTime = 118;
                      el.dispatchEvent(new Event('timeupdate'));
                      if (stopped) throw new Error('early pause');
                      el.currentTime = 121;
                      el.dispatchEvent(new Event('timeupdate'));
                      if (!stopped) throw new Error('budget ignored');
                      const opened = [];
                      const original = openWatch;
                      openWatch = (...args) => opened.push(args);
                      plan.queue.push({job:2,part:0,start:55});
                      player.goalEnded();
                      watching = prior;
                      player.goalEnded();
                      if (opened.length !== 1 || opened[0][0] !== 2 || opened[0][2] !== 55)
                        throw new Error('unexpected handoff');
                      openWatch = original;
                      el.remove();
                    }''')
                    page.close()
                browser.close()


if __name__ == '__main__':
    unittest.main()

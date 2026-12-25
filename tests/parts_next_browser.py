"""Local synthetic videos and a stubbed provider. No external jobs or downloads."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def seed(core, root, n):
    path = root / f'part-{n}.mp4'
    if n == 1:
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=12',
                        '-t','12','-c:v','libx264','-preset','ultrafast','-g','12','-threads','1',str(path)],check=True)
    else:
        shutil.copyfile(root / 'part-1.mp4', path)
    now = time.time()
    owner = 'user:performance-qa'
    title = f'Part {n}'
    analysis = dict(title=title,library='TV',show='Audit Browser',season=1,episode=n)
    core.q("INSERT INTO jobs(owner,url,key,title,status,files,analysis,created,updated) VALUES(?,?,?,?,'done',?,?,?,?)",
           (owner, f'https://www.bilibili.com/video/BV1testlocal?p={n}',f'bilibili:BV1testlocal:p{n}',title,
            json.dumps([str(path)]),json.dumps(analysis),now,now))
    return core.q('SELECT MAX(id) FROM jobs',one=True)[0]


def run():
    with tempfile.TemporaryDirectory() as folder:
        core,_ = prepare(folder,20,40)
        from shiguang import pipeline
        first, second, fourth = [seed(core,core.MEDIA,n) for n in (1,2,4)]
        target = Path(os.environ.get('PARTS_QA_OUTPUT') or tempfile.mkdtemp(prefix='shiguang-parts-browser-'))
        target.mkdir(parents=True,exist_ok=True)
        server = make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        directory = {'pages':[{'page':n,'part':f'分段 {n}'} for n in range(1,5)]}
        try:
            with patch.object(pipeline,'bili_view',return_value=directory) as provider, sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),
                    args=['--no-sandbox','--autoplay-policy=no-user-gesture-required'])
                context = browser.new_context(service_workers='block')
                assert context.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
                page=context.new_page()
                errors=[]
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.set_default_timeout(12000)
                page.goto(base)
                page.wait_for_function('workspaceLoaded && !workspaceLoading')
                page.set_viewport_size({'width':390,'height':860})
                page.evaluate('openSteward()')
                panel = page.locator('#partsAudit')
                panel.get_by_text('查看本地视频').click()
                panel.get_by_text('检查分 P',exact=True).wait_for()
                provider.assert_not_called()
                panel.get_by_text('检查分 P',exact=True).click()
                expect(panel).to_contain_text('缺 1 P')
                expect(panel.get_by_role('checkbox')).to_have_count(1)
                panel.get_by_role('checkbox').check()
                page.screenshot(path=str(target/'audit.png'))
                page.once('dialog',lambda dialog:dialog.dismiss())
                panel.locator('[data-queue-parts]').click()
                assert provider.call_count == 1
                page.once('dialog', lambda dialog: dialog.accept())
                panel.locator('[data-queue-parts]').click()
                expect(panel).to_contain_text('已加入 1 个')
                assert provider.call_count == 2
                assert core.q("SELECT count(*) FROM jobs WHERE owner=? AND key=?",
                              ('user:performance-qa','bilibili:BV1testlocal:p3'),one=True)[0] == 1
                page.evaluate('resetSteward()')
                page.evaluate('id=>openVideoParts(id)',first)
                expect(panel).to_contain_text('缺 0 P')
                expect(panel.get_by_role('checkbox')).to_have_count(0)
                page.evaluate('resetSteward()')
                for width in (1440,390):
                    page.set_viewport_size({'width':width,'height':860})
                    page.evaluate('id=>{openWatch(id,0,0)}',first)
                    page.wait_for_function("document.querySelector('#watch video')?.currentTime>0")
                    page.locator('#playbackSettings > summary').click()
                    autoplay = page.locator('#autoplaySeries')
                    expect(autoplay).not_to_be_checked()
                    autoplay.evaluate('el=>el.scrollIntoView({block:"center"})')
                    page.wait_for_function('document.querySelector("#autoplaySeries").getBoundingClientRect().bottom<innerHeight')
                    autoplay.check()
                    page.keyboard.press('Escape')
                    expect(page.locator('#playbackSettings')).not_to_have_attribute('open','')
                    page.locator('#watch').evaluate('el=>el.scrollTop=0')
                    def finish():
                        page.locator('#watch video').evaluate('async el=>{el.currentTime=el.duration-.25;if(el.paused)await el.play()}')
                        page.wait_for_function("document.querySelector('#watch video')?.ended")
                        page.locator('#nextEpisode').get_by_text('取消',exact=True).wait_for()
                    finish()
                    page.locator('#nextEpisode').get_by_text('取消',exact=True).click()
                    expect(page.locator('#nextEpisode')).to_be_hidden()
                    assert page.evaluate('watching.id') == first
                    assert page.evaluate('nextEpisode===null')
                    assert page.evaluate("localPartNumber({name:'demo_P03.mp4'})") == 3
                    page.locator('#watch').evaluate('el=>el.scrollTop=0')
                    finish()
                    assert page.locator('#nextEpisode').evaluate('(n)=>n.scrollWidth<=n.clientWidth+1')
                    assert page.evaluate('document.querySelector("#watch").scrollWidth<=innerWidth+1')
                    expect(page.locator('#nextEpisode')).to_be_in_viewport()
                    page.screenshot(path=str(target / f'next-{width}.png'))
                    if width == 390:
                        page.locator('#nextEpisode').get_by_text('立即播放').click()
                    page.wait_for_function('id=>watching?.id===id && document.querySelector("#watch video")?.currentTime>0',arg=second,timeout=12000)
                    expect(autoplay).to_be_checked()
                    expect(page.locator('#nextEpisode')).to_be_hidden()
                    page.locator('#watch video').evaluate("el=>el.currentTime=el.duration-.2")
                    expect(page.locator('#nextEpisode')).to_contain_text('缺少第 3 集')
                    assert page.evaluate('watching.id') == second
                    page.evaluate('closeWatch()')
                    page.wait_for_function('document.querySelector("#watch").hidden')
                # If the player closes while the next-item lookup is pending, discard the result.
                page.evaluate('id=>openWatch(id,0,0)',first)
                page.wait_for_function("document.querySelector('#watch video')?.currentTime>0")
                page.evaluate('toggleSeriesAutoplay(true)')
                page.evaluate('''() => {
                  const original = fetchFollowingEpisode;
                  window.delayNext = null;
                  fetchFollowingEpisode = async t => {
                    const item = await original(t);
                    await new Promise(r=>window.delayNext=r);
                    return item;
                  };
                }''')
                page.locator('#watch video').evaluate("el=>el.currentTime=el.duration-.2")
                page.wait_for_function("typeof window.delayNext==='function'")
                page.evaluate("closeWatch();window.delayNext()")
                page.wait_for_function('document.querySelector("#watch").hidden')
                assert page.evaluate('watching === null && nextEpisode === null')
                assert not errors,errors
                browser.close()
                print('PASS local inventory, review, cancel, queue confirmation, real ended, countdown, immediate play, gap stop',target)
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__=='__main__':
    run()

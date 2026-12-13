"""Normal login and actual playback across refresh and independent Chromium profiles."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def run(quality=False):
    with tempfile.TemporaryDirectory() as folder:
        core, _ = prepare(folder, 300, 1000)
        from shiguang import library_facts, browse_index
        path = core.MEDIA / 'resume.mp4'
        if quality:
            from media_quality_browser import create_source, switch, switch_playing
            create_source(core,path)
        else:
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                            '-t','120','-c:v','libx264','-g','12','-threads','1',str(path)],check=True,timeout=90)
        now = time.time()
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa','https://example.test/resume','Resume','done',?,?,?,?)",
               (json.dumps([str(path)]),json.dumps({'title':'Resume','library':'Videos'}),now,now))
        jid = core.q('SELECT MAX(id) FROM jobs',one=True)[0]
        while not browse_index.state()['ready']:
            browse_index.build_batch()
        while not library_facts.state()['ready']:
            library_facts.build_batch(limit=100)
        server = make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        errors = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ['CHROMIUM'],args=['--autoplay-policy=no-user-gesture-required'])
                def login(width):
                    ctx = browser.new_context(viewport={'width':width,'height':840},service_workers='block')
                    assert ctx.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
                    page = ctx.new_page()
                    page.on('pageerror',lambda e:errors.append(str(e)))
                    page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
                    page.goto(base+'/?ui=next&space=library',wait_until='domcontentloaded')
                    return page

                def play(page, expected):
                    page.wait_for_function('workspaceLoaded && !workspaceLoading')
                    page.evaluate('id=>openWatch(id)',jid)
                    page.wait_for_function('''() => {
                      const v=document.querySelector('#watchBody video');
                      return v && !v.seeking && v.readyState>=2 && v.currentTime>0;
                    }''')
                    video = page.locator('#watchBody video')
                    if quality:page.locator('#playbackSettings > summary').click()
                    actual = video.evaluate('v=>v.currentTime')
                    print(json.dumps(dict(width=page.viewport_size['width'],target=expected,actual=actual,error=abs(actual-expected))),flush=True)
                    assert abs(actual-expected)<=3
                    return video

                def save(page,video,target):
                    # The timeupdate handler may save before pause; accept either actual save.
                    with page.expect_response(lambda r:r.url==base+f'/api/watch/{jid}' and r.request.method=='POST'
                                              and r.request.post_data_json.get('pos', 0)>=target) as event:
                        video.evaluate('async (v,t)=>{v.currentTime=t;await v.play()}',target)
                        page.wait_for_function("t=>document.querySelector('#watchBody video').currentTime>t+0.25",arg=target)
                        position=video.evaluate('v=>{v.pause();return v.currentTime}')
                    assert event.value.ok
                    return position

                first=login(1440)
                initial=play(first,0)
                saved=save(first,initial,27)
                if quality:
                    switch(first,initial,base)
                first.reload(wait_until='domcontentloaded')
                resumed=play(first,saved)
                if quality:
                    switch_playing(first,resumed)
                saved=save(first,resumed,52)
                second=login(390)
                saved=save(second,play(second,saved),73)
                first.reload(wait_until='domcontentloaded')
                video=play(first,saved)
                # Deliberate rewind must sync even though it is earlier than the last save.
                saved=save(first,video,19)
                second.reload(wait_until='domcontentloaded')
                video=play(second,saved)
                video.evaluate('v=>v.currentTime=36')
                second.wait_for_function("document.querySelector('#watchBody video').currentTime>36.25")
                endpoint=base+f'/api/watch/{jid}'
                second.route(endpoint,lambda route:route.fulfill(status=503,body='temporary'),times=1)
                with second.expect_response(lambda r:r.url==endpoint and r.status==503):
                    saved=video.evaluate('v=>{v.pause();return v.currentTime}')
                second.wait_for_function('watching.lastProgress===null')
                with second.expect_response(lambda r:r.url==endpoint and r.ok):
                    second.evaluate('saveWatch()')
                first.reload(wait_until='domcontentloaded')
                play(first,saved)
                browser.close()
                assert not errors,errors
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__=='__main__':
    run()

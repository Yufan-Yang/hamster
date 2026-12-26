"""Real Chromium handoff and background audio on a disposable local server."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def run():
    with tempfile.TemporaryDirectory() as folder:
        core, _ = prepare(folder,20,40)
        from shiguang import board
        output = Path(os.environ.get('AUDIO_QA_OUTPUT') or folder)
        output.mkdir(parents=True,exist_ok=True)
        source = core.MEDIA / 'background-fixture.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=12',
            '-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=44100','-t','90','-c:v','libx264','-threads','1',
            '-preset','ultrafast','-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(source)],check=True)
        now = time.time()
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES(?,?,?,'done',?,?,?,?)",
               ('user:performance-qa','https://example.invalid/listening','Audio session QA',
                json.dumps([str(source)]),json.dumps({'title':'Audio session QA'}),now,now))
        jid = core.q('SELECT MAX(id) FROM jobs',one=True)[0]
        server = make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                if os.getenv('AUDIO_WEBKIT'):
                    browser = pw.webkit.launch(executable_path=os.environ['AUDIO_WEBKIT'])
                else:
                    browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),
                        args=['--no-sandbox','--autoplay-policy=no-user-gesture-required'])
                ctx = browser.new_context(service_workers='block')
                assert ctx.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
                page = ctx.new_page()
                page.set_default_timeout(9000)
                errors = []
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.add_init_script("""(() => {
                  window.qaControls = {};
                  if (!navigator.mediaSession) return;
                  const set = navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);
                  navigator.mediaSession.setActionHandler = (name,fn)=>{set(name,fn);window.qaControls[name]=fn};
                })()""")
                page.goto(base)
                page.wait_for_function('workspaceLoaded && !workspaceLoading')
                for width in (390,1440):
                    page.set_viewport_size({'width':width,'height':860})
                    page.evaluate('id=>openWatch(id,0,0)',jid)
                    page.wait_for_function("document.querySelector('#watch video')?.readyState>=1")
                    video = page.locator('#watch video')
                    video.evaluate('el=>{el.pause();el.currentTime=24;el.playbackRate=1.5;el.muted=true}')
                    page.locator('#playbackSettings > summary').click()
                    page.locator('#listenToggle').click()
                    if width==390:
                        expect(page.locator('#listenStatus')).to_be_visible()
                        assert video.evaluate('el=>el.currentTime')>=23
                        page.locator('#listenStatus button').click()
                        expect(page.locator('#listenStatus')).to_be_hidden()
                        assert video.evaluate('el=>el.paused && el.currentTime>=23')
                        page.locator('#playbackSettings > summary').click()
                        page.locator('#listenToggle').click()
                        expect(page.locator('#listenStatus')).to_be_visible()
                        task = board.claim_task('qa-listen',['browser_remux'])
                        assert task and task['payload']['listen']
                        board.run_claimed(task,'qa-listen')
                    audio = page.locator('#watch audio')
                    page.wait_for_function("document.querySelector('#watch audio')?.currentTime>=23")
                    assert page.locator('#watch video').count()==0
                    assert audio.evaluate('el=>el.paused && el.muted && el.playbackRate===1.5 && Math.abs(el.currentTime-24)<1')
                    assert audio.evaluate("el=>new URL(el.currentSrc).searchParams.get('listen')==='1'")
                    page.evaluate("document.querySelector('#watch').scrollTop=0")
                    page.screenshot(path=str(output / f'listen-{width}.png'))
                    page.evaluate("window.qaControls.play ? window.qaControls.play() : document.querySelector('#watch audio').play()")
                    page.wait_for_function("document.querySelector('#watch audio').currentTime>24.2")
                    page.get_by_role('button',name='收起',exact=True).click()
                    expect(page.locator('#watch')).to_have_class('listening-dock')
                    assert audio.evaluate("el=>el.getBoundingClientRect().height>=44")
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
                    page.screenshot(path=str(output/f'dock-{width}.png'))
                    # WebKit builds without Media Session still support native audio.
                    if not os.getenv('AUDIO_WEBKIT'):
                        assert page.evaluate('!!(qaControls.seekforward && qaControls.pause && qaControls.seekto && qaControls.play)')
                    page.evaluate("qaControls.seekforward ? qaControls.seekforward({seekOffset:10}) : document.querySelector('#watch audio').currentTime+=10")
                    assert audio.evaluate("el=>el.currentTime>33")
                    page.evaluate("qaControls.pause ? qaControls.pause() : document.querySelector('#watch audio').pause()")
                    assert audio.evaluate('el=>el.paused')
                    page.evaluate("qaControls.seekto ? qaControls.seekto({seekTime:30}) : document.querySelector('#watch audio').currentTime=30")
                    page.evaluate("window.qaControls.play ? window.qaControls.play() : document.querySelector('#watch audio').play()")
                    page.wait_for_function("document.querySelector('#watch audio').currentTime>30.1")
                    before = audio.evaluate('el=>el.currentTime')
                    other = ctx.new_page()
                    other.goto('about:blank')
                    other.bring_to_front()
                    # Headless Chromium can report all tabs as visible. Record the
                    # observed visibility separately from the real media clock.
                    hidden = page.evaluate('document.hidden')
                    other.wait_for_timeout(1400)
                    after = audio.evaluate('el=>el.currentTime')
                    assert after>before+.8,(before,after)
                    page.bring_to_front()
                    other.close()
                    page.locator('#listenExpand').click()
                    page.locator('#backToVideo').click()
                    page.wait_for_function("document.querySelector('#watch video')?.currentTime>29")
                    assert page.locator('#watch audio').count()==0
                    assert video.evaluate("el=>el.playbackRate===1.5 && el.currentTime<43")
                    page.wait_for_function("!document.querySelector('#watch video').paused")
                    video.evaluate('el=>{el.muted=false}')
                    page.locator('#playbackSettings > summary').click()
                    page.locator('#listenToggle').click()
                    page.wait_for_function("document.querySelector('#watch audio')?.currentTime>29")
                    assert audio.evaluate('el=>!el.paused && !el.muted && el.playbackRate===1.5')
                    page.locator('#listenMinimize').click()
                    assert page.evaluate('''() => {
                        document.querySelector('#listenStop').click();
                        const watch = document.querySelector('#watch');
                        return watch.hidden || watch.classList.contains('listening-dock');
                    }'''), 'Closing the compact player expanded the full title and controls'
                    page.wait_for_function("document.querySelector('#watch').hidden")
                    assert page.evaluate("!navigator.mediaSession?.metadata && !window.qaControls.play && !document.querySelector('#watch audio')")
                    print('PASS',width,'seek, speed, pause, Range, dock, tab switch, return to video, cleanup',
                          dict(hidden=hidden,progress=round(after-before,2)),flush=True)
                assert not errors,errors
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            core.DB.close()


if __name__ == '__main__':
    run()

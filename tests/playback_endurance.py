"""Isolated Pi library behind SSH with a Mac Chromium client. No production sign-in."""
import hashlib,json,sys,tempfile,threading,time,subprocess,random
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
def serve():
    from performance_fixture import prepare
    from werkzeug.serving import make_server,WSGIRequestHandler
    from flask import jsonify
    class Quiet(WSGIRequestHandler):
        def log_request(self,*args,**kwargs):pass
    hashes=json.loads(Path('manifest.json').read_text())
    def stable():return all(hashlib.sha256(Path(k).read_bytes()).hexdigest()==v for k,v in hashes.items())
    assert stable()
    with tempfile.TemporaryDirectory(dir='/mnt/disk1',prefix='shiguang-f8-') as temp:
        core,fixture=prepare(temp,3000,100000)
        from shiguang import library_facts,browse_index
        video=core.MEDIA/'long.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-stream_loop','229','-i','f8-base.mp4','-c','copy','-movflags','+faststart',str(video)],check=True,timeout=180)
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES(?,?,?,'done',?,?,?,?)",
           ('user:performance-qa','https://example.test/f8','1080p endurance',json.dumps([str(video)]),
            json.dumps({'library':'Videos','title':'1080p endurance'}),time.time(),time.time()))
        jid=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
        while not browse_index.state()['ready']:browse_index.build_batch()
        while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
        stop=threading.Event()
        @core.app.get('/api/qa/endurance')
        def info():
            return jsonify(job=jid,bytes=video.stat().st_size,stable=stable(),manifest=hashes,fixture=fixture)
        @core.app.post('/api/qa/stop')
        def finish():
            stop.set()
            return jsonify(ok=True)
        server=make_server('127.0.0.1',18795,core.app,threaded=True,request_handler=Quiet)
        thread=threading.Thread(target=server.serve_forever)
        thread.start()
        print('ready',flush=True)
        stop.wait(3000)
        server.shutdown()
        thread.join()
        assert stable()

def run():
    from playwright.sync_api import sync_playwright
    import os
    base='http://127.0.0.1:18895'
    output=Path(sys.argv[2])
    report={'passed':False,'samples':[],'seeks':[],'errors':[],'scope':'Pi to desktop Chrome via SSH, synthetic 1080p 24fps, no production data'}
    def save():output.write_text(json.dumps(report,indent=2))
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ['CHROMIUM'],headless=True,args=['--mute-audio','--autoplay-policy=no-user-gesture-required','--disable-background-timer-throttling'])
        ctx=browser.new_context(service_workers='block',viewport=dict(width=1440,height=900))
        try:
            assert ctx.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            meta=ctx.request.get(base+'/api/qa/endurance').json()
            assert meta['stable']
            report['server']=meta
            page=ctx.new_page()
            page.on('pageerror',lambda e:report['errors'].append(type(e).__name__))
            page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
            page.goto(base+'/?ui=next&space=library',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=60000)
            page.evaluate('id=>openWatch(id)',meta['job'])
            page.wait_for_function('watching?.health?.firstFrame>0',timeout=30000)
            info=page.evaluate("""()=>{window.v=document.querySelector('#watchBody video');return [v.duration,v.videoWidth,v.videoHeight,v.currentTime,v.playbackRate]}""")
            assert info[0]>1820 and info[1:3]==[1920,1080] and info[4]==1
            report['video']=info
            report['bitrate_mbps']=meta['bytes']*8/info[0]/1e6
            started=time.monotonic()
            previous=info[3]
            while True:
                elapsed=time.monotonic()-started
                sample=page.evaluate('()=>({position:v.currentTime,paused:v.paused,error:v.error?.code,health:watching.health,rate:v.playbackRate})')
                report['samples'].append(dict(elapsed=elapsed,**sample))
                save()
                assert not sample.get('error') and not sample['paused'] and sample['rate']==1
                if elapsed>=1800:break
                if elapsed>20:assert sample['position']>previous
                previous=sample['position']
                page.wait_for_timeout(min(15000,max(100,(1800-elapsed)*1000)))
            report['buffer_fraction']=sample['health']['bufferMs']/1000/elapsed
            assert report['buffer_fraction']<.01 and sample['position']-info[3]>=elapsed*.99
            rng=random.Random(20261213)
            for _ in range(20):
                t=rng.uniform(2,info[0]-5)
                earlier=time.monotonic()
                page.evaluate('t=>{v.currentTime=t}',t)
                page.wait_for_function('t=>!v.seeking && v.readyState>=2 && v.currentTime>=t+.1 && v.currentTime<t+3',arg=t,timeout=15000)
                report['seeks'].append(dict(target=t,elapsed=time.monotonic()-earlier))
                save()
            report['passed']=not report['errors'] and ctx.request.get(base+'/api/qa/endurance').json()['stable']
            assert report['passed']
        finally:
            save()
            ctx.request.post(base+'/api/qa/stop')
            browser.close()
if __name__=='__main__':(serve if sys.argv[1]=='serve' else run)()

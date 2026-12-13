"""Measure real detail, decoded frame and focus restoration on an isolated Pi library."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import time
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url', required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--source', type=Path, required=True)
parser.add_argument('--samples', type=int, default=100)
parser.add_argument('--rounds', type=int, default=3)
parser.add_argument('--shutdown', action='store_true')
args = parser.parse_args()
url = args.url.rstrip('/')
address = urlsplit(url)
if address.hostname != '127.0.0.1' or address.scheme != 'http' or address.username or address.path or address.query or address.fragment:
    parser.error('Only an isolated loopback fixture is supported')
if not 3 <= args.samples <= 100 or not 1 <= args.rounds <= 3:
    parser.error('Invalid sample bounds')
source = json.loads(args.source.read_text())['source_sha256']
report = dict(scope='Desktop Chromium 1440px, direct synthetic 1080p H264, two additional logged-in contexts',
              test_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), runs=[], errors=[], passed=False)


def save():
    args.output.write_text(json.dumps(report, indent=2))


def measure(page, jid):
    start = time.monotonic()
    result = {}
    try:
        button = page.locator(f'[data-lq-id="{jid}"] .lq-open')
        # Locator.click scrolls and resolves the button again if the page updates.
        page.evaluate("""() => {
            window.__sample={};
            document.addEventListener('click', event => {
                const el=event.target.closest('[data-lq-id] .lq-open');
                if(!el)return;
                const s=window.__sample;
                s.start=performance.now();s.y=scrollY;s.button=el;
                s.jid=el.closest('[data-lq-id]').dataset.lqId;
                s.rule=JSON.stringify(libraryQueryView.rule);
                const observer=new MutationObserver(()=>{
                    const v=document.querySelector('#watchBody video');
                    if(!v || document.querySelector('#watch').hidden) return;
                    observer.disconnect();
                    v.requestVideoFrameCallback((at,frame)=>{
                        s.frame=performance.now()-s.start;
                        s.width=frame.width;s.height=frame.height;
                        s.direct=new URL(v.currentSrc).pathname.startsWith('/play/');
                    });
                    requestAnimationFrame(()=>requestAnimationFrame(()=>{
                        if(document.querySelector('#watchBody .wtitle')?.innerText && v.controls)
                            s.detail=performance.now()-s.start;
                    }));
                });
                observer.observe(document.querySelector('#watch'),{subtree:true,childList:true,attributes:true});
            },{once:true,capture:true});
        }""")
        button.click(timeout=5000)
        page.wait_for_function('window.__sample.detail && window.__sample.frame', timeout=10000)
        result.update(page.evaluate("""()=>{const s=window.__sample;return {detail:s.detail,frame:s.frame,
            width:s.width,height:s.height,direct:s.direct,id:watching?.id}}"""))
        assert result['id'] == jid and result['width'] == 1920 and result['height'] == 1080 and result['direct']
        page.evaluate("""()=>document.addEventListener('keydown',()=>{
            const s=window.__sample;s.back=performance.now();
            function check(){
                if(s!==window.__sample || performance.now()-s.back>10000)return;
                const focus=document.activeElement;
                if(document.querySelector('#watch').hidden && focus.matches('.lq-open') &&
                   focus.closest('[data-lq-id]')?.dataset.lqId===s.jid && focus.getClientRects().length &&
                   Math.abs(scrollY-s.y)<2 && JSON.stringify(libraryQueryView.rule)===s.rule)
                    requestAnimationFrame(()=>s.restored=performance.now()-s.back);
                else requestAnimationFrame(check);
            }
            requestAnimationFrame(check);
        },{once:true,capture:true})""")
        page.keyboard.press('Escape')
        page.wait_for_function('window.__sample.restored',timeout=10000)
        result['back'] = page.evaluate('window.__sample.restored')
        result['same_node'] = page.evaluate('document.activeElement===window.__sample.button')
    except Exception as error:
        result['failure'] = type(error).__name__
        result['description'] = str(error)[:350]
        result['state'] = page.evaluate("""()=>({visible:!document.querySelector('#watch').hidden,
            focused:document.activeElement===window.__sample?.button,
            tag:document.activeElement.tagName,css:document.activeElement.className,
            job:document.activeElement.closest('[data-job]')?.dataset.job,
            connected:window.__sample?.button?.isConnected,rule:JSON.stringify(libraryQueryView.rule)===window.__sample?.rule,
            candidates:document.querySelectorAll('[data-lq-id] .lq-open').length,delta:Number.isFinite(window.__sample?.y)?scrollY-window.__sample.y:null,
            detail:window.__sample?.detail,frame:window.__sample?.frame,hasVideo:!!document.querySelector('#watchBody video')})""")
        for key in ('detail','frame','back'):
            result.setdefault(key, max(10000, (time.monotonic()-start)*1000))
        if result['state']['visible']:
            page.keyboard.press('Escape')
    return result


def summarize(rows):
    stats = {}
    for name in ('detail','frame','back'):
        values = sorted(row[name] for row in rows)
        stats[name] = dict(n=len(values),p50=statistics.median(values),p95=values[math.ceil(len(values)*.95)-1],maximum=max(values))
    return stats


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM'),args=['--autoplay-policy=no-user-gesture-required'])
    control = None
    try:
        for width in (390,768,1440):
            context = browser.new_context(viewport={'width':width,'height':900},service_workers='block')
            fixture = context.request.get(url+'/api/performance_fixture/status').json()
            assert fixture.get('load_fixture') is True and fixture['source_sha256'] == source
            report['fixture'] = fixture
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page = context.new_page()
            page.on('pageerror',lambda e:report['errors'].append(str(e)[:150]))
            page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading')
        control = context.request
        jid = fixture['playback_id']
        page.get_by_role('button',name='筛选与视图',exact=True).click()
        page.wait_for_function('libraryQueryView.total!==null && !libraryQueryView.flight')
        page.evaluate("""()=>replaceLibraryQueryRule({version:1,filters:{text:'1080p synthetic playback'},
                      sort:{field:'added',direction:'desc'}})""")
        page.wait_for_function('libraryQueryView.total===1 && !libraryQueryView.flight')
        player = context.new_page()
        for turn in range(args.rounds):
            for tasks in ((4,0) if turn%2 else (0,4)):
                run = dict(tasks=tasks,round=turn+1,warmups=[],samples=[])
                report['runs'].append(run)
                assert control.post(url+'/api/load_fixture/scenario',data=dict(tasks=tasks,fragments=4,seconds=7200,index=bool(tasks))).ok
                if tasks:
                    player.goto(f'{url}/play/{jid}/0',wait_until='domcontentloaded')
                    player.evaluate("""async()=>{const v=document.querySelector('video');v.loop=true;v.muted=true;await v.play();
                        window.framesSeen=0;function tick(){framesSeen++;v.requestVideoFrameCallback(tick)}tick()}""")
                else:
                    player.goto('about:blank')
                if tasks:
                    deadline=time.monotonic()+60
                    while True:
                        status=control.get(url+'/api/load_fixture/status').json()
                        if len(status['downloads'])==4 and all(x.get('completed',0)>0 for x in status['downloads']) and status['index']['rows']>0:
                            break
                        if time.monotonic()>deadline:
                            run['admission_failure']=status
                            raise RuntimeError('four active downloads and index required')
                        time.sleep(.5)
                for i in range(args.samples+5):
                    if i == 5:
                        run['before']=control.get(url+'/api/load_fixture/status').json()
                        if tasks:
                            run['initial_frames']=player.evaluate('framesSeen')
                        start=time.monotonic()
                    row = measure(page,jid)
                    run['warmups' if i<5 else 'samples'].append(row)
                    save()
                    if row.get('failure'):
                        raise RuntimeError('player interaction failed: '+str(row))
                if tasks:
                    time.sleep(max(0,60-(time.monotonic()-start)))
                run['seconds']=time.monotonic()-start
                run['after']=control.get(url+'/api/load_fixture/status').json()
                run['stats']=summarize(run['samples'])
                limits=(700,3000,500) if tasks else (300,2000,300)
                run['checks']={k:run['stats'][k]['p95']<=limit for k,limit in zip(('detail','frame','back'),limits)}
                if tasks:
                    before,after=run['before'],run['after']
                    run['checks']['playback']=player.evaluate("n=>framesSeen>n+10 && !document.querySelector('video').paused",run['initial_frames'])
                    run['checks']['index']=after['index']['rows']>before['index']['rows']
                    previous={x['id']:x.get('bytes',0) for x in before['downloads']}
                    run['checks']['downloads']=len(after['downloads'])==4 and all(
                        x.get('bytes',0)>previous[x['id']] and not x.get('errors') for x in after['downloads'])
                    run['throughput_mib_s']=sum(x.get('bytes',0)-previous[x['id']] for x in after['downloads'])/2**20/run['seconds']
                    run['checks']['throughput']=run['throughput_mib_s']>=2.881776957*.9
                run['stopped']=control.post(url+'/api/load_fixture/stop',timeout=120000).json()
                run['checks']['stop']=not run['stopped']['index']['running']
                print(turn,tasks,run['stats'],run['checks'],flush=True)
                save()
        report['passed']=not report['errors'] and all(all(r['checks'].values()) for r in report['runs'])
    except Exception as error:
        report['failure']=str(error)[:900]
        raise
    finally:
        save()
        try:
            if control:
                control.post(url+'/api/load_fixture/stop',timeout=120000)
                if args.shutdown:
                    control.post(url+'/api/performance_fixture/shutdown')
        finally:
            browser.close()
assert report['passed']

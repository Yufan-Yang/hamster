"""Measure first navigation in fresh authenticated contexts, on an isolated fixture only."""
import argparse
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import time
import traceback
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

WIDTHS=(390,768,1440)
AUTH={'name':'performance-qa','password':'disposable-qa-password'}


async def snapshot(api, url):
    response=await api.get(url+'/api/load_fixture/status')
    assert response.ok
    status=await response.json()
    assert status['fixture']
    return status


async def navigate(browser,url,width):
    context=await browser.new_context(viewport=dict(width=width,height=844),service_workers='block')
    sample=dict(width=width,failure=True)
    errors=[]
    ids=set()
    started=None
    try:
        sample['phase']='login'
        assert (await context.request.post(url+'/api/login',data=AUTH)).ok
        page=await context.new_page()
        page.on('pageerror',lambda e:errors.append('pageerror'))
        def received(response):
            if urlsplit(response.url).path=='/api/jobs':
                ids.add(response.headers.get('x-request-id'))
        page.on('response',received)
        page.on('request',lambda req:errors.append('external') if not req.url.startswith(url+'/') and req.url.startswith(('http:','https:')) else None)
        # The browser may send a Blob without making its bytes available to
        # the DevTools request event. Observe a copy but still send it normally.
        await page.add_init_script("""const sendBeaconForTest=navigator.sendBeacon.bind(navigator);
            navigator.sendBeacon=(target,blob)=>{
                if(target==='/api/performance/client')blob.text().then(text=>{
                    const row=JSON.parse(text);
                    if(row.initial===1)window.__firstScreenTest=row;
                });
                return sendBeaconForTest(target,blob);
            };""")
        sample['phase']='navigation'
        started=time.monotonic()
        nav=await page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded',timeout=12000)
        assert nav.status==200
        sample['phase']='render'
        await page.wait_for_function('window.__firstScreenTest!==undefined',timeout=15000)
        data=await page.evaluate('window.__firstScreenTest')
        sample.update({key:data[key] for key in ('id','outcome','painted','shell_ready','finished_ms') if key in data})
        sample['linked']=data['id'] in ids
        sample['navigation']=await page.evaluate("""()=>{const n=performance.getEntriesByType('navigation')[0];
            return {bytes:n.transferSize,cache:n.deliveryType||'',visible:!document.hidden,
            overflow:document.documentElement.scrollWidth>innerWidth+1,
            ready:workspaceLoaded && !!state.user && !document.body.classList.contains("workspace-next") && state.jobs.length>0}}""")
        n=sample['navigation']
        assert sample['linked'] and data['outcome']=='ready' and data['painted']>0
        assert n['bytes']>0 and n['cache']!='cache' and n['visible'] and n['ready'] and not n['overflow']
        sample.update(phase='complete',failure=bool(errors))
    except Exception as exc:
        sample['exception']=type(exc).__name__
        sample['location']=[(Path(frame.filename).name,frame.lineno) for frame in traceback.extract_tb(exc.__traceback__)]
        if isinstance(exc,AttributeError):sample['attribute']=exc.name
        sample.setdefault('painted',max(15000,(time.monotonic()-started)*1000 if started else 0))
    finally:
        sample['errors']=errors
        await context.close()
    return sample


async def run(args):
    url='http://127.0.0.1:'+str(args.port)
    report=dict(client_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                scope='Separate empty HTTP caches. Shared desktop browser process. Server cache untouched.',
                scenarios=[],passed=False)
    def persist():
        temp=args.output.with_suffix('.new')
        temp.write_text(json.dumps(report,indent=2))
        temp.replace(args.output)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(executable_path=os.environ['CHROMIUM'],
                                         args=['--autoplay-policy=no-user-gesture-required'])
        control=await browser.new_context(service_workers='block')
        api=control.request
        response=await api.get(url+'/api/performance_fixture/status')
        assert response.ok
        report['server']=await response.json()
        assert report['server'].get('load_fixture') is True
        assert report['server']['pid']==args.pid
        assert (await api.post(url+'/api/login',data=AUTH)).ok
        assert not (await snapshot(api,url))['scenario'].get('running')
        report['browser']=browser.version
        viewer=await control.new_page()
        try:
            for tasks in (0,4):
                row=dict(tasks=tasks,samples=[],frames=[],passed=False)
                report['scenarios'].append(row)
                result=await api.post(url+'/api/load_fixture/scenario',
                                      data=dict(tasks=tasks,fragments=4,index=bool(tasks),seconds=1800))
                assert result.ok
                try:
                    if tasks:
                        await viewer.goto(url+'/play/'+str(report['server']['playback_id'])+'/0',wait_until='domcontentloaded')
                        await viewer.evaluate("""async()=>{const v=document.querySelector('video');
                            v.loop=true;v.muted=true;window.framesSeen=0;
                            function frame(){window.framesSeen++;v.requestVideoFrameCallback(frame)}
                            v.requestVideoFrameCallback(frame);await v.play()}""")
                        await viewer.wait_for_function('window.framesSeen>1')
                    row['start']=await snapshot(api,url)
                    start=time.monotonic()
                    for _ in range(args.sessions):
                        samples=await asyncio.gather(*(navigate(browser,url,w) for w in WIDTHS))
                        row['samples'].extend(samples)
                        if tasks:
                            row['frames'].append(await viewer.evaluate("""()=>{const v=document.querySelector('video');
                                return {playing:!v.paused&&!v.error,width:v.videoWidth,frames:window.framesSeen}}"""))
                        persist()
                    row['end']=await snapshot(api,url)
                    row['elapsed']=time.monotonic()-start
                finally:
                    stopped=await api.post(url+'/api/load_fixture/stop',timeout=120000)
                    row['stopped']=stopped.ok and not (await stopped.json())['index']['running']
                    persist()
                assert row['stopped']
                target=5000 if tasks else 3000
                row['metrics']={}
                for w in WIDTHS:
                    values=sorted(s['painted'] for s in row['samples'] if s['width']==w)
                    n=len(values)
                    row['metrics'][w]=dict(n=n,p50=values[math.ceil(n*.50)-1],
                                           p95=values[math.ceil(n*.95)-1],maximum=max(values))
                gates=dict(no_failures=all(not s['failure'] for s in row['samples']),
                           latency=all(m['p95']<=target and m['maximum']<=10000 for m in row['metrics'].values()),
                           distinct=len({s.get('id') for s in row['samples']})==len(row['samples']))
                if tasks:
                    end=row['end']
                    gates.update(playback=all(f['playing'] and f['width']==1920 and
                                 (not i or f['frames']>row['frames'][i-1]['frames']) for i,f in enumerate(row['frames'])),
                                 downloads=len(end['downloads'])==4 and all(
                                     child.get('completed',0)>0 and not child.get('errors') and child['exit_code'] is None
                                     for child in end['downloads']),
                                 indexing=end['index']['running'] and end['index']['rows']>row['start']['index']['rows']
                                 and not end['index']['errors'])
                row['gates']=gates
                row['passed']=all(gates.values())
                persist()
            report['passed']=all(r['passed'] for r in report['scenarios'])
            report['standard_coverage']=args.sessions>=20 and report['server']['jobs']>=3000 and report['server']['segments']>=100000
        finally:
            persist()
            if args.shutdown:
                await api.post(url+'/api/performance_fixture/shutdown',timeout=15000)
            await browser.close()
    assert report['passed'], 'see per-scenario evidence'


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,required=True)
    parser.add_argument('--pid',type=int,required=True)
    parser.add_argument('--sessions',type=int,default=20)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--shutdown',action='store_true')
    args=parser.parse_args()
    if not 1024<=args.port<=65535 or not 1<=args.sessions<=100:
        parser.error('invalid port or session count')
    asyncio.run(run(args))

#!/usr/bin/env python3
"""Measure shared-query UI on an explicitly disposable Pi fixture, idle and loaded."""
import argparse,asyncio,hashlib,json,math,os,shutil,statistics,time
from pathlib import Path
from urllib.parse import urlsplit
from playwright.async_api import async_playwright
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--keyword-profile',choices=['basic','mixed'],default='basic');parser.add_argument('--url',required=True);parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--samples',type=int,default=100);parser.add_argument('--rounds',type=int,default=3)
parser.add_argument('--reference-throughput',type=float,default=0);parser.add_argument('--source-manifest',type=Path);parser.add_argument('--minimum-seconds',type=int,default=60);parser.add_argument('--shutdown',action='store_true')
args=parser.parse_args();address=urlsplit(args.url)
if address.scheme!='http' or address.hostname not in ('127.0.0.1','localhost') or address.query or address.fragment or address.username:parser.error('use a loopback tunnel to an isolated fixture')
if not 0<=args.reference_throughput<=1000:parser.error('invalid throughput reference')
if not 5<=args.samples<=1000 or not 1<=args.rounds<=3 or not 10<=args.minimum_seconds<=3600:parser.error('invalid bounds')
KEYWORDS=['Standalone','Synthetic transcript','NoMatchingQaNeedle']+(['Synthetic transcript sentence 42'] if args.keyword_profile=='mixed' else [])
url=args.url.rstrip('/');args.output.parent.mkdir(parents=True,exist_ok=True)
report={'scope':'Warm shared-query submission to completed DOM paint; three normal cookie contexts on desktop Chromium',
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'configuration':{'samples_per_family_per_client':args.samples,'rounds':args.rounds,'minimum_seconds':args.minimum_seconds,'reference_throughput_mib_s':args.reference_throughput,'keyword_profile':args.keyword_profile,'keywords':KEYWORDS},'rounds':[],'errors':[],
        'limitations':['Public UI action function is invoked with a prepared rule; excludes typing time',
                       'Synthetic dataset and looped 12-second 1080p media; not actual device frame-rate certification',
                       'SSH tunnel; not physical LAN throughput certification or real iPhone Safari',
                       'No cold-cache, complete A-I acceptance or 24-hour claim']}
def persist():args.output.write_text(json.dumps(report,indent=2)+'\n')
def stats(values):return {'n':len(values),'p50_ms':statistics.median(values),'p95_ms':sorted(values)[math.ceil(.95*len(values))-1],'max_ms':max(values)} if values else None

def rule_for(family,index,now):
    if family=='keyword':return {'version':1,'filters':{'text':KEYWORDS[index%len(KEYWORDS)]},'sort':{'field':'added','direction':'desc'}}
    filters=[{'author':['Author 7'],'subtitles':True,'watch':['unwatched']},
             {'type':['video','unknown'],'size':{'max':10485760,'unknown':True},'duration':{'min':0,'unknown':True}},
             {'added':{'min':now-30*86400},'recent_days':30,'tags':['education']},
             {'subtitles':True,'watch':['unwatched']}][index%4]
    return {'version':1,'filters':filters,'sort':{'field':['author','size','added','duration'][index%4],'direction':'asc'}}

async def main():
    contexts=[];pages=[];control=None
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True,args=['--autoplay-policy=no-user-gesture-required'])
        try:
            for width in (390,768,1440):
                context=await browser.new_context(viewport={'width':width,'height':900},service_workers='block');contexts.append(context)
                response=await context.request.get(url+'/api/performance_fixture/status');fixture=await response.json()
                assert response.ok and fixture.get('load_fixture') is True,'not a disposable load fixture'
                report['server']=fixture
                if args.source_manifest:
                    manifest=json.loads(args.source_manifest.read_text())
                    for name,item in manifest['files'].items():assert fixture['source_sha256'].get(name)==item['candidate_sha256'],name+' source mismatch'
                    report['source_manifest_sha256']=hashlib.sha256(args.source_manifest.read_bytes()).hexdigest()
                assert (await context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'})).ok
                page=await context.new_page();pages.append(page);page.on('pageerror',lambda error:report['errors'].append(str(error)))
                await page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded');await page.wait_for_function('workspaceLoaded && !workspaceLoading')
                await page.get_by_role('button',name='筛选与视图',exact=True).click();await page.wait_for_function('libraryQueryView.total!==null && !libraryQueryView.flight')
            control=contexts[0].request;playback=await contexts[0].new_page()
            # A real scroll/observer path, before starting any mutable load.
            page=pages[-1]
            for _ in range(40):
                before=await page.evaluate('libraryQueryView.pages.length')
                if before>=20:break
                await page.locator('[data-lq-more]').scroll_into_view_if_needed()
                await page.wait_for_function('(n)=>libraryQueryView.pages.length>n && !libraryQueryView.flight',arg=before)
                assert await page.locator('[data-lq-id]').count()<=240
            assert await page.evaluate('libraryQueryView.pages.length>=20')
            await page.evaluate('window.scrollTo(0,0)');await page.wait_for_function('libraryQueryView.windowStart===0')
            reference=await page.evaluate('[...document.querySelectorAll("[data-lq-id]")].map(node=>Number(node.dataset.lqId))')
            for view in ('landscape','table','poster'):
                await page.evaluate('(view)=>setLibraryQueryView(view)',view)
                assert await page.evaluate('[...document.querySelectorAll("[data-lq-id]")].map(node=>Number(node.dataset.lqId))')==reference
            report['preflight']={'twenty_pages_bounded_dom':True,'three_views_same_window_order':True,'dataset_jobs':fixture['jobs'],'segments':fixture['segments']};persist()
            async def measure(client,family,index):
                page=pages[client];rule=rule_for(family,index,time.time());started=time.perf_counter()
                try:
                    await page.evaluate('(rule)=>{window.__queryStarted=performance.now();replaceLibraryQueryRule(rule);showLibraryQueryResults();}',rule)
                    await page.wait_for_function('!libraryQueryView.flight && (libraryQueryView.total!==null || !!libraryQueryView.error)',timeout=12000)
                    result=await page.evaluate('''()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve({elapsed_ms:performance.now()-window.__queryStarted,error:libraryQueryView.error,total:libraryQueryView.total,pending:libraryQueryView.pending,indexing:libraryQueryView.indexing,nodes:document.querySelectorAll('[data-lq-id]').length,overflow:document.documentElement.scrollWidth>innerWidth+1}))))''')
                    result.update(client=client,family=family,case=index%(len(KEYWORDS) if family=='keyword' else 4));result['failure']=bool(result['error'] or result['overflow'] or result['nodes']>240)
                    if result['failure']:result['elapsed_ms']=max(10000,result['elapsed_ms'])
                    return result
                except Exception as error:return {'client':client,'family':family,'case':index%(len(KEYWORDS) if family=='keyword' else 4),'elapsed_ms':max(10000,(time.perf_counter()-started)*1000),'failure':True,'error':type(error).__name__}
            for round_index in range(args.rounds):
                for tasks in ((0,4) if round_index%2==0 else (4,0)):
                    run={'round':round_index+1,'tasks':tasks,'samples':[],'warmups':[]};report['rounds'].append(run);persist()
                    response=await control.post(url+'/api/load_fixture/scenario',data={'tasks':tasks,'fragments':4,'seconds':7200,'index':tasks>0});assert response.ok,await response.text()
                    if tasks:
                        await playback.goto(url+f'/play/{fixture["playback_id"]}/0',wait_until='domcontentloaded')
                        await playback.evaluate('''async()=>{const v=document.querySelector('video');v.muted=true;v.loop=true;window.__qaFrames=0;window.__qaLastFrame=performance.now();window.__qaMaxGap=0;const frame=()=>{__qaFrames++;__qaMaxGap=Math.max(__qaMaxGap,performance.now()-__qaLastFrame);__qaLastFrame=performance.now();v.requestVideoFrameCallback(frame);};if(v.requestVideoFrameCallback)v.requestVideoFrameCallback(frame);await v.play();}''')
                    else:await playback.goto('about:blank')
                    # Fixture jobs need bounded background fact ingestion before warm-query measurement.
                    deadline=time.monotonic()+15
                    while True:
                        state=await (await control.get(url+'/api/load_fixture/status')).json()
                        if state.get('library_facts',{}).get('ready'):break
                        if time.monotonic()>deadline:raise RuntimeError('facts not ready after fixture setup')
                        await asyncio.sleep(.25)
                    for family in ('keyword','filter'):
                        for index in range(5):run['warmups'].extend(await asyncio.gather(*(measure(client,family,index) for client in range(3))))
                    run['baseline']=await (await control.get(url+'/api/load_fixture/status')).json();started=time.monotonic()
                    for index in range(args.samples):
                        for family in ('keyword','filter'):run['samples'].extend(await asyncio.gather(*(measure(client,family,index) for client in range(3))))
                        if index%5==0:persist()
                    while time.monotonic()-started<args.minimum_seconds:await asyncio.sleep(min(1,args.minimum_seconds-(time.monotonic()-started)))
                    run['elapsed_seconds']=time.monotonic()-started;run['end']=await (await control.get(url+'/api/load_fixture/status')).json()
                    if tasks:run['playback']=await playback.evaluate('''()=>{const v=document.querySelector('video');return {frames:__qaFrames,frame_age_ms:performance.now()-__qaLastFrame,max_gap_ms:__qaMaxGap,paused:v.paused,error:v.error?.code || null,width:v.videoWidth};}''')
                    response=await control.post(url+'/api/load_fixture/stop',timeout=120000);assert response.ok;run['stopped']=await response.json()
                    factor=2 if fixture['jobs']>=30000 else 1;threshold=(1000 if tasks else 500)*factor
                    run['threshold_ms']=threshold;run['groups']={}
                    for client,width in enumerate((390,768,1440)):
                        for family in ('keyword','filter'):
                            rows=[row for row in run['samples'] if row['client']==client and row['family']==family]
                            run['groups'][str(width)+'/'+family]={**stats([row['elapsed_ms'] for row in rows]),'failures':sum(row['failure'] for row in rows),'indexing_samples':sum(bool(row.get('indexing')) for row in rows),'cases':{str(case):sum(row['case']==case for row in rows) for case in range(len(KEYWORDS) if family=='keyword' else 4)}}
                    before=run['baseline'];after=run['end']
                    run['throughput_mib_s']=(sum(row.get('bytes',0) for row in after['downloads'])-sum(row.get('bytes',0) for row in before['downloads']))/run['elapsed_seconds']/2**20
                    run['checks']={'no_errors':not any(row['failure'] for row in run['samples']+run['warmups']),
                                   'query_latency':all(group['p95_ms']<=threshold for group in run['groups'].values()),
                                   'other_owner_fraction':before['library']['other_owner_fraction']>=.1 and after['library']['other_owner_fraction']>=.1,
                                   'index_stopped':not run['stopped']['index']['running'],
                                   'throughput':not tasks or not args.reference_throughput or run['throughput_mib_s']>=.9*args.reference_throughput,
                                   'downloads_advance':not tasks or len(after['downloads'])==4 and all(row.get('errors',0)==0 and row.get('completed',0)>next((old.get('completed',0) for old in before['downloads'] if old['id']==row['id']),0) and row['exit_code'] is None for row in after['downloads']),
                                   'index_advances':not tasks or after['index']['rows']>before['index']['rows'],
                                   'playback_advances':not tasks or run['playback']['frames']>0 and run['playback']['width']==1920 and not run['playback']['paused'] and not run['playback']['error'] and run['playback']['max_gap_ms']<5000}
                    persist();print(json.dumps({'round':round_index+1,'tasks':tasks,'checks':run['checks'],'groups':run['groups']}),flush=True)
            report['passed']=not report['errors'] and all(all(run['checks'].values()) for run in report['rounds'])
        except BaseException as error:report['failure']=repr(error);report['passed']=False;raise
        finally:
            if control:
                try:await control.post(url+'/api/load_fixture/stop',timeout=120000)
                except Exception:pass
                if args.shutdown:
                    try:await control.post(url+'/api/performance_fixture/shutdown',timeout=10000)
                    except Exception:pass
            report['harness_unchanged_during_run']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()==report['harness_sha256']
            report['passed']=report.get('passed',False) and report['harness_unchanged_during_run']
            persist();await browser.close()
    assert report.get('passed'),'query benchmark has failed checks'
asyncio.run(main())

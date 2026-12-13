#!/usr/bin/env python3
"""Three real logged-in Chromium contexts against an explicitly disposable load server."""
import argparse
import hashlib
import asyncio
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import time
from urllib.parse import urlsplit
from playwright.async_api import async_playwright

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url',required=True)
parser.add_argument('--samples',type=int,default=100)
parser.add_argument('--rounds',type=int,default=3)
parser.add_argument('--minimum-seconds',type=int,default=30)
parser.add_argument('--sample-interval',type=float,default=0,help='Seconds between sample starts; spread long-run observations across the full hour')
parser.add_argument('--reference-throughput',type=float,default=0,help='Previously measured passing throughput in MiB/s; require at least 90 percent')
parser.add_argument('--pairs',default='0:2,1:2,1:4,1:8,2:2,2:4,2:8,4:2,4:4,4:8')
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--shutdown',action='store_true')
parser.add_argument('--workspace',choices=['classic','home','library'],default='classic')
args=parser.parse_args()
address=urlsplit(args.url)
if address.hostname not in ('127.0.0.1','localhost') or address.scheme!='http' or address.query or address.fragment or address.username:parser.error('use a loopback tunnel to a disposable server')
if not 5<=args.samples<=1000 or not 1<=args.rounds<=3 or not 10<=args.minimum_seconds<=3600:parser.error('invalid sample bounds')
if not 0<=args.sample_interval<=60:parser.error('invalid sample interval')
if not 0<=args.reference_throughput<=1000:parser.error('invalid reference throughput')
pairs=[tuple(map(int,pair.split(':'))) for pair in args.pairs.split(',')]
if any(tasks not in (0,1,2,4) or fragments not in (2,4,8) for tasks,fragments in pairs):parser.error('invalid task/fragment pair')
url=args.url.rstrip('/')
page_path='' if args.workspace=='classic' else '/?ui=next&space='+args.workspace
report={'schema':1,'client':{'os':platform.system(),'architecture':platform.machine()},'workspace':args.workspace,'rounds':[],
        'limitations':['Synthetic 12-second 1080p video loop','Three independent cookie contexts share one desktop Chromium process',
                        'Controlled origin is on Pi loopback with 50ms injected latency and 16Mbps per connection',
                        'Index load is real incremental FTS maintenance of synthetic subtitle rows, not external transcription',
                        'SSH tunnel, desktop Chromium only; not real Safari or a client-network bandwidth certification']}
report['client_harness_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
report['sample_interval_seconds']=args.sample_interval
report['reference_throughput_mib_s']=args.reference_throughput
args.output.parent.mkdir(parents=True,exist_ok=True)
def persist():args.output.write_text(json.dumps(report,indent=2)+'\n')
def stats(values):
    return {'n':len(values),'p50_ms':statistics.median(values),'p95_ms':sorted(values)[math.ceil(.95*len(values))-1],'max_ms':max(values)} if values else None
BEACON="""window.__qaPerformanceSamples=[];
const send=navigator.sendBeacon.bind(navigator);
navigator.sendBeacon=(url,data)=>{if(String(url)==='/api/performance/client')Promise.resolve(data?.text ? data.text() : data).then(text=>window.__qaPerformanceSamples.push(JSON.parse(text))).catch(()=>{});return send(url,data);};"""

async def main():
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True,
                                          args=['--no-sandbox','--disable-gpu','--autoplay-policy=no-user-gesture-required'])
        contexts=[];pages=[];errors=[];outgoing=[];request_ids=[];server_ids=[];http_statuses=[];server_timings=[]
        try:
            for width in (390,768,1440):
                context=await browser.new_context(viewport={'width':width,'height':844},service_workers='block');contexts.append(context)
                fixture_response=await context.request.get(url+'/api/performance_fixture/status')
                assert fixture_response.ok and (await fixture_response.json()).get('load_fixture') is True,'not a disposable load fixture'
                report['server']=await fixture_response.json()
                assert (await context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'})).ok
                page=await context.new_page();pages.append(page);await page.add_init_script(BEACON)
                ids=[];responses=set();request_ids.append(ids);server_ids.append(responses);statuses=[];http_statuses.append(statuses);timings=[];server_timings.append(timings)
                page.on('pageerror',lambda e:errors.append(str(e)))
                def sent(request,ids=ids):
                    parsed=urlsplit(request.url)
                    if parsed.hostname not in ('127.0.0.1','localhost'):outgoing.append(parsed.hostname)
                    if parsed.path=='/api/jobs':ids.append(request.headers.get('x-request-id'))
                page.on('request',sent)
                def received(response,responses=responses,statuses=statuses,timings=timings):
                    if urlsplit(response.url).path=='/api/jobs':
                        responses.add(response.headers.get('x-request-id'));statuses.append(response.status)
                        phases={}
                        for metric in response.headers.get('server-timing','').split(','):
                            name=metric.split(';')[0].strip();duration=re.search(r';dur=([0-9.]+)',metric)
                            if name in ('app','db_wait','db_execute','db_fetch','privacy','grouping','serialize') and duration:phases[name]=float(duration[1])
                        timings.append({'status':response.status,'phases_ms':phases})
                page.on('response',received)
            control=contexts[0].request
            playback=await contexts[0].new_page()
            async def navigation(i,keep=True):
                page=pages[i];request_ids[i].clear();server_ids[i].clear();http_statuses[i].clear();server_timings[i].clear();phase='navigation';started=time.perf_counter()
                try:
                    await page.goto(url+page_path,wait_until='domcontentloaded',timeout=12000)
                    phase='workspace'
                    await page.wait_for_function('!workspaceLoading && (workspaceLoaded || workspaceError)',timeout=12000)
                    phase='beacon'
                    await page.wait_for_function('window.__qaPerformanceSamples.length>0',timeout=4000)
                    samples=await page.evaluate('window.__qaPerformanceSamples')
                    sample=next((item for item in samples if item['id'] in request_ids[i]),None)
                    assert sample,'no correlated terminal beacon'
                    sample['http_statuses']=list(http_statuses[i]);sample['server_timings']=list(server_timings[i])
                    sample['client']=i;sample['server_correlated']=sample['id'] in server_ids[i]
                    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth+1'),'horizontal overflow'
                    sample['failure']=sample['outcome'] not in ('ready','empty')
                    if 'painted' not in sample:
                        sample['error_observed_ms']=(time.perf_counter()-started)*1000
                        sample['painted']=max(10000,sample['error_observed_ms'])
                    return sample
                except Exception as error:
                    return {'client':i,'failure':True,'phase':phase,'http_statuses':list(http_statuses[i]),'error_type':type(error).__name__,'painted':max(10000,(time.perf_counter()-started)*1000),'shell_ready':10000,'server_correlated':False}
            for round_index in range(args.rounds):
                order=pairs[round_index:]+pairs[:round_index]
                if round_index%2:order=list(reversed(order))
                for tasks,fragments in order:
                    scenario={'round':round_index+1,'tasks':tasks,'fragments':fragments,'samples':[],'errors':[]}
                    report['rounds'].append(scenario);persist()
                    response=await control.post(url+'/api/load_fixture/scenario',data={'tasks':tasks,'fragments':fragments,'seconds':7200,'index':tasks>0},timeout=30000)
                    assert response.ok,await response.text()
                    if tasks:
                        await playback.goto(url+f'/play/{report["server"]["playback_id"]}/0',wait_until='domcontentloaded')
                        await playback.evaluate("""async()=>{const v=document.querySelector('video');if(!v)throw Error('no actual video');v.muted=true;v.loop=true;window.__playback={waiting:0,buffered_ms:0,startup_buffered_ms:0,first_playing_at:null,last_wait:null,started:performance.now(),frames:0,last_frame_at:performance.now(),max_frame_gap_ms:0};const frame=()=>{window.__playback.frames++;window.__playback.max_frame_gap_ms=Math.max(window.__playback.max_frame_gap_ms,performance.now()-window.__playback.last_frame_at);window.__playback.last_frame_at=performance.now();v.requestVideoFrameCallback(frame);};if(v.requestVideoFrameCallback)v.requestVideoFrameCallback(frame);v.addEventListener('waiting',()=>{window.__playback.waiting++;window.__playback.last_wait ??= performance.now();});v.addEventListener('playing',()=>{const s=window.__playback;if(s.last_wait!==null){const waited=performance.now()-s.last_wait;s.buffered_ms+=waited;if(s.first_playing_at===null)s.startup_buffered_ms+=waited;s.last_wait=null;}s.first_playing_at ??= performance.now();});await v.play();}""")
                    else:await playback.goto('about:blank')
                    # Five real warmups per client and condition, excluded but retained errors.
                    for _ in range(5):
                        warm=await asyncio.gather(*(navigation(i,False) for i in range(3)))
                        scenario['errors'].extend(item for item in warm if item['failure'])
                    baseline_response=await control.get(url+'/api/load_fixture/status');baseline=await baseline_response.json()
                    started=time.perf_counter()
                    scenario['playback_observations']=[]
                    async def observe_playback():
                        observation=await playback.evaluate("""()=>{const v=document.querySelector('video'),s=window.__playback;return {...s,current_time:v.currentTime,width:v.videoWidth,height:v.videoHeight,error:v.error?.code||null,paused:v.paused,elapsed_ms:performance.now()-s.started,frame_age_ms:performance.now()-s.last_frame_at,buffered_ms:s.buffered_ms+(s.last_wait===null?0:performance.now()-s.last_wait)}}""")
                        scenario['playback_observations'].append(observation)
                        return observation
                    for sample_index in range(args.samples):
                        delay=started+sample_index*args.sample_interval-time.perf_counter()
                        if delay>0:await asyncio.sleep(delay)
                        scenario['samples'].extend(await asyncio.gather(*(navigation(i) for i in range(3))))
                        if tasks:await observe_playback()
                        if sample_index%10==0:persist()
                    while time.perf_counter()-started<args.minimum_seconds:
                        await asyncio.sleep(min(1,args.minimum_seconds-(time.perf_counter()-started)))
                    final_response=await control.get(url+'/api/load_fixture/status');final=await final_response.json()
                    elapsed=time.perf_counter()-started
                    scenario['elapsed_seconds']=elapsed;scenario['baseline']=baseline;scenario['end']=final
                    old_bytes=sum(item.get('bytes',0) for item in baseline['downloads']);new_bytes=sum(item.get('bytes',0) for item in final['downloads'])
                    scenario['download_bytes']=new_bytes-old_bytes;scenario['throughput_mib_s']=(new_bytes-old_bytes)/elapsed/2**20
                    scenario['first_cards']=stats([sample['painted'] for sample in scenario['samples']])
                    scenario['shell']=stats([sample['shell_ready'] for sample in scenario['samples']])
                    scenario['clients']={str((390,768,1440)[i]):{'first_cards':stats([sample['painted'] for sample in scenario['samples'] if sample['client']==i]),'shell':stats([sample['shell_ready'] for sample in scenario['samples'] if sample['client']==i])} for i in range(3)}
                    scenario['correlation_rate']=sum(sample['server_correlated'] for sample in scenario['samples'])/len(scenario['samples'])
                    if tasks:
                        scenario['playback']=await observe_playback()
                        scenario['playback']['buffering_ratio']=scenario['playback']['buffered_ms']/max(1,scenario['playback']['elapsed_ms'])
                        scenario['playback']['play_command_to_playing_ms']=scenario['playback']['first_playing_at']-scenario['playback']['started']
                        scenario['playback']['rebuffered_ms']=scenario['playback']['buffered_ms']-scenario['playback']['startup_buffered_ms']
                    stopped=await control.post(url+'/api/load_fixture/stop',timeout=120000);assert stopped.ok
                    scenario['stopped']=await stopped.json()
                    scenario['unexpected_failures']=sum(sample['failure'] for sample in scenario['samples'])+len(scenario['errors'])
                    scenario['passes']={'cards':all(v['first_cards']['p95_ms']<=(2000 if tasks else 1000) for v in scenario['clients'].values()),'shell':all(v['shell']['p95_ms']<=(1000 if tasks else 500) for v in scenario['clients'].values()),
                                        'no_errors':not scenario['unexpected_failures'], 'correlation':scenario['correlation_rate']>=.95,
                                        'background_advances':not tasks or len(final['downloads'])==tasks and all(item.get('completed',0)>next((old.get('completed',0) for old in baseline['downloads'] if old['id']==item['id']),0) and not item.get('errors') and item['exit_code'] is None for item in final['downloads']),
                                        'index_advances':not tasks or final['index']['rows']>baseline['index']['rows'],
                                        'index_stopped_between_scenarios':scenario['stopped']['index'].get('running') is False,
                                        'other_owner_fraction':baseline.get('library',{}).get('other_owner_fraction',0)>=.1 and final.get('library',{}).get('other_owner_fraction',0)>=.1,
                                        'throughput':not tasks or not args.reference_throughput or scenario['throughput_mib_s']>=.9*args.reference_throughput,
                                        'playback':not tasks or all(item['width']==1920 and not item['error'] and not item['paused'] and item['frames']>0 and item['frame_age_ms']<5000 and item['max_frame_gap_ms']<5000 for item in scenario['playback_observations']),
                                        'playback_buffering':not tasks or scenario['playback']['buffering_ratio']<.01}
                    persist();print(json.dumps({'round':round_index+1,'tasks':tasks,'fragments':fragments,'p95_ms':scenario['first_cards']['p95_ms'],'mib_s':scenario['throughput_mib_s'],'passes':scenario['passes']}),flush=True)
            report['summary']=[]
            for tasks,fragments in pairs:
                runs=[run for run in report['rounds'] if run['tasks']==tasks and run['fragments']==fragments]
                report['summary'].append({'tasks':tasks,'fragments':fragments,'rounds':len(runs),
                    'throughput_mib_s':statistics.median(run['throughput_mib_s'] for run in runs),
                    'worst_client_p95_ms':max(client['first_cards']['p95_ms'] for run in runs for client in run['clients'].values()),
                    'failures':sum(run['unexpected_failures'] for run in runs),'passes_all':all(all(run['passes'].values()) for run in runs)})
            eligible=[row for row in report['summary'] if row['tasks'] and row['passes_all']]
            report['best_measured_combination']=max(eligible,key=lambda row:row['throughput_mib_s']) if eligible else None
            report['client_errors']=errors;report['external_requests']=outgoing;report['browser']=browser.version
            report['passed']=not errors and not outgoing and all(all(s['passes'].values()) for s in report['rounds'])
        finally:
            if contexts:
                try:await contexts[0].request.post(url+'/api/load_fixture/stop',timeout=120000)
                except Exception:pass
                if args.shutdown:
                    try:await contexts[0].request.post(url+'/api/performance_fixture/shutdown',timeout=10000)
                    except Exception:pass
            persist();await browser.close()
    assert report.get('passed'),'load comparison has failed/unmeasured checks'

asyncio.run(main())

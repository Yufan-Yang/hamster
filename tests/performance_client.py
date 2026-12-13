#!/usr/bin/env python3
"""Warm real-client navigation against an explicitly identified disposable server."""
import argparse
import json
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url',required=True)
parser.add_argument('--samples',type=int,default=100)
parser.add_argument('--width',type=int,default=390)
parser.add_argument('--height',type=int,default=844)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--shutdown',action='store_true')
args=parser.parse_args()
address=urlsplit(args.url)
if address.hostname not in ('127.0.0.1','localhost') or address.scheme != 'http' or address.username or address.query or address.fragment:
    parser.error('use a loopback SSH tunnel to the disposable fixture')
if not 5 <= args.samples <= 1000 or not 320 <= args.width <= 1920 or not 600 <= args.height <= 1600:
    parser.error('invalid sample count or viewport')
url=args.url.rstrip('/')
def stats(values):
    return {'p50_ms':statistics.median(values),'p95_ms':sorted(values)[math.ceil(.95*len(values))-1],'max_ms':max(values)}
report={'schema':1,'client':{'os':platform.system(),'architecture':platform.machine(),'python':platform.python_version()},
        'environment':'separate browser client and isolated server over a loopback SSH tunnel',
        'viewport':{'width':args.width,'height':args.height},'samples':[],'errors':[]}
args.output.parent.mkdir(parents=True,exist_ok=True)
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True,
                               args=['--no-sandbox','--disable-gpu'])
    context=browser.new_context(viewport={'width':args.width,'height':args.height},service_workers='block')
    try:
        fixture=context.request.get(url+'/api/performance_fixture/status')
        assert fixture.ok and fixture.json().get('fixture') is True, 'target is not a disposable fixture'
        report['server']=fixture.json()
        login=context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'})
        assert login.ok and context.request.get(url+'/api/account').json().get('user') == 'performance-qa'
        health=[]
        for _ in range(20):
            started=time.perf_counter()
            response=context.request.get(url+'/api/performance_fixture/status')
            assert response.ok
            health.append((time.perf_counter()-started)*1000)
            response.dispose()
        report['http_health_roundtrip']=stats(health)
        page=context.new_page()
        outgoing, request_ids, server_ids=[],set(),set()
        page.on('pageerror',lambda error:report['errors'].append(type(error).__name__+': '+str(error)))
        def request_sent(request):
            if urlsplit(request.url).hostname not in ('127.0.0.1','localhost'):
                outgoing.append(urlsplit(request.url).hostname)
            if urlsplit(request.url).path == '/api/jobs':
                request_ids.add(request.headers.get('x-request-id'))
        def response_received(response):
            if urlsplit(response.url).path == '/api/jobs':
                server_ids.add(response.headers.get('x-request-id'))
        page.on('request',request_sent)
        page.on('response',response_received)
        # Observe the app's Blob before transmission. Some Chromium versions omit
        # sendBeacon Blob bodies from Playwright Request.post_data.
        page.add_init_script("""window.__qaPerformanceSamples=[];
          const originalSendBeacon=navigator.sendBeacon.bind(navigator);
          navigator.sendBeacon=(url,data)=>{
            if(String(url)==='/api/performance/client') {
              Promise.resolve(data && typeof data.text==='function' ? data.text() : data)
                .then(text=>window.__qaPerformanceSamples.push(JSON.parse(text))).catch(()=>{});
            }
            return originalSendBeacon(url,data);
          };""")
        for i in range(args.samples+5):
            request_ids.clear();server_ids.clear()
            page.goto(url,wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=15000)
            deadline=time.monotonic()+5
            beacons=page.evaluate('window.__qaPerformanceSamples || []')
            while not any(item.get('id') in request_ids for item in beacons) and time.monotonic()<deadline:
                page.wait_for_timeout(20)
                beacons=page.evaluate('window.__qaPerformanceSamples || []')
            sample=next((item for item in reversed(beacons) if item.get('id') in request_ids),None)
            assert sample and sample['outcome']=='ready', 'navigation missing a ready beacon'
            sample['server_correlated']=sample['id'] in server_ids
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1'), 'horizontal overflow'
            if i>=5:
                report['samples'].append(sample)
            if i==5:
                image=args.output.with_suffix('.normal.png')
                page.screenshot(path=str(image))
                report['screenshot']=str(image)
        assert not outgoing, 'unexpected non-local page requests'
        assert not report['errors'], report['errors']
        report['first_cards']=stats([sample['painted'] for sample in report['samples']])
        report['shell']=stats([sample['shell_ready'] for sample in report['samples']])
        report['correlation_rate']=sum(sample['server_correlated'] for sample in report['samples'])/args.samples
        report['browser']={'engine':'chromium','version':browser.version,'cache':'enabled, five warmups, no Playwright routes'}
        report['passes']={'first_cards_idle':report['first_cards']['p95_ms']<=1000,
                          'shell_idle':report['shell']['p95_ms']<=500,'correlation':report['correlation_rate']>=.95}
    finally:
        args.output.write_text(json.dumps(report,indent=2))
        if args.shutdown and report.get('server',{}).get('fixture') is True:
            context.request.post(url+'/api/performance_fixture/shutdown')
        browser.close()
print(json.dumps({key:report.get(key) for key in ('first_cards','shell','correlation_rate','passes')},indent=2))

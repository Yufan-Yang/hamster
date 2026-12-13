#!/usr/bin/env python3
"""Actual browser/DOM progress sampling on a disposable, normally logged-in account."""
import argparse
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--samples',type=int,default=20)
parser.add_argument('--offline-seconds',type=int,default=30)
parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
if not 5<=args.samples<=1000:parser.error('samples must be 5..1000')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
report={'kind':'C progress browser, isolated synthetic fixture','samples_ms':[],'errors':[],
        'limitations':['No concurrent downloads/playback/indexing','Not a real Safari run']}
report['source_sha256']={name:hashlib.sha256((Path(__file__).resolve().parents[1]/name).read_bytes()).hexdigest() for name in ('index.html','static/job_progress.js','shiguang/job_stream.py','shiguang/core.py','shiguang/web.py')}
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='shiguang-progress-browser-') as temp:
    core,fixture=prepare(temp,300,1000)
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            context=browser.new_context(viewport={'width':390,'height':844},service_workers='block')
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=context.new_page();requests=[]
            page.on('pageerror',lambda e:report['errors'].append(str(e)))
            page.on('request',lambda r:requests.append(urlsplit(r.url).path))
            page.goto(url,wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading')
            jid=page.evaluate('state.jobs.find(j=>j.page_item)?.id || state.jobs[0].id')
            core.q("UPDATE jobs SET status='downloading',stage='downloading video',progress=0 WHERE id=?",(jid,))
            page.wait_for_function('(id)=>!!document.querySelector(`[data-job="${id}"] .state`)',arg=jid)
            page.wait_for_function('!workspaceLoading && !jobChanges.layoutTimer && !jobChanges.flight')
            page.evaluate("document.querySelector('.search input').focus()")
            # Keep an actual node reference: progress should retain it and the input focus.
            page.evaluate('(id)=>window.__qaCard=document.querySelector(`[data-job="${id}"]`)',jid)
            before=requests.count('/api/jobs');sampling_started=time.perf_counter()
            for sample in range(args.samples):
                value=10+sample%80
                started=time.perf_counter()
                core.q('UPDATE jobs SET progress=?,speed=? WHERE id=?',(value,'1 MB/s',jid))
                page.wait_for_function('([id,value])=>document.querySelector(`[data-job="${id}"] .state`)?.textContent.includes(value+"%")',arg=[jid,value],timeout=6000)
                report['samples_ms'].append((time.perf_counter()-started)*1000)
            report['sampling_seconds']=time.perf_counter()-sampling_started
            report['progress_list_refreshes']=requests.count('/api/jobs')-before
            assert report['progress_list_refreshes']==0
            assert page.evaluate('(id)=>window.__qaCard===document.querySelector(`[data-job="${id}"]`)',jid)
            assert page.evaluate('document.activeElement===document.querySelector(".search input")')
            context.set_offline(True)
            core.q('UPDATE jobs SET progress=97 WHERE id=?',(jid,))
            page.wait_for_timeout(args.offline_seconds*1000)
            report['offline_seconds']=args.offline_seconds
            started=time.perf_counter();context.set_offline(False)
            page.wait_for_function('(id)=>document.querySelector(`[data-job="${id}"] .state`)?.textContent.includes("97%")',arg=jid,timeout=5000)
            report['reconnect_ms']=(time.perf_counter()-started)*1000
            core.q("UPDATE jobs SET status='failed',retry_at=NULL,error='Synthetic source unavailable' WHERE id=?",(jid,))
            page.wait_for_function('(id)=>!!document.querySelector(`[data-job="${id}"] .badge.bad`) && !document.querySelector(`[data-job="${id}"] .state`)',arg=jid,timeout=6000)
            report['terminal_overlay_replaced']=True
            assert not report['errors'],report['errors']
            report['p50_ms']=statistics.median(report['samples_ms'])
            report['p95_ms']=sorted(report['samples_ms'])[math.ceil(.95*len(report['samples_ms']))-1]
            report['max_ms']=max(report['samples_ms'])
            report['passed']=report['p95_ms']<=2000 and report['reconnect_ms']<=5000
            browser.close()
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close();core.DB.close()
        args.output.write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps({k:v for k,v in report.items() if k not in ('samples_ms','limitations')}))
assert report.get('passed'),report

#!/usr/bin/env python3
"""Actual transfer UI: partial batches, lost responses, failed-only retry and focus."""
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
report={'scope':'D transfer UI, synthetic isolated account; desktop Chromium','widths':[],'errors':[]}
report['source_sha256']={name:hashlib.sha256((Path(__file__).resolve().parents[1]/name).read_bytes()).hexdigest() for name in ('index.html','static/transfers.js','static/transfers.css','shiguang/transfers.py','shiguang/pipeline.py')}
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='shiguang-transfer-browser-') as temp:
    core,_=prepare(temp,300,1000)
    ids=[]
    for i in range(10):
        core.q("INSERT INTO jobs(owner,url,title,status,error,created,updated) VALUES(?,?,?,?,?,?,?)",('user:performance-qa',f'https://example.test/batch/{i}',f'Transfer {i}','failed' if i<8 else 'done','HTTP 503 /a.m3u8?auth_key=SECRET_TEST',time.time(),i+1))
        ids.append(core.q('SELECT MAX(id) id FROM jobs',one=True)['id'])
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            context=browser.new_context(viewport={'width':390,'height':844},service_workers='block')
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=context.new_page();transfer_requests=[];page.on('request',lambda request:transfer_requests.append(request.url) if '/api/transfers' in request.url else None);page.on('pageerror',lambda e:report['errors'].append(str(e)))
            page.goto(url,wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            if not page.locator('#headerActions').is_visible():page.locator('#libraryTools summary').click()
            page.get_by_role('button',name='传输',exact=True).click();page.wait_for_function('transferView?.items.length>0 && !transferView.flight')
            assert 'SECRET_TEST' not in page.locator('#transferSheet').inner_text()
            # Select the ten known test tasks, including two no longer retryable.
            for jid in ids:page.locator(f'[data-transfer="{jid}"] input').check()
            committed=[]
            def lose_response(route):
                response=route.fetch();committed.append(response.status);route.abort()
            page.route('**/api/transfers/action',lose_response)
            page.get_by_role('button',name='重试所选',exact=True).click()
            page.get_by_role('button',name='重新查询操作结果',exact=True).wait_for()
            page.wait_for_function('transferView && !transferView.busy && !transferView.flight')
            assert committed==[200]
            before={jid:core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated'] for jid in ids[:8]}
            page.unroute('**/api/transfers/action',lose_response)
            page.get_by_role('button',name='重新查询操作结果',exact=True).click()
            page.wait_for_function('transferView?.results.length===10 && !transferView.busy && !transferView.flight')
            assert page.locator('[data-transfer-result]').inner_text().startswith('成功 8 项，失败 2 项')
            for jid in ids[:8]:assert core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated']==before[jid]
            for jid in ids[-2:]:core.q("UPDATE jobs SET status='failed',updated=updated+100 WHERE id=?",(jid,))
            page.get_by_role('button',name='仅重试失败项',exact=True).click()
            page.wait_for_function('transferView?.results.length===2 && transferView.results.every(item=>item.ok) && !transferView.busy && !transferView.flight')
            for jid in ids[:8]:assert core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated']==before[jid]
            report['lost_response_receipt_replay']=True;report['batch_8_success_2_failure']=True;report['retry_failed_only']=True
            jid=ids[-1];core.q("UPDATE jobs SET status='downloading',progress=20 WHERE id=?",(jid,))
            page.wait_for_function('(id)=>document.querySelector(`[data-transfer="${id}"] progress`)?.value===20',arg=jid)
            page.locator(f'[data-transfer="{jid}"] input').focus();page.evaluate('(id)=>window.__qaTransfer=document.querySelector(`[data-transfer="${id}"] input`)',jid)
            core.q('UPDATE jobs SET progress=42 WHERE id=?',(jid,))
            page.wait_for_function('(id)=>document.querySelector(`[data-transfer="${id}"] progress`)?.value===42',arg=jid)
            assert page.evaluate('document.activeElement===window.__qaTransfer && window.__qaTransfer.isConnected')
            report['progress_retains_input_focus']=True
            for width in (360,390,768,1440):
                page.set_viewport_size({'width':width,'height':844});page.wait_for_timeout(100)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
                assert page.locator('#transferSheet .sheet').evaluate('(node)=>node.scrollWidth<=node.clientWidth+1')
                assert page.locator('[data-transfer-close]').evaluate('(node)=>{const r=node.getBoundingClientRect();return r.top>=0 && r.bottom<=innerHeight}'),'close button occluded'
                assert page.locator('#transferSheet button:visible').evaluate_all('(nodes)=>nodes.every(node=>node.scrollWidth<=node.clientWidth+1)'), 'button label clipped'
                small=page.locator('#transferSheet button:visible').evaluate_all('(nodes)=>nodes.filter(node=>node.getBoundingClientRect().height<43.9).map(node=>node.textContent)')
                assert not small,small
                screenshot=args.output.with_name(args.output.stem+f'-{width}.png');page.screenshot(path=str(screenshot));report['widths'].append({'width':width,'overflow':False,'buttons_at_least_44px':True,'screenshot':str(screenshot)})
            page.keyboard.press('Escape');page.wait_for_function('document.getElementById("transferSheet").hidden')
            page.wait_for_function('document.activeElement?.textContent==="传输"')
            report['escape_restores_focus']=True
            if not page.locator('#headerActions').is_visible():page.locator('#libraryTools summary').click()
            page.get_by_role('button',name='传输',exact=True).click();page.wait_for_function('transferView && !transferView.flight')
            page.evaluate('window.__qaGrid=document.querySelector("#grid").firstElementChild')
            page.go_back();page.wait_for_function('document.getElementById("transferSheet").hidden')
            assert page.evaluate('window.__qaGrid===document.querySelector("#grid").firstElementChild')
            report['back_closes_sheet_preserves_library']=True
            count=len(transfer_requests);page.wait_for_timeout(2400);assert len(transfer_requests)==count
            report['closed_sheet_stops_polling']=True
            assert not report['errors'],report['errors'];report['passed']=True;browser.close()
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close();core.DB.close();args.output.write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps(report))

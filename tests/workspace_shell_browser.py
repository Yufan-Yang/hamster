#!/usr/bin/env python3
"""Render and operate the opt-in home/navigation against an isolated normal login."""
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
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--index-source',type=Path,default=Path('index.html'));args=parser.parse_args()
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
report={'scope':'D home/navigation prototype, normal synthetic account, desktop Chromium','errors':[],'widths':[]}
args.output.parent.mkdir(parents=True,exist_ok=True)
report['source_sha256']={name:hashlib.sha256((Path(__file__).resolve().parents[1]/name).read_bytes()).hexdigest() for name in ('index.html','static/workspace_shell.js','static/workspace_shell.css','shiguang/collections.py')}
report['index_source']=str(args.index_source)
report['source_sha256']['index.html']=hashlib.sha256(args.index_source.read_bytes()).hexdigest()
with tempfile.TemporaryDirectory(prefix='shiguang-shell-browser-') as temp:
    core,_=prepare(temp,600,1000)
    from flask import Response
    core.app.view_functions['index']=lambda:Response(args.index_source.read_bytes(),mimetype='text/html')
    core.q("INSERT INTO personal_collections(owner,name,private,watch_later) VALUES('user:performance-qa','My visible collection',0,0)")
    collection=core.q('SELECT MAX(id) id FROM personal_collections',one=True)['id']
    job=core.q("SELECT id FROM jobs WHERE owner='user:performance-qa' ORDER BY id DESC LIMIT 1",one=True)['id']
    core.q('INSERT INTO personal_collection_items(collection_id,job_id,position) VALUES(?,?,0)',(collection,job))
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            context=browser.new_context(viewport={'width':1440,'height':1000},service_workers='block')
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=context.new_page();page.on('pageerror',lambda error:report['errors'].append(str(error)))
            page.goto(url,wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            assert not page.evaluate('workspaceShell.enabled')
            page.get_by_role('button',name='试用新版首页',exact=True).click()
            page.wait_for_function('document.body.classList.contains("shell-home")')
            assert page.locator('#shellSidebar').is_visible()
            page.locator('#shellCollections').scroll_into_view_if_needed()
            page.get_by_role('button',name='My visible collection 1 项',exact=True).wait_for(timeout=8000)
            page.get_by_role('button',name='My visible collection 1 项',exact=True).click()
            page.wait_for_function(f'personalCollections?.active==={collection} && !personalCollections.busy')
            page.keyboard.press('Escape');page.wait_for_timeout(250)
            report['collection_opens_selected_list']=True
            # Home section preferences and order survive a normal reload.
            page.locator('#shellSettings summary').click()
            page.locator('[data-shell-pref="continue"]').uncheck()
            page.locator('[data-shell-pref="collections:up"]').click()
            assert page.evaluate('workspaceShell.prefs.order.indexOf("collections")<workspaceShell.prefs.order.indexOf("recent")')
            blocked=[]
            page.route('**/api/collections?limit=12&nonempty=1',lambda route:blocked.append(route))
            page.reload(wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            assert page.locator('#grid').is_visible(),'pending summaries must not block the library'
            page.wait_for_function('workspaceShell.collectionScope!==null')
            page.get_by_text('合集读取超时，片库仍可使用',exact=True).wait_for(timeout=12000)
            assert blocked and page.locator('#grid').is_visible()
            page.unroute('**/api/collections?limit=12&nonempty=1')
            page.get_by_role('button',name='重新加载',exact=True).click()
            page.get_by_role('button',name='My visible collection 1 项',exact=True).wait_for()
            report['collection_10s_timeout_does_not_block_library']=True
            assert page.evaluate('workspaceShell.prefs.hidden.includes("continue")')
            assert page.evaluate('workspaceShell.prefs.order.indexOf("collections")<workspaceShell.prefs.order.indexOf("recent")')
            report['section_preferences_persist']=True
            page.locator('#shellSidebar').get_by_role('button',name='片库',exact=True).click()
            page.wait_for_function('!document.body.classList.contains("shell-home")')
            assert page.locator('#grid').is_visible()
            assert page.evaluate('document.getElementById("grid").parentElement===document.querySelector("main")')
            # Load five cursor pages, use a real keyboard play button, then return.
            for _ in range(4):
                page.locator('#more').click();page.wait_for_function('!workspaceLoading')
            page.evaluate('window.__qaLoadedIds=state.jobs.filter(job=>job.page_item).map(job=>job.id)')
            if not page.locator('#grid > .card .card-open').count():
                page.locator('#grid > details.series > summary').last.click()
                page.locator('#grid > details.series[open] .card-open').last.wait_for()
            button=page.locator('#grid .card-open').last
            button.scroll_into_view_if_needed();button.focus();before=page.evaluate('scrollY')
            button.press('Enter');page.wait_for_function('!document.getElementById("watch").hidden')
            page.keyboard.press('Escape');page.wait_for_function('document.getElementById("watch").hidden')
            assert abs(page.evaluate('scrollY')-before)<100
            assert page.evaluate('document.activeElement?.classList.contains("card-open")')
            assert page.evaluate('JSON.stringify(window.__qaLoadedIds)===JSON.stringify(state.jobs.filter(job=>job.page_item).map(job=>job.id))')
            report['five_page_keyboard_return_preserves_cards_focus_scroll']=True
            page.locator('#shellSidebar').get_by_role('button',name='首页',exact=True).click()
            assert page.locator('#shellHome').is_visible()
            assert page.evaluate('document.querySelectorAll("#grid").length===1')
            for width in (360,390,768,1440):
                page.set_viewport_size({'width':width,'height':900});page.wait_for_timeout(100)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1'),'page overflow'
                if width==390:
                    page.locator('#shellBottom').get_by_role('button',name='我的',exact=True).click()
                    page.locator('[data-shell-pin="live"]').click()
                    assert page.evaluate('workspaceShell.prefs.pins.includes("live")')
                    assert page.evaluate('document.activeElement?.dataset.shellPin==="live"')
                    page.go_back();page.wait_for_function('document.getElementById("shellMenu").hidden')
                    report['mobile_pin_and_back']=True
                if width<960:
                    assert page.locator('#shellBottom').is_visible()
                    assert not page.locator('#shellSidebar').is_visible()
                    buttons=page.locator('#shellBottom button')
                else:buttons=page.locator('#shellSidebar button')
                assert buttons.evaluate_all('(nodes)=>nodes.every(node=>node.getBoundingClientRect().height>=43.9)')
                image=args.output.with_name(args.output.stem+f'-{width}.png');page.screenshot(path=str(image));report['widths'].append({'width':width,'screenshot':str(image),'overflow':False})
            assert not page.locator('#shellBottom').get_by_role('button',name='文件',exact=True).count()
            report['files_hidden_until_ready']=True
            page.set_viewport_size({'width':1440,'height':1000});page.locator('#shellSidebar').get_by_role('button',name='切回原版',exact=True).click()
            assert not page.evaluate('document.body.classList.contains("workspace-next")')
            assert page.locator('#workspaceNav').is_visible() and page.locator('#grid').is_visible()
            report['classic_switch_preserves_library']=True
            # Real account transition: no old names or preferences survive in the home cache.
            assert context.request.post(url+'/api/register',data={'name':'secondary-qa','password':'disposable-qa-password'}).ok
            page.evaluate('refresh()');page.wait_for_function('storageOwner==="user:secondary-qa" && !workspaceLoading')
            assert page.evaluate('workspaceShell.collections.length===0 && workspaceShell.prefs.hidden.length===0')
            assert not page.locator('#shellCollectionsList').inner_text()
            assert page.evaluate('state.jobs.length===0')
            report['account_switch_clears_home_content_and_preferences']=True
            assert not report['errors'],report['errors'];report['passed']=True;browser.close()
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close();core.DB.close();args.output.write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps(report))

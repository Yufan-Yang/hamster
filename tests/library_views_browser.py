#!/usr/bin/env python3
"""Operate real shared-query views against synthetic data and normal login."""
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

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--candidate-dir',type=Path,help='Optional candidate HTML/static overrides; backend remains this local test app')
args=parser.parse_args()
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
report={'scope':'E functional UI, 800 synthetic jobs/1000 segments, desktop Chromium; not 30k or Safari/performance acceptance','errors':[],'checks':{},'widths':[]}
source_files={name:(args.candidate_dir/name if args.candidate_dir and (args.candidate_dir/name).exists() and (name=='index.html' or name.startswith('static/')) else Path(name)) for name in ('index.html','static/library_views.js','static/library_views.css','static/main_search.js','static/saved_search.js','shiguang/library_query.py','shiguang/library_facts.py')}
report['source_sha256']={name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in source_files.items()}
report['candidate_frontend_dir']=str(args.candidate_dir) if args.candidate_dir else None
report['test_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='shiguang-library-views-') as folder:
    core,fixture=prepare(folder,800,1000)
    if args.candidate_dir:
        from flask import Response
        import mimetypes
        original_static=core.app.view_functions['static_file']
        core.app.view_functions['index']=lambda:Response(source_files['index.html'].read_bytes(),mimetype='text/html')
        def candidate_static(name):
            key='static/'+name
            if key in source_files:return Response(source_files[key].read_bytes(),mimetype=mimetypes.guess_type(name)[0])
            return original_static(name)
        core.app.view_functions['static_file']=candidate_static
    from shiguang import library_facts
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    stop=threading.Event();facts_thread=library_facts.start_background(stop)
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            context=browser.new_context(viewport={'width':1440,'height':1000},service_workers='block')
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=context.new_page();page.on('pageerror',lambda error:report['errors'].append(str(error)))
            page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            entry=page.get_by_role('button',name='筛选与视图',exact=True);entry.click()
            page.wait_for_function('libraryQueryView.total!==null && !libraryQueryView.flight')
            assert page.evaluate('libraryQueryView.total')==720
            assert page.locator('#grid > *').count()==0,'ordinary cards should not duplicate virtualized cards'
            report['checks']['explicit_entry_and_scoped_count']=True
            # Scroll through twenty pages; keep at most eight pages in the DOM.
            for _ in range(35):
                count=page.evaluate('libraryQueryView.pages.length')
                if count>=20:break
                page.locator('[data-lq-more]').scroll_into_view_if_needed()
                try:page.wait_for_function(f'libraryQueryView.pages.length>{count} && !libraryQueryView.flight',timeout=15000)
                except BaseException:
                    report['pagination_failure']=page.evaluate('({pages:libraryQueryView.pages.length,start:libraryQueryView.windowStart,error:libraryQueryView.error,pending:libraryQueryView.pending,flight:!!libraryQueryView.flight,next:!!libraryQueryView.pages.at(-1)?.next,y:scrollY,button:document.querySelector("[data-lq-more]").getBoundingClientRect().toJSON()})')
                    page.screenshot(path=str(args.output.with_name(args.output.stem+'-failed.png')))
                    raise
                assert page.locator('[data-lq-id]').count()<=240
                assert page.evaluate('document.querySelectorAll(".card,.lq-card").length<=300')
            assert page.evaluate('libraryQueryView.pages.length>=20')
            report['checks']['twenty_pages_bounded_dom']=True
            comparison=page.evaluate('({count:libraryQueryView.pages.length,ids:[...libraryQueryView.cache.entries()].sort((a,b)=>a[0]-b[0]).flatMap(([key,page])=>page.items.map(item=>item.id))})')
            ids=comparison['ids'];rendered=None
            page.evaluate('window.scrollTo(0,0)')
            for view in ('landscape','table','poster'):
                page.locator('[data-lq-view="'+view+'"]').click()
                page.wait_for_function('libraryQueryView.windowStart===0')
                actual=page.evaluate('(count)=>[...libraryQueryView.cache.entries()].filter(([key])=>key<count).sort((a,b)=>a[0]-b[0]).flatMap(([key,page])=>page.items.map(item=>item.id))',comparison['count'])
                assert actual==ids,'same page interval must keep exactly the same IDs and order'
                visible=page.locator('[data-lq-id]').evaluate_all('(nodes)=>nodes.map(node=>Number(node.dataset.lqId))')
                if rendered is None:rendered=visible
                else:assert visible==rendered,'rendered views must use the same window and item order'
            report['view_comparison_page_count']=comparison['count']
            report['checks']['three_views_identical_result_order']=True
            # Return to the fifth page, open its existing detail/player route.
            page.evaluate('window.scrollTo(0,scrollY+document.getElementById("libraryQueryResults").getBoundingClientRect().top+4*libraryQueryView.unitHeight+20)')
            page.wait_for_function('libraryQueryView.windowStart<=4 && libraryQueryView.windowStart+8>4')
            button=page.locator('[data-lq-page="4"] .lq-cover-open').first;button.scroll_into_view_if_needed();button.focus()
            position=page.evaluate('scrollY');button.press('Enter');page.wait_for_function('!document.getElementById("watch").hidden')
            page.keyboard.press('Escape');page.wait_for_function('document.getElementById("watch").hidden')
            assert abs(page.evaluate('scrollY')-position)<100
            assert page.evaluate('document.activeElement?.classList.contains("lq-cover-open")')
            report['checks']['fifth_page_keyboard_detail_return']=True
            # Paused incremental indexing must leave existing authorized cards usable.
            stop.set();facts_thread.join(5);assert not facts_thread.is_alive()
            now=time.time();core.q("INSERT INTO jobs(owner,url,title,status,analysis,created,updated) VALUES('user:performance-qa','https://example.test/pending-transfer','Pending transfer','queued','{}',?,?)",(now,now))
            page.evaluate('reloadLibraryQuery()');page.wait_for_function('!libraryQueryView.flight && libraryQueryView.indexing && libraryQueryView.total!==null')
            assert page.evaluate('!libraryQueryView.error && !libraryQueryView.snapshot && document.querySelectorAll("[data-lq-id]").length>0')
            assert page.get_by_role('button',name='批量选择',exact=True).is_disabled()
            page.locator('[data-lq-id] .lq-cover-open').first.click();page.wait_for_function('!document.getElementById("watch").hidden');page.keyboard.press('Escape');page.wait_for_function('document.getElementById("watch").hidden')
            stop=threading.Event();facts_thread=library_facts.start_background(stop)
            page.wait_for_function('!libraryQueryView.flight && !libraryQueryView.indexing && !!libraryQueryView.snapshot',timeout=10000)
            assert not page.get_by_role('button',name='批量选择',exact=True).is_disabled()
            report['checks']['incremental_index_keeps_existing_cards_and_recovers_complete_scope']=True
            # Combine real controls with the same keyword state used by header search.
            page.evaluate('window.scrollTo(0,0)');page.locator('.lq-filter-details summary').click()
            page.locator('[data-lq-form] [name="author"]').fill('Author 7')
            page.locator('[data-lq-form] [name="subtitles"]').select_option('true')
            page.get_by_role('button',name='应用筛选',exact=True).click();page.wait_for_function('!libraryQueryView.flight && libraryQueryView.total!==null')
            page.locator('#search').fill('Standalone');page.locator('#mainSearchGo').click()
            page.wait_for_function('libraryQueryView.rule.filters.text==="Standalone" && !libraryQueryView.flight')
            assert page.evaluate('libraryQueryView.cache.get(0).items.every(item=>item.title.includes("Standalone") && item.author.toLowerCase()==="author 7" && item.subtitles)')
            page.get_by_role('button',name='移除作者条件',exact=True).click();page.wait_for_function('!libraryQueryView.flight && !libraryQueryView.rule.filters.author')
            report['checks']['header_keyword_and_combinations_and_single_removal']=True
            # Save a real rule, reload the browser, then restore it from the old manager.
            page.get_by_role('button',name='保存为智能合集',exact=True).click();page.locator('[data-lq-name]').fill('Browser smart collection')
            page.get_by_role('button',name='保存合集',exact=True).click();page.wait_for_function('libraryQueryView.collection?.name==="Browser smart collection"')
            saved_id=page.evaluate('libraryQueryView.collection.id')
            page.evaluate('setLibraryQueryView("table")');page.reload(wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && activeLibraryQuery() && libraryQueryView.total!==null && !libraryQueryView.flight')
            assert page.evaluate('libraryQueryView.view==="table" && libraryQueryView.rule.filters.text==="Standalone"')
            page.locator('#searchExtras summary').click()
            page.get_by_role('button',name='常用搜索',exact=True).click();page.get_by_role('button',name='Browser smart collection',exact=True).click()
            page.wait_for_function(f'libraryQueryView.collection?.id==={saved_id} && document.getElementById("savedSearchSheet").hidden')
            report['checks']['smart_save_reload_and_restore_and_view_preference']=True
            # Restore a former rule as a recipe, then observe live matching membership.
            if not page.locator('.lq-filter-details').evaluate('(node)=>node.open'):page.locator('.lq-filter-details summary').click()
            page.get_by_role('button',name='最近 30 天未看的字幕视频',exact=True).click();page.wait_for_function('!libraryQueryView.flight && libraryQueryView.total!==null')
            page.get_by_role('button',name='保存为智能合集',exact=True).click()
            page.locator('[data-lq-name]').fill('Live recent unseen subtitles')
            page.get_by_role('button',name='保存合集',exact=True).click()
            page.wait_for_function('libraryQueryView.collection?.name==="Live recent unseen subtitles" && !libraryQueryView.flight && libraryQueryView.total!==null')
            baseline=page.evaluate('libraryQueryView.total')
            started=time.monotonic()
            now=time.time();core.q("INSERT INTO jobs(owner,url,title,status,analysis,created,updated) VALUES('user:performance-qa','https://example.test/live-match','LIVE SMART MATCH','done',?,?,?)",(json.dumps({'title':'LIVE SMART MATCH','library':'Videos'}),now,now))
            ident=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
            core.q("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,0,'New subtitle')",(ident,))
            def membership(present,started):
                page.wait_for_function("""({ident,total,present})=>{
                    const v=libraryQueryView,items=v.cache.get(0)?.items;
                    return !v.flight && !v.error && v.total===total && Array.isArray(items)
                        && items.some(item=>item.id===ident)===present
                        && !!document.querySelector('[data-lq-id="'+ident+'"]')===present;
                }""",arg=dict(ident=ident,total=baseline+int(present),present=present),timeout=10000)
                elapsed=time.monotonic()-started
                assert elapsed<=10,elapsed
                return elapsed
            appeared=membership(True,started)
            started=time.monotonic()
            core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:performance-qa',?,10,10,1,?)",(ident,time.time()))
            removed=membership(False,started)
            report['checks']['smart_live_appearance_and_completion_seconds']={'appeared':appeared,'removed':removed,'baseline':baseline,'checked_dom_and_count':True}
            page.evaluate('window.scrollTo(0,0)')
            page.locator('.lq-filter-details').evaluate('(node)=>node.open=false')
            for width in (360,390,768,1440):
                page.set_viewport_size({'width':width,'height':900})
                for view in ('poster','landscape','table'):
                    page.evaluate('(view)=>setLibraryQueryView(view)',view);page.wait_for_timeout(80)
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1'),(width,view,'page overflow')
                    assert page.evaluate('[...document.querySelectorAll("[data-lq-body] button")].filter(button=>button.getClientRects().length).every(button=>button.getBoundingClientRect().height>=44)'),(width,view,'touch target')
                    if width in (360,390) and view=='table':
                        page.screenshot(path=str(args.output.with_name(args.output.stem+'-table-'+str(width)+'.png')))
                        report.setdefault('geometry',{})[width]=page.evaluate("""()=>Object.fromEntries(
                            ['.lq-toolbar','.lq-filter-details','.lq-context','#libraryQueryResults','[data-lq-id] button','#shellBottom'].map(q=>{
                            const r=document.querySelector(q)?.getBoundingClientRect();return [q,r && [r.x,r.y,r.width,r.height]]}))""")
                    assert page.evaluate('(()=>{const b=document.querySelector("[data-lq-id] button");if(!b)return false;const r=b.getBoundingClientRect(),top=document.querySelector(".topbar").getBoundingClientRect().bottom,bottom=innerHeight;return Math.min(bottom,r.bottom)-Math.max(top,r.top)>=44;})()'),(width,view,'first card must have a clickable area in the first screen')
                    report['widths'].append({'width':width,'view':view,'no_page_overflow':True,'buttons_44px':True,'first_card_clickable':True})
                if width in (390,1440):page.screenshot(path=str(args.output.with_name(args.output.stem+'-'+str(width)+'.png')))
            # Former searches still restore through their original path, then
            # ordinary keywords can enter the shared views without losing scope.
            legacy=context.request.post(url+'/api/searches',data={'name':'Legacy browser query','q':'Standalone','mode':'exact'})
            assert legacy.ok
            page.locator('#searchExtras summary').click()
            page.get_by_role('button',name='常用搜索',exact=True).click();page.get_by_role('button',name='Legacy browser query',exact=True).click()
            page.wait_for_function('!activeLibraryQuery() && query==="Standalone" && !workspaceLoading')
            classic=page.evaluate('state.jobs.slice(0,30).map(item=>item.id)')
            page.get_by_role('button',name='筛选与视图',exact=True).click();page.wait_for_function('activeLibraryQuery() && !libraryQueryView.flight && !!libraryQueryView.cache.get(0)')
            assert page.evaluate('libraryQueryView.rule.filters.text==="Standalone"')
            assert page.evaluate('libraryQueryView.cache.get(0).items.map(item=>item.id)')==classic
            report['checks']['legacy_search_restore_and_plain_keyword_view_parity']=True
            # Lock clears conditions, drafts, result nodes and late requests synchronously.
            page.locator('.lq-filter-details summary').click()
            page.locator('[data-lq-form] [name="author"]').fill('PRIVATE DRAFT')
            page.evaluate('resetPrivateViews()')
            assert page.evaluate('libraryQueryView.cache.size===0 && document.querySelectorAll("[data-lq-id]").length===0')
            assert page.locator('[data-lq-form] [name="author"]').input_value()==''
            assert not report['errors'],report['errors']
            report['checks']['privacy_reset_clears_rows_and_drafts']=True
            report['passed']=True;browser.close()
    except BaseException as error:
        report['passed']=False;report['failure']=repr(error)
        raise
    finally:
        stop.set();facts_thread.join(5);server.shutdown();thread.join(5)
        report['sources_unchanged_during_run']=all(hashlib.sha256(path.read_bytes()).hexdigest()==report['source_sha256'][name] for name,path in source_files.items())
        report['passed']=report.get('passed',False) and report['sources_unchanged_during_run']
        args.output.write_text(json.dumps(report,indent=2)+'\n')
assert report.get('passed'),'browser validation failed or sources changed'

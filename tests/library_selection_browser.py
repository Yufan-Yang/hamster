#!/usr/bin/env python3
"""Real cross-page selection, review, changed snapshots and lost-receipt retry."""
import argparse,hashlib,json,logging,os,shutil,sys,tempfile,threading,time
from pathlib import Path
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--candidate-dir',type=Path);args=parser.parse_args()
names=['index.html','static/library_views.js','static/library_views.css','static/library_selection.js','shiguang/library_query.py','shiguang/library_selection.py']
files={name:args.candidate_dir/name if args.candidate_dir and (args.candidate_dir/name).exists() and (name=='index.html' or name.startswith('static/')) else Path(name) for name in names}
def hashes():return {name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in files.items()}
report={'scope':'300 synthetic jobs, normal QA login, local Chromium; no 30k/Pi/Safari or production actions','source_sha256':hashes(),'test_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'checks':{},'errors':[]}
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='library-selection-browser-') as folder:
    core,_=prepare(folder,300,1000)
    from shiguang import library_facts
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    stop=threading.Event();facts=library_facts.start_background(stop)
    if args.candidate_dir:
        from flask import Response
        import mimetypes
        original_static=core.app.view_functions['static_file']
        core.app.view_functions['index']=lambda:Response(files['index.html'].read_bytes(),mimetype='text/html')
        def candidate_static(name):
            path=args.candidate_dir/'static'/name
            if path.is_file():return Response(path.read_bytes(),mimetype=mimetypes.guess_type(name)[0])
            return original_static(name)
        core.app.view_functions['static_file']=candidate_static
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url=f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            ctx=browser.new_context(service_workers='block',viewport={'width':1440,'height':1000})
            assert ctx.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            target=ctx.request.post(url+'/api/collections',data={'name':'Browser destination'}).json()['item']['id']
            with core.db_lock:
                core.DB.executemany('INSERT INTO personal_collections(owner,name,private) VALUES(?,?,0)',(('user:performance-qa','Extra QA collection '+str(i)) for i in range(110)));core.DB.commit()
            page=ctx.new_page();page.on('pageerror',lambda error:report['errors'].append(str(error)))
            page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            page.get_by_role('button',name='筛选与视图',exact=True).click();page.wait_for_function('libraryQueryView.total!==null && !libraryQueryView.flight')
            total=page.evaluate('libraryQueryView.total');assert total==270
            page.get_by_role('button',name='批量选择',exact=True).click();page.wait_for_function('libraryQueryView.selection.targets.length>0 && !libraryQueryView.selection.controller')
            page.get_by_role('button',name='加载更多合集',exact=True).click();page.wait_for_function('libraryQueryView.selection.targets.length===111 && !libraryQueryView.selection.controller')
            report['checks']['destination_collections_have_independent_pagination']=True
            page.get_by_role('button',name='选择当前页（第 1 页，30 项）',exact=True).click();assert page.evaluate('librarySelectionCount()')==30
            page.evaluate('loadNextLibraryQueryPage()');page.wait_for_function('libraryQueryView.cache.has(1) && !libraryQueryView.flight')
            item=page.locator('[data-lq-page="1"] [data-lq-pick]').first;item.check();assert page.evaluate('librarySelectionCount()')==31
            page.locator('[data-lq-view="table"]').click();assert page.locator('[data-lq-pick]:checked').count()==31
            page.locator('[data-lq-target]').select_option(str(target));page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            assert page.locator('.lq-review').inner_text().find('选择 31 项')>=0
            page.get_by_role('button',name='确认加入 31 项',exact=True).click();page.wait_for_function('!libraryQueryView.selection')
            assert core.q('SELECT COUNT(*) FROM personal_collection_items WHERE collection_id=?',(target,),one=True)[0]==31
            report['checks']['explicit_page_then_cross_page_choice_and_table_preservation']=True
            # All matching means all records, including pages that never entered the DOM.
            page.get_by_role('button',name='批量选择',exact=True).click();page.get_by_role('button',name=f'选择所有匹配项（{total} 项）',exact=True).click()
            picks=page.locator('[data-lq-pick]');picks.nth(0).uncheck();picks.nth(1).uncheck();assert page.evaluate('librarySelectionCount()')==268
            page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            review=page.evaluate('({selected:libraryQueryView.selection.review.selected,excluded:libraryQueryView.selection.review.excluded})');assert review=={'selected':268,'excluded':2}
            now=time.time();core.q("INSERT INTO jobs(owner,url,title,status,analysis,created,updated) VALUES('user:performance-qa','https://example.test/new-confirm-match','New confirmation match','done','{}',?,?)",(now,now))
            page.get_by_role('button',name='确认加入 268 项',exact=True).click();page.wait_for_function('libraryQueryView.pending && !libraryQueryView.selection.busy')
            assert core.q('SELECT COUNT(*) FROM personal_collection_items',one=True)[0]==31
            assert page.locator('[data-lq-selection]').inner_text().find('结果已变化')>=0
            report['checks']['all_matches_with_exclusions_and_changed_snapshot_refuses_commit']=True
            page.get_by_role('button',name='取消选择',exact=True).click();page.get_by_role('button',name='刷新筛选结果',exact=True).click();page.wait_for_function('!libraryQueryView.flight && libraryQueryView.total===271')
            page.get_by_role('button',name='批量选择',exact=True).click();page.get_by_role('button',name='选择所有匹配项（271 项）',exact=True).click();page.locator('[data-lq-pick]').first.uncheck()
            page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            attempts=[]
            def lost_receipt(route):
                attempts.append(route.request.post_data_json['request_id'])
                if len(attempts)==1:
                    response=route.fetch();assert response.status==200;route.abort()
                else:route.continue_()
            page.route('**/api/library/selection/commit',lost_receipt)
            page.get_by_role('button',name='确认加入 270 项',exact=True).click();page.wait_for_function('libraryQueryView.selection?.error && !libraryQueryView.selection.busy')
            assert core.q('SELECT COUNT(*) FROM library_selection_requests',one=True)[0]==2
            before=core.q('SELECT COUNT(*) FROM personal_collection_items',one=True)[0]
            page.get_by_role('button',name='确认加入 270 项',exact=True).click();page.wait_for_function('!libraryQueryView.selection')
            assert attempts[0]==attempts[1] and core.q('SELECT COUNT(*) FROM personal_collection_items',one=True)[0]==before
            report['checks']['lost_success_receipt_retries_same_request_without_duplicates']=True
            # Saving a smart collection exposes the actual rule and evaluation time.
            page.evaluate('replaceLibraryQueryRule({version:1,filters:{subtitles:true,watch:["unwatched"],recent_days:30},sort:{field:"added",direction:"desc"}})')
            page.wait_for_function('!libraryQueryView.flight && libraryQueryView.total!==null')
            page.get_by_role('button',name='保存为智能合集',exact=True).click();page.locator('[data-lq-name]').fill('Browser reason collection');page.get_by_role('button',name='保存合集',exact=True).click();page.wait_for_function('!!libraryQueryView.collection')
            reason=page.locator('.lq-match-reason').first;reason.locator('summary').click();assert '有字幕' in reason.inner_text() and '未观看' in reason.inner_text() and '30' in reason.inner_text()
            assert '结果更新于' in page.locator('[data-lq-evaluated]').inner_text()
            report['checks']['smart_collection_rule_reason_and_evaluation_time']=True
            # Review all 47 exclusions in bounded pages, without changing the confirmation.
            extra_target=ctx.request.post(url+'/api/collections',data={'name':'Excluded paging destination'}).json()['item']['id']
            page.get_by_role('button',name='批量选择',exact=True).click();page.wait_for_function('!libraryQueryView.selection.controller')
            while not page.evaluate('(id)=>libraryQueryView.selection.targets.some(item=>item.id===id)',extra_target):
                old_offset=page.evaluate('libraryQueryView.selection.targetOffset');page.get_by_role('button',name='加载更多合集',exact=True).click()
                page.wait_for_function('(offset)=>libraryQueryView.selection.targetOffset>offset && !libraryQueryView.selection.controller',arg=old_offset)
            page.locator('[data-lq-target]').select_option(str(extra_target))
            filtered_total=page.evaluate('libraryQueryView.total')
            page.get_by_role('button',name=f'选择所有匹配项（{filtered_total} 项）',exact=True).click()
            excluded=[]
            for index,count in [(0,30),(1,17)]:
                if index:page.evaluate('loadNextLibraryQueryPage()');page.wait_for_function('libraryQueryView.cache.has(1) && !libraryQueryView.flight')
                picks=page.locator(f'[data-lq-page="{index}"] [data-lq-pick]')
                for item_index in range(count):
                    picked=picks.nth(item_index);excluded.append(int(picked.get_attribute('data-lq-pick')));picked.uncheck()
            page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            assert page.evaluate('libraryQueryView.selection.review.excluded')==47
            request_id=page.evaluate('libraryQueryView.selection.commitBody.request_id')
            page.locator('[data-lq-exclusions] summary').click()
            expected=page.evaluate('(ids)=>ids.map(id=>[...libraryQueryView.cache.values()].flatMap(page=>page.items).find(item=>item.id===id).title)',excluded)
            assert page.locator('[data-lq-exclusions] li').all_text_contents()==expected[:20]
            page.get_by_role('button',name='下一页排除项',exact=True).focus();page.keyboard.press('Enter')
            page.wait_for_function('libraryQueryView.selection.excludedOffset===20 && !libraryQueryView.selection.busy')
            assert page.locator('[data-lq-exclusions]').evaluate('(node)=>node.open')
            assert page.locator('[data-lq-exclusions] li').all_text_contents()==expected[20:40]
            assert page.evaluate('document.activeElement?.dataset.lqFocus==="excluded-next"')
            page.keyboard.press('Enter');page.wait_for_function('libraryQueryView.selection.excludedOffset===40 && !libraryQueryView.selection.busy')
            assert page.locator('[data-lq-exclusions] li').all_text_contents()==expected[40:]
            assert page.evaluate('document.activeElement?.dataset.lqFocus==="excluded-toggle"')
            page.get_by_role('button',name='上一页排除项',exact=True).click();page.wait_for_function('libraryQueryView.selection.excludedOffset===20 && !libraryQueryView.selection.busy')
            page.get_by_role('button',name='上一页排除项',exact=True).click();page.wait_for_function('libraryQueryView.selection.excludedOffset===0 && !libraryQueryView.selection.busy')
            assert page.locator('[data-lq-exclusions] li').all_text_contents()==expected[:20]
            assert page.locator('[data-lq-exclusions] li').count()==20
            assert page.evaluate('libraryQueryView.selection.commitBody.request_id')==request_id
            page.get_by_role('button',name=f'确认加入 {filtered_total-47} 项',exact=True).click();page.wait_for_function('!libraryQueryView.selection')
            members={row['job_id'] for row in core.q('SELECT job_id FROM personal_collection_items WHERE collection_id=?',(extra_target,))}
            assert len(members)==filtered_total-47 and not members.intersection(excluded)
            report['checks']['all_47_exclusions_paged_keyboard_focus_and_same_confirmation_commit']=True
            page.set_viewport_size({'width':390,'height':844});page.get_by_role('button',name='批量选择',exact=True).click();page.get_by_role('button',name='选择所有匹配项（'+str(page.evaluate('libraryQueryView.total'))+' 项）',exact=True).click();page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
            assert page.locator('.lq-review button').bounding_box()['height']>=44
            page.screenshot(path=str(args.output.with_suffix('.png')))
            report['checks']['mobile_review_no_horizontal_overflow_and_touch_target']=True
            browser.close()
    except BaseException as error:report['failure']=repr(error)
    finally:
        stop.set();facts.join(5);server.shutdown();thread.join(5);report['sources_unchanged_during_run']=hashes()==report['source_sha256'];report['passed']=not report.get('failure') and not report['errors'] and report['sources_unchanged_during_run'];args.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2));core.DB.close()
sys.exit(0 if report['passed'] else 1)

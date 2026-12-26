"""Replay a lost acknowledgement and an unsent move against disposable files."""
import os,sys,tempfile,threading,json,subprocess,time
from pathlib import Path
from werkzeug.serving import make_server,WSGIRequestHandler
from playwright.sync_api import sync_playwright
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):pass

with tempfile.TemporaryDirectory() as folder:
    os.environ['GRABBER_FILE_OPERATIONS']='mkdir,rename,move,undo,copy,transfer,upload,trash,restore,duplicates'
    os.environ['GRABBER_FILE_ROOTS']='{"专属文件":"performance-qa","资料库":"performance-qa","其他":"other"}'
    core,_=prepare(folder,300,1000)
    from shiguang import file_index,file_browser,file_links,file_uploads
    root=core.MEDIA/'Files'/'专属文件'
    (root/'文档'/'下一层').mkdir(parents=True)
    (root/'文档'/'示例 #.txt').write_text('只读预览')
    (root.parent/'其他').mkdir()
    (root.parent/'资料库').mkdir()
    (root/'批量来源').mkdir()
    (root/'批量目标').mkdir()
    for n in range(10):(root/'批量来源'/f'项{n}.txt').write_text(f'item #{n}')
    (root/'批量目标'/'项0.txt').write_text('occupied')
    video=root/'文档'/'关联.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12','-t','3','-c:v','libx264','-threads','1',str(video)],check=True,timeout=30)
    core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa','https://example.test/linked-file','Linked video QA','done',?,?,?,?)",
           (json.dumps([str(video)]),json.dumps({'title':'Linked video QA','library':'Videos'}),time.time(),time.time()))
    from shiguang import library_facts,browse_index
    while not browse_index.state()['ready']:browse_index.build_batch()
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    for rid in file_browser.sync_roots(core.DB):
        while file_index.scan_batch(core.DB,rid)=='scanning':pass
    while file_links.reconcile(core.DB):pass
    stop=threading.Event()
    checker=threading.Thread(target=file_uploads.check_loop,args=(stop,),daemon=True)
    checker.start()
    server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    base=f'http://127.0.0.1:{server.server_port}'
    errors=[]
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ['CHROMIUM'],headless=True)
            ctx=browser.new_context(service_workers='block')
            assert ctx.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=ctx.new_page()
            page.set_default_timeout(8000)
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
            page.goto(base+'/',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=30000)
            page.locator('#libraryTools > summary').click()
            page.locator('#browseFiles').click()
            dialog=page.locator('dialog.file-browser')
            dialog.locator('.folder').get_by_text('批量来源',exact=True).click()
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('多选文件',exact=True).click()
            for n in range(10):dialog.get_by_label(f'选择 项{n}.txt',exact=True).check()
            dialog.get_by_text('批量移动',exact=True).click()
            dialog.locator('.file-path').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('批量目标',exact=True).click()
            dialog.get_by_text('移到这里',exact=True).click()
            attempted=[]
            def fail_two(route):
                attempted.append(route.request.post_data_json['request_id'])
                if len(attempted)==3:route.abort()
                elif len(attempted)==7:
                    assert route.fetch().ok
                    route.abort()
                else:route.continue_()
            page.route('**/operations',fail_two)
            dialog.get_by_text('确认批量移动',exact=True).click()
            dialog.get_by_text('共 10 项 · 成功 7 · 跳过 1 · 失败 2 · 可重试 2',exact=True).wait_for(timeout=60000)
            dialog.get_by_text('仅重试失败项',exact=True).click()
            dialog.get_by_text('共 10 项 · 成功 9 · 跳过 1 · 失败 0 · 可重试 0',exact=True).wait_for(timeout=30000)
            assert len(attempted)==12 and attempted[10:]==[attempted[2],attempted[6]]
            assert len(list((root/'批量目标').iterdir()))==10
            assert (root/'批量目标'/'项0.txt').read_text()=='occupied'
            for n in range(1,10):assert (root/'批量目标'/f'项{n}.txt').read_text()==f'item #{n}'
            page.unroute('**/operations',fail_two)
            assert sorted(p.name for p in (root/'批量来源').iterdir())==['项0.txt']
            assert (root/'批量来源'/'项0.txt').read_text()=='item #0'
            print('PASS move: 7 confirmed + 1 conflict + 2 retries, only failed IDs retried',flush=True)
            page.close()
            page=ctx.new_page()
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base+'/',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=30000)
            page.locator('#libraryTools > summary').click()
            page.locator('#browseFiles').click()
            dialog=page.locator('dialog.file-browser')
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('操作历史',exact=True).click()
            dialog.locator('aside p').first.wait_for(timeout=10000)
            entries=dialog.locator('aside p').all_inner_texts()
            assert sum('已完成' in row for row in entries)==9,entries
            assert sum('已跳过' in row for row in entries)==1,entries
            assert len(entries)==10
            print('PASS 10 history entries persisted after closing tab, 9 completed and 1 skipped')
            assert not errors,errors
            browser.close()
    finally:
        stop.set()
        checker.join(5)
        server.shutdown()
        server.server_close()
        core.DB.close()

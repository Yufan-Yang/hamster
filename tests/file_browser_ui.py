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
    widths=[]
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
            def open_files():
                if not page.locator('#libraryTools').evaluate('el=>el.open'):
                    page.locator('#libraryTools > summary').click()
                page.locator('#browseFiles').click()
            for width in [360,390,768,1440]:
                page.set_viewport_size(dict(width=width,height=850))
                open_files()
                dialog=page.locator('dialog.file-browser')
                assert dialog.locator('.file-body').evaluate("e=>getComputedStyle(e).display")== 'flex'
                assert dialog.locator('.file-body').evaluate("e=>getComputedStyle(e).flexDirection")==('column' if width<=680 else 'row')
                dialog.locator('.file-tree summary').click()
                dialog.get_by_label('展开或收起 文档').click()
                dialog.locator('.file-tree').get_by_text('下一层',exact=True).click()
                dialog.locator('.file-path').get_by_text('文档',exact=True).click()
                dialog.get_by_text('网格',exact=True).click()
                assert dialog.locator('.file-items').evaluate("e=>getComputedStyle(e).display")=='grid'
                dialog.get_by_text('示例 #.txt',exact=True).click()
                assert dialog.frame_locator('iframe').locator('body').inner_text()=='只读预览'
                assert dialog.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
                assert '其他' not in dialog.inner_text()
                if width==360:
                    dialog.locator('aside').get_by_text('收藏',exact=True).click()
                    dialog.get_by_text('取消收藏',exact=True).wait_for()
                dialog.locator('nav').get_by_text('收藏',exact=True).click()
                dialog.get_by_text('示例 #.txt',exact=True).wait_for()
                page.keyboard.press('Escape')
                dialog.wait_for(state='detached')
                widths.append(width)
            open_files()
            dialog.get_by_text('上传文件',exact=True).click()
            content=b'abcde'*1000000+b'end'
            payload=Path(folder)/'续传.bin'
            payload.write_bytes(content)
            seen=[]
            def drop(route):
                if route.request.method=='PUT':
                    seen.append(route.request.headers['upload-offset'])
                    if len(seen)==2:
                        route.abort()
                        return
                route.continue_()
            page.route('**/uploads/*',drop)
            dialog.get_by_label('选择上传文件').set_input_files(payload)
            dialog.get_by_text('开始上传',exact=True).click()
            dialog.get_by_text('继续上传',exact=True).wait_for()
            assert not (root/'续传.bin').exists()
            page.keyboard.press('Escape')
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=30000)
            open_files()
            dialog.get_by_text('上传文件',exact=True).click()
            dialog.get_by_label('选择上传文件').set_input_files(payload)
            dialog.get_by_text('开始上传',exact=True).click()
            dialog.get_by_text('续传.bin',exact=True).wait_for()
            assert seen==['0','5000000','5000000'],seen
            assert (root/'续传.bin').read_bytes()==content
            print('upload resumed',seen)
            dialog.get_by_text('续传.bin',exact=True).click()
            dialog.locator('aside .file-tools summary').click()
            dialog.get_by_text('移入回收站',exact=True).click()
            dialog.get_by_text('确认移入回收站',exact=True).click()
            dialog.get_by_text('已移入回收站，保留 30 天',exact=True).wait_for()
            assert not (root/'续传.bin').exists()
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('文件回收站',exact=True).click()
            dialog.get_by_label('恢复名称').fill('恢复.bin')
            dialog.get_by_text('恢复文件',exact=True).click()
            dialog.get_by_text('恢复.bin',exact=True).wait_for()
            assert (root/'恢复.bin').read_bytes()==content
            print('trash and restore verified')
            dialog.get_by_text('新建文件夹',exact=True).click()
            dialog.locator('form input').fill('工作目录')
            dialog.locator('form button[type=submit]').click()
            dialog.locator('.folder').get_by_text('工作目录',exact=True).wait_for()
            dialog.locator('.folder').get_by_text('文档',exact=True).click()
            dialog.get_by_text('示例 #.txt',exact=True).click()
            dialog.locator('aside .file-tools summary').click()
            dialog.get_by_text('重命名',exact=True).click()
            dialog.locator('form input').fill('更新.txt')
            dialog.locator('form button[type=submit]').click()
            dialog.get_by_text('更新.txt',exact=True).click()
            dialog.locator('aside .file-tools summary').click()
            dialog.get_by_text('移动',exact=True).click()
            dialog.get_by_text('移到这里',exact=True).wait_for()
            dialog.locator('.file-path').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('工作目录',exact=True).click()
            dialog.get_by_text('移到这里',exact=True).click()
            dialog.get_by_text('确认移到这里',exact=True).click()
            dialog.get_by_text('更新.txt',exact=True).wait_for()
            assert (root/'工作目录'/'更新.txt').read_text()=='只读预览'
            assert not (root/'文档'/'示例 #.txt').exists()
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('操作历史',exact=True).click()
            dialog.get_by_text('撤销移动',exact=True).click()
            dialog.get_by_text('已撤销移动',exact=True).wait_for()
            assert (root/'文档'/'更新.txt').read_text()=='只读预览'
            assert not (root/'工作目录'/'更新.txt').exists()
            dialog.locator('.file-path').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('文档',exact=True).click()
            dialog.get_by_text('更新.txt',exact=True).click()
            dialog.locator('aside .file-tools summary').click()
            dialog.get_by_text('复制',exact=True).click()
            dialog.locator('nav').get_by_text('资料库',exact=True).click()
            dialog.get_by_text('复制到这里',exact=True).click()
            dialog.get_by_text('确认复制到这里',exact=True).click()
            dialog.get_by_text('更新.txt',exact=True).click()
            assert (root.parent/'资料库'/'更新.txt').read_text()=='只读预览'
            dialog.locator('aside .file-tools summary').click()
            dialog.get_by_text('移动',exact=True).click()
            dialog.locator('nav').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('工作目录',exact=True).click()
            dialog.get_by_text('移到这里',exact=True).click()
            dialog.get_by_text('确认跨目录移动',exact=True).click()
            dialog.get_by_text('更新.txt',exact=True).wait_for()
            assert (root/'工作目录'/'更新.txt').read_text()=='只读预览'
            assert (root/'文档'/'更新.txt').read_text()=='只读预览'
            assert not (root.parent/'资料库'/'更新.txt').exists()
            print('copy and transfer verified')
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('检查重复文件',exact=True).click()
            dialog.locator('aside').get_by_text('2 份 · ',exact=False).wait_for()
            assert dialog.locator('aside').get_by_text('更新.txt',exact=True).count()==2
            print('exact duplicates verified')
            dialog.locator('.file-path').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('批量来源',exact=True).click()
            dialog.locator('.file-path .file-tools summary').click()
            dialog.get_by_text('多选文件',exact=True).click()
            for n in range(10):dialog.get_by_label(f'选择 项{n}.txt',exact=True).check()
            dialog.get_by_text('批量复制',exact=True).click()
            dialog.locator('.file-path').get_by_text('专属文件',exact=True).click()
            dialog.locator('.folder').get_by_text('批量目标',exact=True).click()
            dialog.get_by_text('复制到这里',exact=True).click()
            attempted=[]
            def fail_two(route):
                attempted.append(route.request.post_data_json['request_id'])
                if len(attempted)==3:route.abort()
                elif len(attempted)==7:
                    assert route.fetch().ok
                    route.abort()
                else:route.continue_()
            page.route('**/operations',fail_two)
            dialog.get_by_text('确认批量复制',exact=True).click()
            dialog.get_by_text('共 10 项 · 成功 7 · 跳过 1 · 失败 2 · 可重试 2',exact=True).wait_for(timeout=60000)
            dialog.get_by_text('仅重试失败项',exact=True).click()
            dialog.get_by_text('共 10 项 · 成功 9 · 跳过 1 · 失败 0 · 可重试 0',exact=True).wait_for(timeout=30000)
            assert len(attempted)==12 and attempted[10:]==[attempted[2],attempted[6]]
            assert len(list((root/'批量目标').iterdir()))==10
            assert (root/'批量目标'/'项0.txt').read_text()=='occupied'
            for n in range(1,10):assert (root/'批量目标'/f'项{n}.txt').read_text()==f'item #{n}'
            page.unroute('**/operations',fail_two)
            print('batch verified: 7 done, 1 skipped, 2 interrupted, only those 2 replayed')
            page.keyboard.press('Escape')
            print('mkdir, rename, move and undo verified')
            page.get_by_text('Linked video QA',exact=True).first.click()
            page.locator('#watchMore > summary').click()
            page.get_by_text('管理原文件',exact=True).click()
            try:dialog.locator('aside').get_by_text('关联.mp4',exact=True).wait_for()
            except Exception:
                print('dialog',dialog.count(),dialog.inner_text() if dialog.count() else '',list(map(tuple,core.DB.execute('SELECT * FROM file_links'))))
                raise
            dialog.locator('aside').get_by_text('返回视频',exact=False).click()
            dialog.wait_for(state='detached')
            page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2')
            page.evaluate('closeWatch()')
            open_files()
            dialog.locator('.folder').get_by_text('文档',exact=True).click()
            dialog.get_by_text('关联.mp4',exact=True).click()
            dialog.locator('aside').get_by_text('返回视频',exact=False).click()
            page.wait_for_function('watching && document.querySelector("#watchBody video")?.readyState>=2')
            print('links verified')
            assert not errors,errors
            browser.close()
    finally:
        server.shutdown()
        stop.set()
        file_uploads._wake.set()
        checker.join(timeout=30)
        assert not checker.is_alive()
        core.DB.close()
        print(json.dumps(dict(widths=widths,errors=errors)))

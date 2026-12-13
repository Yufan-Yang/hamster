"""Real login, media playback, stale citations and responsive search navigation."""
import gzip,os,sys,tempfile,threading,json,subprocess,time
from pathlib import Path
from werkzeug.serving import make_server,WSGIRequestHandler
from playwright.sync_api import sync_playwright
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):pass


with tempfile.TemporaryDirectory() as folder:
    os.environ['GRABBER_CONTENT_SEARCH']='1'
    core,_=prepare(folder,300,1000)
    video=core.MEDIA/'observatory.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                    '-t','18','-c:v','libx264','-threads','1',str(video)],check=True,timeout=60)
    video.with_suffix('.srt').write_text('1\n00:00:09,500 --> 00:00:13,000\n望远镜指向月球\n')
    core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa','https://example.test/observatory','观测记录','done',?,?,?,?)",
           (json.dumps([str(video)]),json.dumps({'title':'观测记录','library':'Videos'}),time.time(),time.time()))
    jid=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
    core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,9.5,'字幕','望远镜指向月球')",(jid,))
    core.q("INSERT INTO notes(owner,text,created,updated) VALUES('user:performance-qa','望远镜手记',1,1)")
    core.BOOKS_DIR.mkdir(exist_ok=True)
    core.q("INSERT INTO books(owner,title,view,fmt,chapters,status,created,updated) VALUES('user:performance-qa','天文手册','flow','txt',2,'ready',1,1)")
    bid=core.q('SELECT MAX(id) FROM books',one=True)[0]
    chapters=[]
    for number,text in enumerate(('前言','反射望远镜设计原理')):
        core.q('INSERT INTO book_ch(book,idx,title,text,chars) VALUES(?,?,?,?,?)',(bid,number,'章节',text,len(text)))
        chapters.append(dict(t='章节',h='<p>'+text+'</p>',n=len(text)))
    pack=dict(id=bid,v=1,view='flow',lang='zh',toc=[],chapters=chapters,res=[])
    (core.BOOKS_DIR/f'{bid}.pack.json.gz').write_bytes(gzip.compress(json.dumps(pack).encode()))
    from shiguang import library_facts,browse_index
    while not browse_index.state()['ready']:browse_index.build_batch()
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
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
            page.set_default_timeout(15000)
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
            page.goto(base+'/?ui=next&space=library',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=60000)
            dialog=page.locator('dialog.content-search')
            for width in (390,1440):
                page.set_viewport_size(dict(width=width,height=850))
                if width==390:page.locator('.shell-nav-button:visible').filter(has_text='我的').first.click()
                page.locator('button:visible').filter(has_text='跨内容检索').first.click()
                if width==390:
                    dialog.get_by_text('个性化推荐',exact=True).click()
                    dialog.get_by_text('开启个性化',exact=True).click()
                    dialog.get_by_text('关闭个性化',exact=True).click()
                    dialog.get_by_text('开启个性化',exact=True).wait_for()
                dialog.get_by_label('跨内容关键词').fill('望远镜')
                dialog.locator('input[type=checkbox]').check()
                dialog.get_by_text('查找出处',exact=True).click()
                dialog.get_by_text('望远镜指向月球',exact=True).wait_for()
                dialog.get_by_text('语义检索暂不可用，已保留原文结果。',exact=True).wait_for()
                assert dialog.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
                if width==390:
                    started=time.monotonic()
                    core.q("DELETE FROM notes WHERE text='望远镜手记'")
                    # A different session deleted a visible citation. Do not click it.
                    dialog.get_by_text('出处已变化或无法访问，请重新检索。').wait_for(timeout=8000)
                    print('removed without click after seconds',round(time.monotonic()-started,3))
                    assert '望远镜手记' not in dialog.inner_text()
                    dialog.get_by_text('查找出处',exact=True).click()
                    dialog.get_by_text('望远镜指向月球',exact=True).wait_for()
                    core.q("UPDATE seg SET text='新版本' WHERE kind='job' AND ref=?",(jid,))
                    dialog.get_by_text('望远镜指向月球',exact=True).click()
                    dialog.get_by_text('出处已变化或无法访问，请重新检索。').wait_for()
                    core.q("UPDATE seg SET text='望远镜指向月球' WHERE kind='job' AND ref=?",(jid,))
                    assert dialog.locator('section button').count()==0
                    page.keyboard.press('Escape')
                else:
                    dialog.get_by_text('望远镜指向月球',exact=True).click()
                    page.wait_for_function('id=>watching?.id===id && document.querySelector("#watchBody video")?.currentTime>=9.5',arg=jid)
                    t=page.locator('#watchBody video').evaluate('e=>e.currentTime')
                    assert abs(t-9.5)<=5,t
                    print('expected 9.5; observed',t)
            page.goto(base+'/?ui=next&space=library',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=60000)
            page.locator('button:visible').filter(has_text='跨内容检索').first.click()
            dialog.get_by_label('跨内容关键词').fill('反射 设计')
            dialog.get_by_text('查找出处',exact=True).click()
            dialog.locator('section button').filter(has_text='天文手册').click()
            page.wait_for_function('id=>rd.id===id && rd.ch===1 && document.querySelector("#rdFlow").textContent.includes("反射望远镜设计原理")',arg=bid)
            print('opened chapter 2 of 2')
            assert not errors,errors
            browser.close()
    finally:
        server.shutdown()
        core.DB.close()

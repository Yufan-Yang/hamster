"""Real playback with a single card target and grouped controls, keyboard return, and file access."""
import argparse,json,os,shutil,subprocess,sys,tempfile,threading,time
from pathlib import Path
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server,WSGIRequestHandler
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
class Quiet(WSGIRequestHandler):
 def log_request(self,*args,**kwargs):pass

def run(output):
 with tempfile.TemporaryDirectory() as folder:
  os.environ['GRABBER_FILE_ROOTS']='{"qa":"performance-qa"}'
  core,_=prepare(folder,20,40)
  from shiguang import file_browser,file_index,file_links
  personal=core.MEDIA/'Files'/'qa';personal.mkdir(parents=True);video=personal/'player-cleanup.mp4'
  subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=12','-t','60','-c:v','libx264','-preset','ultrafast','-g','12','-threads','1',str(video)],check=True,timeout=90)
  now=time.time();core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa','https://example.test/player-actions','Player cleanup QA','done',?,?,?,?)",(json.dumps([str(video)]),json.dumps({'title':'Player cleanup QA','library':'Videos','tags':['tag-'+str(i) for i in range(9)],'usage':{'calls':1,'tokens':12345}}),now,now));jid=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
  rid,=file_browser.sync_roots(core.DB)
  while file_index.scan_batch(core.DB,rid)=='scanning':pass
  while file_links.reconcile(core.DB):pass
  server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet);threading.Thread(target=server.serve_forever,daemon=True).start()
  base=f'http://127.0.0.1:{server.server_port}';errors=[];report={'widths':[]}
  try:
   with sync_playwright() as pw:
    browser=pw.webkit.launch(executable_path=os.environ['WEBKIT']) if os.environ.get('WEBKIT') else pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',args=['--no-sandbox','--autoplay-policy=no-user-gesture-required'])
    context=browser.new_context(service_workers='block');page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
    assert context.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
    for width in (1440,390):
     page.set_viewport_size({'width':width,'height':1000});page.goto(base);page.wait_for_function('workspaceLoaded && !workspaceLoading')
     card=page.locator(f'[data-job="{jid}"]').first
     assert card.locator('.info .card-open').count()==0
     cover=card.get_by_role('button',name='播放 Player cleanup QA',exact=True);cover.focus();cover.press('Enter')
     page.wait_for_function("document.querySelector('#watchBody video')?.currentTime>0")
     assert page.locator('#watchBody video').get_attribute('controls') is not None
     toolbar=page.locator('.watch-toolbar');assert toolbar.locator(':scope > button:visible').count()==1
     assert toolbar.get_by_role('button',name='收藏',exact=True).is_visible()
     assert page.locator('#watchSpeed').is_visible()
     for selector in ('#playbackSettings','#watchMore'):assert page.locator(selector).get_attribute('open') is None
     assert not page.get_by_role('button',name='投屏到电视',exact=True).is_visible()
     assert not page.get_by_role('button',name='移入回收站…',exact=True).is_visible()
     assert not page.get_by_role('button',name='画面预览',exact=True).is_visible()
     assert not page.locator('#watchBody .tags').is_visible()
     assert page.locator('#desc').count()==0
     assert page.locator('#chapters .hits').count()==0
     assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
     page.evaluate("async()=>{await Promise.all(document.querySelector('#watch').getAnimations().map(a=>a.finished.catch(()=>{})))}")
     page.screenshot(path=str(output/f'player-{width}.png'))
     settings = page.locator('#playbackSettings > summary')
     before = settings.bounding_box()
     settings.click()
     after = settings.bounding_box()
     assert abs(before['x']-after['x']) < 1 and abs(before['y']-after['y']) < 1, (before, after)
     assert page.get_by_role('button',name='画面预览',exact=True).is_visible()
     assert page.locator('#playbackVersions button[data-height="720"]').is_visible()
     assert not page.locator('#playbackDiagnostics details').get_attribute('open')
     page.mouse.click(before['x'] + before['width']/2, before['y'] + before['height']/2)
     assert not toolbar.locator('.watch-tools[open]').count()
     page.locator('#watchMore > summary').click()
     assert page.get_by_role('button',name='学习导图',exact=True).is_visible()
     assert page.get_by_role('button',name='投屏到电视',exact=True).is_visible()
     assert page.get_by_role('button',name='分享',exact=True).is_visible()
     assert page.locator('#watchBody .tags').is_visible()
     page.get_by_role('button',name='管理原文件',exact=True).click()
     dialog=page.get_by_role('dialog',name='文件',exact=True);dialog.get_by_role('link',name='下载原文件',exact=True).wait_for()
     dialog.locator('[data-close]').click()
     page.locator('#watchSpeed').select_option('1.5')
     assert page.locator('#watch video').evaluate('m=>m.playbackRate')==1.5
     page.locator('#watch video').evaluate('m=>{m.pause();m.currentTime=20}')
     page.locator('#playbackSettings > summary').click()
     page.get_by_role('button',name='前进 10 秒').click()
     assert abs(page.locator('#watch video').evaluate('m=>m.currentTime')-30)<0.5
     page.get_by_role('button',name='后退 10 秒').click()
     assert abs(page.locator('#watch video').evaluate('m=>m.currentTime')-20)<0.5
     if width==390:page.go_back()
     else:page.locator('#watch').get_by_role('button',name='返回',exact=True).click()
     page.wait_for_function("document.querySelector('#watch').hidden")
     assert page.evaluate('document.activeElement.matches(".cover-open")')
     report['widths'].append({'width':width,'default_actions':4,'keyboard_cover_and_return':True,'native_controls':True,'settings_and_more':True,'file_location':True,'overflow':False})
    assert not errors,errors;report.update(passed=True,page_errors=errors)
    browser.close()
   (output/'player-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n');print(json.dumps(report))
  finally:server.shutdown();server.server_close();core.DB.close()
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path);args=parser.parse_args();target=args.output or Path(tempfile.mkdtemp(prefix='player-actions-'));target.mkdir(parents=True,exist_ok=True);run(target)

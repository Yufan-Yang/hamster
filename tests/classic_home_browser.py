"""Normal login, retired layout links/preferences and classic feature entries, including offline reload."""
import argparse,json,os,re,shutil,sys,tempfile,threading
from pathlib import Path
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server,WSGIRequestHandler
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
class Quiet(WSGIRequestHandler):
 def log_request(self,*args,**kwargs):pass

def run(output):
 with tempfile.TemporaryDirectory() as folder:
  os.environ['GRABBER_CONTENT_SEARCH']='1'
  os.environ['GRABBER_FILE_ROOTS']='{"qa":"performance-qa"}'
  core,_=prepare(folder,60,120)
  from shiguang import file_browser,file_index,file_links,library_facts
  while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
  personal=core.MEDIA/'Files'/'qa';personal.mkdir(parents=True)
  (personal/'workbench.txt').write_text('Classic home sample',encoding='utf-8')
  rid,=file_browser.sync_roots(core.DB)
  while file_index.scan_batch(core.DB,rid)=='scanning':pass
  while file_links.reconcile(core.DB):pass
  server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
  threading.Thread(target=server.serve_forever,daemon=True).start()
  base=f'http://127.0.0.1:{server.server_port}';errors=[];report={'widths':[]}
  try:
   with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium') or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',args=['--no-sandbox'])
    ctx=browser.new_context();page=ctx.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
    assert ctx.request.post(base+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
    page.goto(base);page.wait_for_function('workspaceLoaded && !workspaceLoading')
    page.evaluate("localStorage.setItem(privateKey('workspaceShell'),JSON.stringify({enabled:true,hidden:['recent'],pins:['books']}))")
    for query,tab in [('?ui=next&space=home','all'),('?ui=next&space=library&tab=books','books'),('?ui=next&space=library&q=Standalone','all'),('?ui=classic','all')]:
     page.goto(base+'/'+query);page.wait_for_function('workspaceLoaded && !workspaceLoading')
     assert page.evaluate('chip')==tab
     assert not page.evaluate('document.body.classList.contains("workspace-next")')
     assert 'ui=' not in page.url and 'space=' not in page.url
     if 'q=Standalone' in query:assert page.locator('#search').input_value()=='Standalone'
     assert page.locator('#shellSwitch,#shellHome,#shellSidebar,#shellBottom').count()==0
    report['old_links_and_saved_preferences']='passed'
    for width in (1440,768,390,360):
     page.set_viewport_size({'width':width,'height':900})
     nav=page.locator('#workspaceNav')
     assert nav.locator(':scope > button').all_text_contents()==['片库','直播切片','随记','书架']
     page.wait_for_function("!!document.querySelector('#workspaceNav #libraryPages') === (innerWidth>=1024)")
     page.locator('#librarySubs').click()
     assert page.locator('#librarySubs').get_attribute('aria-pressed')=='true'
     assert nav.locator('.on').inner_text()=='片库'
     assert not page.locator('#chips').is_visible()
     if width>=1024:nav.get_by_role('button',name='片库',exact=True).click()
     else:page.locator('#libraryBrowse').click()
     assert page.locator('#chips').is_visible() == (width > 700)
     if not page.locator('#libraryTools').evaluate('el=>el.open'):page.locator('#libraryTools summary').click()
     assert page.locator('#libraryTools').get_by_role('button',name='文件',exact=True).is_visible()
     page.locator('#libraryTools').get_by_role('button',name='文件',exact=True).click()
     dialog=page.get_by_role('dialog',name='文件',exact=True)
     dialog.get_by_role('button',name='workbench.txt',exact=True).wait_for()
     dialog.get_by_role('button',name='workbench.txt',exact=True).click()
     dialog.frame_locator('iframe').get_by_text('Classic home sample',exact=True).wait_for()
     assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
     dialog.locator('[data-close]').click()
     assert not page.locator('#crossSearch').is_visible()
     page.locator('#searchExtras summary').click()
     assert page.locator('#mainSearchMode').is_visible()
     page.locator('form.search').get_by_role('button',name='跨内容检索',exact=True).click()
     search=page.get_by_role('dialog',name='跨内容检索',exact=True)
     search.get_by_role('searchbox',name='跨内容关键词').fill('Synthetic')
     with page.expect_response(lambda r:'/api/content-search' in r.url and r.request.method=='POST') as response:
      search.get_by_role('button',name='查找出处').click()
     assert response.value.ok
     search.get_by_role('button',name='关闭',exact=True).click()
     assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
     nav.evaluate('n=>n.scrollLeft=0')
     assert not page.locator('#searchExtras').evaluate('el=>el.open')
     assert not page.locator('#libraryBrowse').is_visible()
     assert page.locator('#libraryPages button:visible').count()==2
     assert not page.locator('#manageBtn').is_visible()
     page.locator('#organize summary').click()
     assert page.locator('#manageBtn').is_visible() and page.locator('#viewTools select').is_visible()
     page.keyboard.press('Escape')
     assert page.evaluate('document.activeElement===document.querySelector("#organize summary")')
     if width<=700:
      assert page.locator('#workspaceNav').bounding_box()['y']>=830
      assert page.locator('#search').bounding_box()['width']>=90
      assert page.locator('#search').bounding_box()['y']<30
      assert not page.locator('#headerActions').is_visible()
     page.locator('#organize summary').evaluate('el=>el.blur()')
     assert page.locator('#controw .resume-info').first.is_visible()
     assert page.evaluate("""() => {
      const resume = new Set(Array.from(document.querySelectorAll('#controw [data-job]'), n=>n.dataset.job))
      return Array.from(document.querySelectorAll('#grid > [data-job]')).every(n=>!resume.has(n.dataset.job))
     }""")
     page.screenshot(path=str(output/f'classic-{width}.png'))
     if width>=1024:
      assert nav.bounding_box()['x']+nav.bounding_box()['width']<=page.locator('#chips').bounding_box()['x']
     else:
      assert nav.bounding_box()['height']<70
     if width<=390:
      assert page.locator('#controw .card').first.bounding_box()['y']<210
      assert page.locator('#expandCategories').is_hidden()
      page.locator('#organize summary').click()
      assert page.locator('#chips').is_visible()
      assert page.locator('#chips').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
      page.locator('#chips button').last.click()
      assert not page.locator('#organize').evaluate('el=>el.open')
      nav.get_by_role('button',name='片库',exact=True).click()
     if page.locator('#libraryTools').evaluate('el=>el.open'):page.locator('#libraryTools summary').click()
     page.locator('#libraryTools summary').click()
     assert page.locator('#libraryTools .tool-menu').is_visible()
     page.keyboard.press('Escape')
     assert not page.locator('#libraryTools .tool-menu').is_visible()
     page.keyboard.press('Control+k')
     assert page.evaluate('document.activeElement.id==="search"')
     page.locator('#search').blur()
     report['widths'].append({'width':width,'file_preview':True,'content_search':True,'overflow':False})
    page.locator('[data-lq-entry]').click()
    page.wait_for_function('libraryQueryView.enabled && libraryQueryView.pages.length>0')
    assert page.locator('#libraryQueryResults').is_visible()
    report['library_filters']='passed'
    page.goto(base);page.wait_for_function('workspaceLoaded && !workspaceLoading')
    page.evaluate('async()=>{await navigator.serviceWorker.ready;if(!navigator.serviceWorker.controller)await new Promise(r=>navigator.serviceWorker.addEventListener("controllerchange",r,{once:true}))}')
    worker=(Path(__file__).resolve().parents[1]/'static/sw.js').read_text()
    cache_name=json.loads(re.search(r'const CACHE = (".*?");',worker)[1])
    cached=page.evaluate('async name=>{const c=await caches.open(name);return (await c.keys()).map(r=>r.url.slice(location.origin.length))}',cache_name)
    shell=json.loads(re.search(r'const SHELL = (\[.*?\]);',worker,re.S)[1])
    assert set(cached)==set(shell),(len(cached),len(shell))
    ctx.set_offline(True);page.reload(wait_until='load')
    results=page.evaluate('async paths=>Promise.all(paths.map(async p=>(await fetch(p)).status))',[p for p in cached if p!='/'])
    assert all(status==200 for status in results),results
    assert not errors,errors
    report.update(passed=True,offline_resources=len(cached),page_errors=errors)
    browser.close()
   (output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n');print(json.dumps(report))
  finally:server.shutdown();server.server_close();core.DB.close()
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path);args=parser.parse_args()
 target=args.output or Path(tempfile.mkdtemp(prefix='classic-home-browser-'));target.mkdir(parents=True,exist_ok=True);run(target)

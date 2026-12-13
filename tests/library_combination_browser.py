"""Check known IDs and their rendered order, independently of the query implementation."""
import json
import os
import threading
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
from werkzeug.security import generate_password_hash
from library_query import QueryTests, core


class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):
        pass


def run(case):
    case.seed()
    core.q("UPDATE users SET pw=? WHERE name='alice'",(generate_password_hash('disposable-test-password'),))
    a,b,c,d,link=case.a,case.b,case.c,case.d,case.link
    rules=[
        (dict(q='中文',added={'min':100,'max':200}),[a,b]),
        (dict(q='中文',added={'min':200}),[b]),
        (dict(q='中文',author=['ALICE']),[a,b]),
        (dict(q='中文',type=['video']),[a]),
        (dict(tags=['教育'],subtitles=True),[a,c]),
        (dict(tags=['科研'],source=['sub:1','sub:2']),[b,c]),
        (dict(watch=['watched'],subtitles=True),[c]),
        (dict(watch=['in_progress'],duration={'min':60}),[b]),
        (dict(watch=['unwatched'],subtitles=True),[a,link]),
        (dict(type=['audio'],subtitles=True),[link]),
        (dict(type=['audio'],subtitles=False),[b]),
        (dict(size={'unknown':True},watch=['unwatched']),[d]),
        (dict(size={'max':0,'unknown':True},watch=['unwatched']),[a,d]),
        (dict(duration={'max':0},subtitles=True),[a]),
        (dict(duration={'min':60},subtitles=True),[c,link]),
        (dict(duration={'max':60},size={'min':20}),[b]),
        (dict(added={'min':300,'max':400},subtitles=True),[c,link]),
        (dict(added={'min':350},watch=['unwatched']),[link,d]),
        (dict(author=['Alice'],size={'min':20,'max':20}),[b]),
        (dict(q='HIDDEN_SECRET',author=['Alice']),[]),
        (dict(source=['sub:2'],type=['audio'],watch=['in_progress'],subtitles=False),[b]),
    ]
    errors=[]
    with make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet) as server:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        url=f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ['CHROMIUM'])
                ctx=browser.new_context(service_workers='block')
                assert ctx.request.post(url+'/api/login',data={'name':'alice','password':'disposable-test-password'}).ok
                page=ctx.new_page()
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(url+'/') else r.abort())
                page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded')
                page.wait_for_function('workspaceLoaded && !workspaceLoading')
                page.get_by_role('button',name='筛选与视图',exact=True).click()
                ready='libraryQueryView.total!==null && !libraryQueryView.flight && !libraryQueryView.error'
                page.wait_for_function(ready)
                for i,(filters,expected) in enumerate(rules):
                    direction='desc' if i%2 else 'asc'
                    if direction=='desc':expected=expected[::-1]
                    rule=dict(version=1,filters=filters,sort=dict(field='added',direction=direction))
                    page.evaluate('r=>replaceLibraryQueryRule(r)',rule)
                    page.wait_for_function(ready,timeout=10000)
                    for view in ('poster','landscape','table'):
                        page.locator(f'[data-lq-view="{view}"]').click()
                        assert page.locator('#libraryQueryResults').get_attribute('data-view')==view
                        assert page.locator(f'[data-lq-view="{view}"]').get_attribute('aria-pressed')=='true'
                        page.evaluate('()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
                        actual=page.locator('[data-lq-id]').evaluate_all('rows=>rows.map(row=>+row.dataset.lqId)')
                        total=page.evaluate('libraryQueryView.total')
                        print(json.dumps(dict(case=i+1,rule=rule,view=view,expected=expected,actual=actual,total=total)),flush=True)
                        assert actual==expected and total==len(expected)
                page.evaluate('openPrivacy()')
                page.locator('#unlockPw').fill('disposable-test-password')
                page.locator('#unlockPw').press('Enter')
                page.locator('#revealBox').check()
                page.wait_for_function('state.privacy?.revealed && !workspaceLoading',timeout=12000)
                page.evaluate('hide(document.querySelector("#privacySheet"))')
                if not page.evaluate('activeLibraryQuery()'):
                    page.get_by_role('button',name='筛选与视图',exact=True).click()
                page.evaluate('replaceLibraryQueryRule({version:1,filters:{q:"HIDDEN_SECRET"}})')
                page.wait_for_function(ready,timeout=10000)
                assert page.evaluate('libraryQueryView.total')==1
                assert page.locator(f'[data-lq-id="{case.hidden}"]').is_visible()
                cleared=page.evaluate('''()=>{
                    lockPrivacy(true);
                    return {rows:document.querySelectorAll('[data-lq-id]').length,
                            cached:libraryQueryView.cache.size,total:libraryQueryView.total,
                            exposed:document.querySelector('#libraryQueryWorkspace').textContent.includes('HIDDEN_SECRET')};
                }''')
                print('immediate lock',cleared,flush=True)
                assert cleared==dict(rows=0,cached=0,total=None,exposed=False)
                page.wait_for_function('!state.privacy?.revealed && !workspaceLoading')
                assert not page.locator(f'[data-lq-id="{case.hidden}"]').count()
                browser.close()
                assert not errors,errors
        finally:
            server.shutdown()


if __name__=='__main__':
    fixture=QueryTests()
    try:
        fixture.setUp()
        run(fixture)
    finally:
        fixture.doCleanups()

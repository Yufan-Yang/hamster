#!/usr/bin/env python3
"""Real reading pack, normal login, cursor retention and browser-back isolation."""
import argparse
import gzip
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
parser.add_argument('--index-source',type=Path,default=Path('index.html'))
args=parser.parse_args()
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
report={'scope':'D reader return, synthetic real flow pack, normal login, Chromium; not Safari or performance acceptance',
        'index_source':str(args.index_source),
        'source_sha256':{'index.html':hashlib.sha256(args.index_source.read_bytes()).hexdigest()},'errors':[],'checks':{}}
with tempfile.TemporaryDirectory(prefix='shiguang-reader-return-') as folder:
    core,_=prepare(folder,600,1000)
    from flask import Response
    core.app.view_functions['index']=lambda:Response(args.index_source.read_bytes(),mimetype='text/html')
    core.BOOKS_DIR.mkdir(parents=True,exist_ok=True)
    now=time.time()
    core.q("INSERT INTO books(id,owner,title,fmt,view,status,chapters,created,updated) VALUES(1,'user:performance-qa','Return test book','epub','flow','ready',2,?,?)",(now,now))
    core.q("INSERT INTO book_read(owner,book,pos,pct,updated) VALUES('user:performance-qa',1,?,.2,?)",(json.dumps({'ch':0,'f':.2}),now))
    pack={'id':1,'v':1,'view':'flow','toc':[], 'chapters':[{'t':'Chapter '+str(i),'h':'<p>'+('Synthetic reading content. '*100)+'</p>','n':2600} for i in range(2)]}
    (core.BOOKS_DIR/'1.pack.json.gz').write_bytes(gzip.compress(json.dumps(pack).encode()))
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            context=browser.new_context(viewport={'width':1440,'height':1000},service_workers='block')
            assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=context.new_page(); page.on('pageerror',lambda error:report['errors'].append(str(error)))
            requests=[]
            page.on('request',lambda request:requests.append(request.url) if '/api/jobs?' in request.url else None)
            page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded')
            page.wait_for_function('workspaceLoaded && !workspaceLoading && state.reading?.length===1')
            for _ in range(4):
                page.locator('#more').click();page.wait_for_function('!workspaceLoading')
            ids=page.evaluate('state.jobs.filter(j=>j.page_item).map(j=>j.id)')
            source=page.get_by_role('button',name='继续阅读 Return test book',exact=True)
            source.focus(); y=page.evaluate('scrollY')
            source.press('Enter');page.wait_for_function('rd.id===1 && rd.pack?.view==="flow" && document.getElementById("rdLoad").hidden')
            before=len(requests)
            page.go_back();page.wait_for_function('rd.id===null && document.getElementById("reader").hidden')
            page.wait_for_timeout(300)
            assert len(requests)==before,'reader back must not fetch the library again'
            assert page.evaluate('state.jobs.filter(j=>j.page_item).map(j=>j.id)')==ids
            assert abs(page.evaluate('scrollY')-y)<100
            assert page.evaluate('document.activeElement?.textContent==="继续阅读"')
            report['checks']['five_pages_back_keeps_rows_scroll_focus_without_list_request']=True
            # Without a transition the close callback runs synchronously. Restore
            # focus on the newly rendered source, not its detached predecessor.
            page.emulate_media(reduced_motion='reduce')
            page.wait_for_function('motionPreference.matches')
            source.press('Enter')
            page.wait_for_function('rd.id===1 && !!rd.pack && document.getElementById("rdLoad").hidden')
            if not page.locator('#reader.ui').count():
                page.locator('#rdView').click()
            page.locator('#reader').get_by_role('button',name='返回',exact=True).click()
            page.wait_for_function('rd.id===null && document.getElementById("reader").hidden')
            assert source.evaluate('el=>document.activeElement===el')
            assert page.evaluate('state.jobs.filter(j=>j.page_item).map(j=>j.id)')==ids
            assert abs(page.evaluate('scrollY')-y)<100
            report['checks']['reduced_motion_keeps_focus_on_replaced_card']=True
            page.emulate_media(reduced_motion='no-preference')
            page.wait_for_function('!motionPreference.matches')
            # Browser forward remains a usable old #book deep link.
            page.go_forward();page.wait_for_function('rd.id===1 && !!rd.pack')
            page.evaluate('closeReader()');page.wait_for_function('rd.id===null && document.getElementById("reader").hidden')
            report['checks']['forward_and_reader_close']=True
            # Forward during the 170ms closing animation must cancel its stale
            # callback, rather than hiding/emptying the newly opened reader.
            page.go_forward();page.wait_for_function('rd.id===1 && !!rd.pack')
            page.go_back();page.wait_for_function('rd.id===null')
            page.go_forward();page.wait_for_function('rd.id===1 && !!rd.pack')
            page.wait_for_timeout(250)
            assert page.evaluate('!document.getElementById("reader").hidden && document.getElementById("rdFlow").children.length>0')
            report['checks']['rapid_back_forward_cancels_stale_close_animation']=True
            page.goto(url+'/?ui=next&space=home#book=1',wait_until='domcontentloaded')
            page.wait_for_function('rd.id===1 && !!rd.pack')
            report['checks']['old_book_deep_link']=True
            # A pending pack cannot populate the reader after privacy changes.
            page.evaluate('closeReader()');page.wait_for_function('rd.id===null')
            held=[]
            page.route('**/api/books/1/pack',lambda route:held.append(route))
            page.evaluate('void openReader(1)');page.wait_for_function('rd.id===1 && !rd.pack')
            page.evaluate('resetPrivateViews()')
            assert page.evaluate('rd.id===null && readerReturnContext===null && document.getElementById("reader").hidden')
            for route in held:
                route.fulfill(status=200,content_type='application/json',body=json.dumps(pack))
            page.wait_for_timeout(300)
            assert page.evaluate('rd.id===null && document.getElementById("reader").hidden')
            report['checks']['privacy_reset_discards_pending_pack']=True
            assert not report['errors'],report['errors']
            report['passed']=True
            browser.close()
    except BaseException as error:
        report['passed']=False;report['failure']=repr(error)
        raise
    finally:
        server.shutdown();thread.join(5)
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(report,indent=2)+'\n')

#!/usr/bin/env python3
"""Private cover pixels, lock revocation and stale responses in isolated Chromium."""
import argparse,hashlib,http.client,json,logging,os,shutil,subprocess,sys,tempfile,threading,time,urllib.request
from pathlib import Path
from PIL import Image
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--candidate-dir',type=Path);parser.add_argument('--stream-access',action='store_true');args=parser.parse_args()
paths=['index.html','static/private_assets.js','static/library_views.js','shiguang/thumbnail_access.py','shiguang/web.py','shiguang/share.py']
source_files={name:(args.candidate_dir/name if args.candidate_dir and (args.candidate_dir/name).exists() and (name=='index.html' or name.startswith('static/')) else Path(name)) for name in paths}
if args.candidate_dir:
    source_files.update({str(path.relative_to(args.candidate_dir)):path for path in (args.candidate_dir/'static').glob('*') if path.is_file()})
def hashes():return {name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in source_files.items()}
report={'scope':'local dirty frontend/backend, normal disposable QA login, synthetic JPEG; Chromium only, no real casting or production requests','source_sha256':hashes(),'test_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'checks':{},'errors':[]}
def backend_hashes():
    root=Path(__file__).resolve().parents[1]
    return {str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest() for path in [root/'index.html',*sorted((root/'shiguang').glob('*.py')),*sorted((root/'static').glob('*.js')),*sorted((root/'static').glob('*.css'))]}
if args.stream_access:
    report['backend_source_sha256']=backend_hashes()
    report['scope']='normal disposable password unlock, original/HLS/subtitle HTTP grants and 64MiB throttled stream interruption; Chromium, no Safari or real DLNA claim'
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='private-assets-browser-') as folder:
    core,_=prepare(folder,40,100)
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
    cover=core.MEDIA/'qa-cover.jpg';Image.new('RGB',(96,64),(130,45,80)).save(cover)
    ids=[r['id'] for r in core.q("SELECT id FROM jobs WHERE owner='user:performance-qa' ORDER BY id DESC LIMIT 2")]
    private,public=ids
    video=core.MEDIA/'qa-private.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=96x64:rate=10','-t','2','-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,timeout=30)
    core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(video)]),private))
    if args.stream_access:
        from shiguang import playback_cache,library
        for lang,text in [('en','Hello'),('zh','你好')]:video.with_suffix('.'+lang+'.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\n'+text+'\n')
        large=core.MEDIA/'qa-stream-guard.mp4'
        with large.open('wb') as stream:
            for _ in range(512):stream.write(b'QA-MEDIA'*16384)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(video),str(large)]),private))
        key=playback_cache.signature(video);playback_cache.build(video,key)
    core.q('UPDATE jobs SET thumb=?',(str(cover),))
    core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:performance-qa','[]',?)",(json.dumps([private]),))
    from shiguang import library_facts
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    stop=threading.Event();facts_thread=library_facts.start_background(stop)
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();url=f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True)
            ctx=browser.new_context(service_workers='block',viewport={'width':1440,'height':1000})
            assert ctx.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
            page=ctx.new_page();page.on('pageerror',lambda error:report['errors'].append(str(error)))
            page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded');page.wait_for_function('workspaceLoaded && !workspaceLoading')
            assert ctx.request.get(url+f'/thumb/{private}').status==404
            page.wait_for_function('[...document.images].some(i=>i.src.includes("/thumb/") && i.naturalWidth>0)')
            report['checks']['locked_private_denied_public_cover_decodes']=True
            def unlock():
                page.evaluate('openPrivacy()');page.locator('#unlockPw').fill('disposable-qa-password');page.locator('#unlockForm button[type=submit]').click();page.locator('#revealBox').check();page.wait_for_function('state.privacy?.revealed && !workspaceLoading')
                page.evaluate('hide(document.getElementById("privacySheet"))')
            unlock()
            page.wait_for_function('document.querySelector("img[data-private-image]")?.naturalWidth>0')
            assert page.locator('img[data-private-image]').first.get_attribute('src').startswith('blob:')
            report['checks']['normal_unlock_private_blob_decodes']=True
            page.get_by_role('button',name='筛选与视图',exact=True).click();page.wait_for_function('libraryQueryView.total!==null && !libraryQueryView.flight')
            page.wait_for_function('document.querySelector("#libraryQueryWorkspace img[data-private-image]")?.naturalWidth>0')
            assert page.locator('#libraryQueryWorkspace img[data-private-image]').first.get_attribute('src').startswith('blob:')
            report['checks']['e_view_private_blob_decodes']=True
            page.get_by_role('button',name='批量选择',exact=True).click();page.get_by_role('button',name='选择所有匹配项（1 项）',exact=True).click();page.get_by_role('button',name='核对范围',exact=True).click();page.wait_for_function('!!libraryQueryView.selection.review && !libraryQueryView.selection.busy')
            page.locator('[data-lq-id] .lq-open').first.click()
            page.wait_for_function('watching?.private_view && document.querySelector("#watchBody video")?.poster.startsWith("blob:")')
            page.wait_for_function('navigator.mediaSession?.metadata?.artwork[0]?.src.startsWith("blob:")')
            report['checks']['private_player_poster_and_os_artwork_use_authenticated_blobs']=True
            if args.stream_access:
                page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2')
                token=page.evaluate('privacyToken');response=ctx.request.get(url+f'/api/jobs?only=1&ids={private}',headers={'X-Privacy-Token':token});assert response.ok
                items=response.json()['jobs'][0]['media'];descriptor=items[0];guest=pw.request.new_context(base_url=url)
                assert '?t=m2.' in descriptor['src'] and descriptor.get('hls_src')
                for route in [descriptor['src'],descriptor['original_src']]:
                    result=guest.get(route,headers={'Range':'bytes=0-15'});assert result.status==206 and len(result.body())==16
                playlist=guest.get(descriptor['hls_src']);assert playlist.ok
                hls_media=next(line for line in playlist.text().splitlines() if line and not line.startswith('#'))
                assert guest.get(hls_media,headers={'Range':'bytes=0-15'}).status==206
                for route in descriptor['subsrc']+[descriptor['bilingual']]:assert guest.get(route).ok
                report['checks']['cookie_less_original_hls_and_subtitles_authorized_before_lock']=True
                report['selected_player_source']='hls' if page.evaluate('document.querySelector("#watchBody video").currentSrc.includes("/hls/")') else 'original'
                live=urllib.request.urlopen(url+items[1]['src'],timeout=10);prefix=live.read(65536);assert len(prefix)==65536
            # Retain a detached old node: its pixel URL must be cleared synchronously.
            if args.stream_access:
                with page.expect_response(lambda response:response.url.endswith('/api/privacy/lock')):
                    page.evaluate('window.oldPrivateImage=document.querySelector("img[data-private-image]"); lockPrivacy(true)')
            else:page.evaluate('window.oldPrivateImage=document.querySelector("img[data-private-image]"); lockPrivacy(true)')
            assert page.evaluate('!oldPrivateImage.getAttribute("src") && privateAssetState.entries.size===0 && privateAssetState.nodes.size===0')
            assert page.evaluate('!watching && document.getElementById("watch").hidden && !document.getElementById("watchBody").childNodes.length && !navigator.mediaSession.metadata')
            report['checks']['lock_immediately_stops_private_player_and_clears_os_metadata']=True
            assert page.locator('[data-lq-selection]').inner_text()==''
            assert page.evaluate('!libraryQueryView.selection')
            report['checks']['lock_clears_private_selection_counts_and_confirmation_dom']=True
            page.wait_for_function('!workspaceLoading && !state.privacy?.revealed')
            report['checks']['lock_synchronously_clears_blob_nodes_and_cache']=True
            if args.stream_access:
                for route in [descriptor['src'],descriptor['original_src'],descriptor['hls_src'],hls_media,*descriptor['subsrc'],descriptor['bilingual']]:assert guest.get(route).status==404
                time.sleep(.65)
                try:tail=live.read()
                except http.client.IncompleteRead as error:tail=error.partial
                except ConnectionResetError:tail=b''
                finally:live.close()
                report['active_stream_received_bytes']=len(prefix)+len(tail);report['active_stream_source_bytes']=large.stat().st_size
                assert report['active_stream_received_bytes']<report['active_stream_source_bytes'],'revoked response must terminate before full delivery'
                report['checks']['lock_revokes_old_streams_original_download_hls_subtitles_and_active_http_body']=True
                guest.dispose()
            unlock()
            # A response already captured before locking must not restore an old image.
            pending=[]
            page.route('**/thumb/'+str(private)+'?late=1',lambda route:pending.append(route))
            page.evaluate('(id)=>{const img=document.createElement("img");img.dataset.privateImage="/thumb/"+id+"?late=1";img.id="latePrivate";document.body.prepend(img);}',private)
            page.wait_for_function('!!document.getElementById("latePrivate")')
            deadline=time.monotonic()+10
            while not pending and time.monotonic()<deadline:page.wait_for_timeout(50)
            assert pending,'late request must really have started'
            route=pending[0];response=route.fetch();assert response.status==200
            token=page.evaluate('privacyToken')
            page.evaluate('lockPrivacy(true)')
            try:route.fulfill(response=response)
            except Exception:pass # Abort on lock may already have cancelled this request.
            page.wait_for_timeout(300)
            assert page.evaluate('!document.getElementById("latePrivate").getAttribute("src") && privateAssetState.entries.size===0')
            assert ctx.request.get(url+f'/thumb/{private}',headers={'X-Privacy-Token':token}).status==404
            report['checks']['late_response_cannot_restore_pixels_and_server_token_revoked']=True
            assert token not in page.url
            assert not page.evaluate('(token)=>JSON.stringify({...localStorage,...sessionStorage}).includes(token)',token)
            report['checks']['unlock_token_absent_from_url_and_browser_storage']=True
            page.screenshot(path=str(args.output.with_suffix('.png')))
            browser.close()
    except BaseException as exc:
        report['failure']=repr(exc)
        try:
            report['dom_diagnostic']=page.evaluate('({images:[...document.images].map(i=>({src:i.getAttribute("src"),data:i.dataset.privateImage,width:i.naturalWidth})),jobs:state.jobs.length,privacy:state.privacy,loaded:workspaceLoaded})');page.screenshot(path=str(args.output.with_suffix('.png')))
        except Exception:pass
    finally:
        stop.set();facts_thread.join(5);server.shutdown();thread.join(5);report['sources_unchanged_during_run']=hashes()==report['source_sha256'] and (not args.stream_access or backend_hashes()==report['backend_source_sha256']);report['passed']=not report.get('failure') and not report['errors'] and report['sources_unchanged_during_run'];args.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2));core.DB.close()
sys.exit(0 if report['passed'] else 1)

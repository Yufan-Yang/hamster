#!/usr/bin/env python3
"""Normal login: pending metadata permits playback, background fills fields safely."""
import argparse
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output',type=Path,required=True);parser.add_argument('--candidate-dir',type=Path)
parser.add_argument("--preview",action="store_true")
parser.add_argument("--health",action="store_true")
args=parser.parse_args();root=Path(__file__).resolve().parents[1];sys.path.insert(0,str(root))
from performance_fixture import prepare
report={'scope':'disposable normal-cookie Chromium metadata ingestion and playback continuity; tiny H264/AAC only; no codec compatibility matrix, Safari, performance or stream capability revocation claim',
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'checks':{},'errors':[]}
def hashes():
    paths=[root/'index.html',*sorted((root/'shiguang').glob('*.py')),*sorted((root/'static').glob('*.js')),*sorted((root/'static').glob('*.css'))]
    return {str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
report['backend_source_sha256']=hashes()
args.output.parent.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='metadata-browser-') as folder:
    core,fixture=prepare(folder,300,1000)
    from flask import Response
    from shiguang import library_facts,media_probe_jobs
    media=core.MEDIA/'metadata-qa';media.mkdir();video=media/'sample.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                    '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','3','-c:v','libx264','-threads','1',
                    '-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(video)],check=True,capture_output=True,timeout=60)
    original=hashlib.sha256(video.read_bytes()).hexdigest()
    core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa',?,'F metadata QA','done',?,?,?,?)",
           ('https://example.test/metadata-qa',json.dumps([str(video)]),json.dumps({'title':'F metadata QA','library':'Videos'}),time.time(),time.time()))
    jid=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
    mkv=media/'qa.mkv'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(video),'-f','lavfi','-i','sine=frequency=880:sample_rate=48000','-t','3',
                    '-map','0:v','-map','0:a','-map','1:a','-c','copy','-c:a:1','aac',
                    '-metadata:s:a:0','language=eng','-metadata:s:a:1','language=jpn',str(mkv)],check=True,timeout=30)
    for lang in ('en','zh'):
        (media/f'qa.{lang}.vtt').write_text(f'WEBVTT\n\n00:00:00.000 --> 00:00:02.900\nQA {lang}\n')
    mkv_hash=hashlib.sha256(mkv.read_bytes()).hexdigest()
    core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa',?,'F remux QA','done',?,?,?,?)",
           ('https://example.test/remux-qa',json.dumps([str(mkv)]),json.dumps({'title':'F remux QA','library':'Videos'}),time.time(),time.time()))
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    facts_stop=threading.Event();facts=library_facts.start_background(facts_stop)
    stop=threading.Event();probe_thread=None
    index=args.candidate_dir/'index.html' if args.candidate_dir else root/'index.html'
    report['frontend_index_sha256']=hashlib.sha256(index.read_bytes()).hexdigest()
    if args.candidate_dir:
        core.app.view_functions['index']=lambda:Response(index.read_bytes(),mimetype='text/html')
        ordinary=core.app.view_functions['static_file']
        def static_file(name):
            path=args.candidate_dir/'static'/name
            if path.is_file():return Response(path.read_bytes(),mimetype=mimetypes.guess_type(name)[0])
            return ordinary(name)
        core.app.view_functions['static_file']=static_file
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',0,core.app,threaded=True);server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start()
    url='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),headless=True,args=['--autoplay-policy=no-user-gesture-required','--mute-audio'])
            context=browser.new_context(viewport={'width':390,'height':900},service_workers='block');other=pw.request.new_context(base_url=url)
            try:
                assert context.request.post(url+'/api/login',data={'name':'performance-qa','password':'disposable-qa-password'}).ok
                assert other.post('/api/login',data={'name':'other','password':'disposable-qa-password'}).ok
                def detail(headers=None):
                    response=context.request.get(url+f'/api/jobs?only=1&ids={jid}',headers=headers)
                    assert response.ok,(response.status,response.text());return response.json()['jobs'][0]['media'][0]
                pending=detail();assert pending['metadata_state']=='pending' and pending['metadata'] is None
                page=context.new_page();page.on('pageerror',lambda error:report['errors'].append(str(error)))
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(url+'/') else route.abort())
                page.goto(url+'/?ui=next&space=library',wait_until='domcontentloaded')
                page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=60000)
                page.get_by_text('F metadata QA',exact=True).first.click()
                page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2',timeout=30000)
                page.evaluate('''()=>{window.__metadataVideo=document.querySelector('#watchBody video');__metadataVideo.muted=true;__metadataVideo.loop=true;return __metadataVideo.play();}''')
                page.wait_for_function('__metadataVideo.currentTime>0',timeout=15000)
                report['checks']['pending_metadata_does_not_block_original_playback']=True
                probe_thread=media_probe_jobs.start_background(stop)
                def ready():
                    deadline=time.monotonic()+30
                    while time.monotonic()<deadline:
                        item=detail()
                        if item['metadata_state']=='ready':return item
                        time.sleep(.25)
                    raise AssertionError('metadata did not become ready')
                first=ready();info=first['metadata']
                assert (info['video'][0]['codec'],info['audio'][0]['codec'])==('h264','aac')
                assert (info['video'][0]['width'],info['video'][0]['height'])==(160,90)
                assert abs(info['duration']-3)<.2 and 'path' not in info
                assert page.evaluate('__metadataVideo===document.querySelector("#watchBody video") && !__metadataVideo.paused && !__metadataVideo.error')
                report['checks']['background_populates_rich_cache_without_replacing_player']=True
                page.locator('#playbackSettings > summary').click()
                if args.preview:
                    from shiguang import board
                    page.evaluate('__metadataVideo.pause()')
                    with page.expect_response(lambda r:r.request.method=='POST' and '/preview?' in r.url):
                        page.get_by_role('button',name='画面预览').click()
                    preview=board.claim_task('qa-preview',['video_preview'])
                    assert preview
                    board.run_claimed(preview,'qa-preview')
                    slider=page.get_by_label('拖动预览，松开跳转')
                    slider.wait_for(timeout=30000)
                    slider.press('Home')
                    slider.press('ArrowRight')
                    page.wait_for_function('Math.abs(__metadataVideo.currentTime-.1)<.06')
                    assert page.locator('#videoPreview canvas').evaluate("c=>c.getContext('2d').getImageData(0,0,c.width,c.height).data.some((v,i)=>i%4!==3&&v>80)")
                    assert slider.evaluate("e=>e.getBoundingClientRect().right<=innerWidth")
                    report['checks']['preview_canvas_and_keyboard_seek']=True
                stop.set();probe_thread.join(10);assert not probe_thread.is_alive()
                before=video.stat();video.write_bytes(video.read_bytes());os.utime(video,ns=(before.st_atime_ns,before.st_mtime_ns))
                changed=detail();assert changed['metadata_state']=='pending' and changed['metadata'] is None and changed['file_version']!=first['file_version']
                stale=context.request.post(url+f'/api/jobs/{jid}/media-metadata/retry',data={'n':0,'file_version':first['file_version']})
                assert stale.status==409
                stop=threading.Event();probe_thread=media_probe_jobs.start_background(stop);second=ready()
                assert second['file_version']!=first['file_version']
                report['checks']['same_mtime_change_invalidates_then_rebuilds_and_old_retry_rejected']=True
                if args.health:
                    from playback_health_browser import check
                    page.evaluate('closeWatch()')
                    page.get_by_text('F metadata QA',exact=True).first.click()
                    check(page,context,report)
                page.evaluate('closeWatch()')
                from shiguang import board
                with page.expect_response(lambda r:r.request.method=='HEAD' and '/play/' in r.url and r.status==202,timeout=30000):
                    page.get_by_text('F remux QA',exact=True).first.click()
                assert page.locator('#remuxStatus').is_visible()
                assert page.locator('#watchBody video').get_attribute('src') is None
                task=board.claim_task('qa-browser',['browser_remux'])
                assert task
                board.run_claimed(task,'qa-browser')
                page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2',timeout=30000)
                assert page.locator('#remuxStatus').is_hidden()
                assert hashlib.sha256(mkv.read_bytes()).hexdigest()==mkv_hash
                report['checks']['mkv_pending_worker_ready_first_frame_original_unchanged']=True
                import requests
                from mac import compat_video
                from unittest.mock import patch
                page.evaluate("""()=>{const v=document.querySelector('#watchBody video');v.pause();v.currentTime=1.4;v.playbackRate=1.5;}""")
                if page.locator('#playbackSettings').get_attribute('open') is None:page.locator('#playbackSettings > summary').click()
                page.get_by_label('兼容版本音轨',exact=True).select_option('1')
                page.get_by_label('字幕语言',exact=True).select_option(index=3)
                page.wait_for_function("""()=>Array.from(document.querySelector('#watchBody video').textTracks).some(t=>t.mode==='showing' && t.cues?.[0]?.text==='QA zh')""",timeout=8000)
                page.locator('#playbackVersions button[data-height="720"]').click()
                page.get_by_text('等待 Mac 上线',exact=False).wait_for(timeout=15000)
                task=board.claim_task('qa-compat',['compat_video'])
                assert task and task['payload']['audio']==1
                with requests.Session() as session, patch.object(board,'COMPUTE_TOKEN','test-local'):
                    session.trust_env=False
                    session.headers['X-Compute-Token']='test-local'
                    result=compat_video.run(task,session,url,'qa-compat','ffmpeg',lambda:None)
                    assert board.complete_task(task['id'],'qa-compat',result,claim_token=task['claim_token'])
                for height in [720,0]:
                    if not height:page.locator('#playbackVersions button[data-height="0"]').click()
                    page.wait_for_function("""height=>{const v=document.querySelector('#watchBody video');return document.querySelector('#playbackVersions button[aria-pressed=true]')?.dataset.height===String(height) && v.readyState>=2 && v.paused && Math.abs(v.currentTime-1.4)<.25 && v.playbackRate===1.5;}""",arg=height,timeout=20000)
                    assert page.evaluate("""()=>Array.from(document.querySelector('#watchBody video').textTracks).some(t=>t.mode==='showing' && t.cues?.[0]?.text==='QA zh')""")
                    if height:
                        from array import array
                        stream=page.locator('#watchBody video').evaluate('v=>v.currentSrc')
                        data=context.request.get(stream).body()
                        pcm=subprocess.check_output(['ffmpeg','-nostdin','-v','error','-i','pipe:0','-vn','-ac','1','-ar','8000','-f','s16le','pipe:1'],input=data,timeout=20)
                        samples=array('h',pcm)[4000:12000]
                        hz=sum(a<=0<b for a,b in zip(samples,samples[1:]))
                        assert abs(hz-880)<10,hz
                        report['second_track_measured_hz']=hz
                report['checks']['subtitle_cues_survive_switch_and_second_audio_selected']=True
                report['checks']['compat_offline_then_switch_and_back_keeps_paused_position_and_speed']=True
                page.evaluate('closeWatch()')
                def check_tracks(title,expected_audio,expected_sub):
                    page.get_by_text(title,exact=True).first.click()
                    page.wait_for_function('document.querySelector("#watchBody video")?.readyState>=2',timeout=30000)
                    assert page.get_by_label('兼容版本音轨',exact=True).input_value()==expected_audio
                    assert page.get_by_label('字幕语言',exact=True).input_value()==expected_sub
                    page.evaluate('closeWatch()')
                check_tracks('F remux QA','1','2')
                report['checks']['reopen_restores_languages']=True
                token=context.request.post(url+'/api/privacy/unlock',data={'password':'disposable-qa-password'}).json()['token'];headers={'X-Privacy-Token':token}
                assert context.request.post(url+'/api/privacy/ids',headers=headers,data={'ids':[jid],'hidden':True}).ok
                assert context.request.post(url+'/api/privacy',headers=headers,data={'reveal':True}).ok
                assert detail(headers)['metadata_state']=='ready'
                assert context.request.post(url+'/api/privacy/lock',headers=headers).status==204
                denied=context.request.get(url+f'/api/jobs?only=1&ids={jid}',headers=headers)
                assert denied.status==403 and 'metadata' not in denied.text()
                assert context.request.get(url+f'/api/jobs?only=1&ids={jid}').json()['jobs']==[]
                assert other.get(f'/api/jobs?only=1&ids={jid}').json()['jobs']==[]
                assert other.post(f'/api/jobs/{jid}/media-metadata/retry',data={'n':0,'file_version':second['file_version']}).status==404
                report['checks']['normal_password_private_lock_and_foreign_retry_denials']=True
                report['checks']['original_bytes_unchanged']=hashlib.sha256(video.read_bytes()).hexdigest()==original
                core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:other','https://example.test/other-tracks','Other tracks QA','done',?,?,?,?)",
                       (json.dumps([str(mkv)]),json.dumps({'title':'Other tracks QA','library':'Videos'}),time.time(),time.time()))
                assert context.request.post(url+'/api/logout').ok
                assert context.request.post(url+'/api/login',data={'name':'other','password':'disposable-qa-password'}).ok
                page.reload(wait_until='domcontentloaded')
                page.wait_for_function('workspaceLoaded && !workspaceLoading',timeout=60000)
                check_tracks('Other tracks QA','0','-1')
                report['checks']['same_browser_second_account_defaults']=True
                report['passed']=all(report['checks'].values()) and not report['errors']
            finally:other.dispose();context.close();browser.close()
    except BaseException as error:report['passed']=False;report['failure']=repr(error);raise
    finally:
        server.shutdown();server_thread.join(10);stop.set();facts_stop.set()
        if probe_thread:probe_thread.join(35)
        facts.join(10)
        report['sources_unchanged_during_run']=report['backend_source_sha256']==hashes()
        report['passed']=report.get('passed',False) and report['sources_unchanged_during_run']
        args.output.write_text(json.dumps(report,indent=2)+'\n');core.DB.close()
assert report['passed']

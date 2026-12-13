#!/usr/bin/env python3
"""Loopback-only disposable application, media origin and real download children.

Controls exist only in this test executable. All state/media paths are temporary;
normal login and the real library, playback and progress routes remain in use.
"""
import argparse
import functools
import hashlib
import http.server
import json
import logging
import os
from pathlib import Path
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port',type=int,default=18793)
parser.add_argument('--jobs',type=int,default=3000)
parser.add_argument('--segments',type=int,default=100000)
parser.add_argument('--shared-reference',action='store_true',help='Seed an explicitly granted cross-account reference')
parser.add_argument('--ready',type=Path,required=True)
parser.add_argument('--storage-root',type=Path,default=Path('/tmp'),help='Existing isolated test storage parent')
args=parser.parse_args()
if not 1024<=args.port<=65535 or not 300<=args.jobs<=30000 or not 1000<=args.segments<=1000000:parser.error('invalid fixture bounds')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
from flask import g,jsonify,request
from werkzeug.serving import make_server
with tempfile.TemporaryDirectory(prefix='shiguang-load-',dir=args.storage_root) as temp:
    root=Path(temp)
    # Leave headroom for the owned playback/download jobs added during scenarios.
    print(json.dumps({'stage':'seeding','jobs':args.jobs,'segments':args.segments}),flush=True)
    core,fixture=prepare(root,args.jobs,args.segments,other_owner_fraction=.12,shared_reference=args.shared_reference)
    from shiguang import browse_index,search_index,resource_budget,library_facts
    media=core.MEDIA/'synthetic-origin';media.mkdir()
    video=media/'sample.mp4'
    subprocess.run(['nice','-n','19','ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=1920x1080:rate=24',
                    '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','12','-c:v','libx264','-threads','1',
                    '-preset','ultrafast','-pix_fmt','yuv420p','-b:v','4M','-g','24','-c:a','aac','-movflags','+faststart',str(video)],
                   check=True,capture_output=True,timeout=180)
    subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(video),'-c','copy','-hls_time','1','-hls_list_size','0',str(media/'sample.m3u8')],
                   check=True,capture_output=True,timeout=60)
    # Complete the ordinary search index once. The stress index writer below
    # exercises real incremental FTS maintenance, never resets a live index.
    for name in search_index.TABLES:
        while not search_index.status()[name]['ready']:
            search_index.build_batch(core.DB,name,limit=256)
    core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES(?,?,?,'done',?,?,?,?)",
           ('user:performance-qa','https://example.test/playback-fixture','1080p synthetic playback',json.dumps([str(video)]),
            json.dumps({'library':'Videos','title':'1080p synthetic playback'}),time.time(),time.time()))
    playback_id=core.q('SELECT MAX(id) id FROM jobs',one=True)['id']
    # Populate media-probe cache before navigation timings, as for an ingested file.
    from shiguang import library
    library.probe_of(str(video))
    while not browse_index.state()['ready']:browse_index.build_batch()
    print(json.dumps({'stage':'library_facts'}),flush=True)
    facts_started=time.monotonic()
    while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
    fixture['library_facts']={**library_facts.state(),'build_seconds':time.monotonic()-facts_started}
    facts_stop=threading.Event();facts_thread=library_facts.start_background(facts_stop)
    browse_stop=threading.Event();browse_thread=browse_index.start_background(browse_stop)
    origin_lock=threading.Lock();origin_stats={'fragments':0,'bytes':0,'active':0,'peak':0}
    class Origin(http.server.SimpleHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_GET(self):
            if self.path not in ('/sample.m3u8','/sample.mp4') and not __import__('re').fullmatch(r'/sample\d+\.ts',self.path):
                self.send_error(404);return
            fragment=self.path.endswith('.ts')
            if fragment:
                with origin_lock:origin_stats['active']+=1;origin_stats['peak']=max(origin_stats['peak'],origin_stats['active'])
                time.sleep(.05)  # deterministic simulated origin RTT, separate from client-to-Pi RTT
            try:super().do_GET()
            finally:
                if fragment:
                    with origin_lock:origin_stats['active']-=1;origin_stats['fragments']+=1
        def copyfile(self,source,output):
            # Per-connection 16Mbps controlled origin; real TCP, media and disk writes.
            while chunk:=source.read(32768):
                output.write(chunk)
                with origin_lock:origin_stats['bytes']+=len(chunk)
                time.sleep(len(chunk)/(2*1024*1024))
    origin=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Origin,directory=str(media)))
    threading.Thread(target=origin.serve_forever,daemon=True).start()
    origin_url='http://127.0.0.1:'+str(origin.server_port)
    state_lock=threading.Lock();children=[];scenario={'running':False};index_stop=threading.Event();index_thread=None
    index_stats={'batches':0,'rows':0,'errors':0,'deferred':0,'cancelled_batches':0}
    resources=[];resource_stop=threading.Event()
    def index_loop(stop):
        db=sqlite3.connect(core.DB_PATH,timeout=2);db.execute('PRAGMA synchronous=NORMAL')
        db.set_progress_handler(lambda:int(stop.is_set()),1000)
        cursor=0
        try:
            while not stop.is_set():
                if resource_budget.defer_nonurgent('search'):
                    index_stats['deferred']+=1;stop.wait(.5);continue
                try:
                    ids=list(range(cursor+1,min(cursor+257,args.segments+1)))
                    db.executemany('UPDATE seg SET text=? WHERE id=?',[(f'Synthetic transcript sentence {i%100} revision {index_stats["batches"]}',i) for i in ids]);db.commit()
                    index_stats['batches']+=1;index_stats['rows']+=len(ids);cursor=(cursor+256)%args.segments
                except sqlite3.Error:
                    db.rollback()
                    if stop.is_set():index_stats['cancelled_batches']+=1;break
                    index_stats['errors']+=1
                stop.wait(.1)
        finally:db.close()
    def resource_loop():
        previous=None
        while not resource_stop.is_set():
            try:
                total,idle,wait,memory=resource_budget.counters()
                item={'time':time.time(),'memory_kib':memory}
                if previous:
                    delta=max(1,total-previous[0]);item.update(busy=max(0,1-(idle-previous[1]+wait-previous[2])/delta),iowait=max(0,(wait-previous[2])/delta))
                previous=(total,idle,wait)
                with state_lock:
                    if scenario.get('running'):resources.append(item)
            except (OSError,ValueError):pass
            resource_stop.wait(5)
    threading.Thread(target=resource_loop,daemon=True).start()
    budget_stop=threading.Event();resource_budget.start_background(budget_stop)
    def child_stats():
        result=[]
        for item in children:
            path=item['directory']/'stats.json'
            try:stats=json.loads(path.read_text())
            except (FileNotFoundError,json.JSONDecodeError):stats={}
            result.append({'id':item['id'],'exit_code':item['process'].poll(),**stats})
        return result
    def stop_scenario():
        for item in children:(item['directory']/'stop').touch()
        index_stop.set()
        for item in children:
            try:item['process'].wait(timeout=20)
            except subprocess.TimeoutExpired:
                item['process'].terminate()
                try:item['process'].wait(timeout=5)
                except subprocess.TimeoutExpired:item['process'].kill();item['process'].wait()
            item['log'].close()
        if index_thread:index_thread.join(timeout=15)
        stopped=not index_thread or not index_thread.is_alive()
        scenario['running']=not stopped;scenario['stop_pending']=not stopped;scenario['ended']=time.time()
        return stopped
    def snapshot():
        with state_lock:
            counts=core.q("SELECT COUNT(*) total,COUNT(CASE WHEN owner='user:other' THEN 1 END) other_count FROM jobs",one=True)
            library_counts={**dict(counts),'other_owner_fraction':counts['other_count']/max(1,counts['total']),
                            'database_bytes':sum(path.stat().st_size for path in (Path(core.DB_PATH),Path(str(core.DB_PATH)+'-wal')) if path.exists())}
            return {'fixture':True,'scenario':dict(scenario),'downloads':child_stats(),'index':{**index_stats,'running':bool(index_thread and index_thread.is_alive())},
                    'origin':dict(origin_stats),'resources':list(resources),'playback_id':playback_id,'library':library_counts,'library_facts':library_facts.state()}
    fixture.update(fixture=True,load_fixture=True,pid=os.getpid(),playback_id=playback_id,search_index=search_index.status(),
                   harness_sha256={name:hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in ('load_environment.py','load_download_child.py','performance_fixture.py')},
                   runtime={'os':platform.system(),'architecture':platform.machine(),'python':platform.python_version(),
                            'sqlite':sqlite3.sqlite_version,'cpu_count':os.cpu_count()},
                   media={'width':1920,'height':1080,'seconds':12,'bytes':video.stat().st_size,'sha256':hashlib.sha256(video.read_bytes()).hexdigest()},
                   source_sha256={str(p.relative_to(Path(__file__).resolve().parents[1])):hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in [Path(__file__).resolve().parents[1]/'index.html',*sorted((Path(__file__).resolve().parents[1]/'shiguang').glob('*.py')),
                                            *sorted((Path(__file__).resolve().parents[1]/'static').glob('*.js')),
                                            *sorted((Path(__file__).resolve().parents[1]/'static').glob('*.css'))]})
    @core.app.get('/api/performance_fixture/status')
    def fixture_status():return jsonify(fixture)
    @core.app.get('/api/load_fixture/status')
    def status():
        if g.owner!='user:performance-qa':return '',403
        return jsonify(snapshot())
    @core.app.post('/api/load_fixture/scenario')
    def start():
        global index_thread,index_stop
        if g.owner!='user:performance-qa':return '',403
        body=request.get_json(silent=True) or {}
        tasks=body.get('tasks');fragments=body.get('fragments');seconds=body.get('seconds',180)
        if type(tasks)is not int or tasks not in (0,1,2,4) or type(fragments)is not int or fragments not in (2,4,8) or type(seconds)is not int or not 10<=seconds<=7200:return '',400
        if scenario.get('running'):return jsonify(error='scenario already running'),409
        children.clear();resources.clear();index_stats.update(batches=0,rows=0,errors=0,deferred=0,cancelled_batches=0)
        origin_stats.update(fragments=0,bytes=0,active=0,peak=0)
        generation=int(scenario.get('generation',0))+1
        scenario.clear();scenario.update(running=True,generation=generation,tasks=tasks,fragments=fragments,started=time.time(),seconds=seconds,index=bool(body.get('index')))
        for number in range(tasks):
            core.q("INSERT INTO jobs(owner,url,title,status,created,updated) VALUES(?,?,?,'queued',?,?)",('user:performance-qa',f'https://example.test/load/{generation}/{number}',f'Load transfer {number}',time.time(),time.time()))
            jid=core.q('SELECT MAX(id) id FROM jobs',one=True)['id'];directory=root/f'child-{generation}-{number}';directory.mkdir();log=open(directory/'child.log','w')
            env={**os.environ,'DOWNLOAD_WORKERS':str(tasks),'DOWNLOAD_FRAGMENT_LIMIT':str(fragments),'YTDLP_EXITS':''}
            process=subprocess.Popen(['nice','-n','10',sys.executable,str(Path(__file__).with_name('load_download_child.py')),str(jid),origin_url,str(directory),str(seconds)],env=env,stdout=log,stderr=log)
            children.append({'id':jid,'process':process,'directory':directory,'log':log})
        index_stop=threading.Event();index_thread=None
        if body.get('index'):
            index_thread=threading.Thread(target=index_loop,args=(index_stop,),daemon=True);index_thread.start()
        return jsonify(snapshot())
    @core.app.post('/api/load_fixture/stop')
    def stop():
        if g.owner!='user:performance-qa':return '',403
        stopped=stop_scenario();return jsonify(snapshot()),200 if stopped else 503
    @core.app.post('/api/performance_fixture/shutdown')
    def shutdown():
        if g.owner!='user:performance-qa':return '',403
        threading.Thread(target=server.shutdown,daemon=True).start();return '',204
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',args.port,core.app,threaded=True)
    def terminate(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,terminate);signal.signal(signal.SIGINT,terminate)
    args.ready.write_text(json.dumps(fixture,indent=2));print(json.dumps({'ready':True,'pid':os.getpid(),'port':args.port}),flush=True)
    try:server.serve_forever()
    finally:
        stop_scenario();resource_stop.set();budget_stop.set();browse_stop.set();facts_stop.set()
        facts_thread.join(15);browse_thread.join(15)
        if facts_thread.is_alive() or browse_thread.is_alive():raise RuntimeError('background index did not stop; refusing to close its database')
        origin.shutdown();origin.server_close();server.server_close();core.DB.close();args.ready.unlink(missing_ok=True)

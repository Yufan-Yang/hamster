#!/usr/bin/env python3
"""Compile and time real scoped SQL against the explicitly named synthetic backup."""
import argparse,hashlib,json,os,sqlite3,sys,time
from pathlib import Path
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--db',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
path=args.db.resolve();assert path.name=='test.db' and path.parent.name.startswith('shiguang-query-') and path.is_relative_to('/mnt/disk1')
os.environ.update(DB_PATH=str(path),STATE_DIR='/tmp/shiguang-query-plan-state',MEDIA_ROOT='/tmp/shiguang-query-plan-media',GRABBER_PASSWORD='',COMPUTE_TOKEN='qa-only',LLM_API_KEY='',TELEGRAM_BOT_TOKEN='')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from flask import g
from shiguang import core,library_query,read_connection
core.DB=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);core.DB.row_factory=sqlite3.Row;core.app.secret_key='synthetic-diagnostic-only-not-a-production-key'
device=core.DB.execute("SELECT id FROM devices WHERE user='performance-qa' LIMIT 1").fetchone()[0]
original=core.q;captured=[]
def capture(sql,params=(),one=False):
    if sql.startswith('WITH visible AS'):
        db=read_connection.connection() or core.DB
        combined='stats.anchor_present _anchor_present' in sql
        kind='combined' if combined else ('count' if 'SELECT COUNT(*)' in sql else 'page')
        captured.append({'sql':sql,'params':params,'plan':[tuple(row) for row in db.execute('EXPLAIN QUERY PLAN '+sql,params)],'kind':kind})
        return [{'_total':0,'_anchor_present':1,'job_id':None}] if combined else ((30000,) if kind=='count' else [])
    return original(sql,params,one)
core.q=capture
now=time.time();cases={
 'common':{'text':'Synthetic transcript'},'medium':{'text':'Synthetic transcript sentence 42'},
 'title':{'text':'Standalone'},'absent':{'text':'NoMatchingQaNeedle'},
 'author':{'author':['Author 7'],'subtitles':True,'watch':['unwatched']},
 'ranges':{'type':['video','unknown'],'size':{'max':10485760,'unknown':True},'duration':{'min':0,'unknown':True}},
 'tags_empty':{'added':{'min':now-30*86400},'recent_days':30,'tags':['education']},
 'watch':{'subtitles':True,'watch':['unwatched']}}
fields={'author':'author','ranges':'size','tags_empty':'added','watch':'duration'}
report={'scope':'read-only real SQL compilation and isolated statement timings; synthetic identity only for internal compiler, not HTTP/auth acceptance','db':str(path),'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'query_sha256':hashlib.sha256(Path('shiguang/library_query.py').read_bytes()).hexdigest(),'cases':{}}
try:
 for name,filters in cases.items():
    captured.clear();rule={'version':1,'filters':filters,'sort':{'field':fields.get(name,'added'),'direction':'asc' if name in fields else 'desc'}}
    start=time.monotonic()
    with core.app.test_request_context('/api/library/query',method='POST',json={'rule':rule,'limit':30}):
        g.user='performance-qa';g.owner='user:performance-qa';g.admin=False;g.device=device
        library_query.listing()
    compiled=time.monotonic()-start;statements=[]
    for captured_query in captured:
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('PRAGMA cache_size=-2048')
        started=time.monotonic();steps=[0]
        def progress():steps[0]+=1000;return int(time.monotonic()-started>3)
        db.set_progress_handler(progress,1000)
        try:
            rows=db.execute(captured_query['sql'],captured_query['params']).fetchall();error=None
            result=rows[0]['_total'] if captured_query['kind']=='combined' else (rows[0][0] if captured_query['kind']=='count' else len(rows))
        except sqlite3.OperationalError as exc:error=str(exc);result=None
        finally:db.close()
        statements.append({**captured_query,'seconds':time.monotonic()-started,'approx_vm_steps':steps[0],'result_count':result,'page_ids':[row['job_id'] for row in rows if row['job_id'] is not None] if not error and captured_query['kind']=='combined' else None,'error':error})
    report['cases'][name]={'predicate_compile_seconds':compiled,'statements':statements}
    args.output.write_text(json.dumps(report,indent=2)+'\n');print(name,[(item['kind'],round(item['seconds'],3),item['approx_vm_steps'],item['error']) for item in statements],flush=True)
finally:core.DB.close()

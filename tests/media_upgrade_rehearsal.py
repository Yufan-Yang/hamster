"""Run old -> upgraded -> old -> upgraded against one synthetic DB, never restore it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def exercise(stage):
    sys.path.insert(0,os.getcwd())
    from shiguang import core, web
    assert core.DB_PATH.parent == Path(os.environ['STATE_DIR'])
    core.app.config.update(TESTING=True,SECRET_KEY='regression-only')
    core.init_db(reset=True)
    db=core.DB
    q=db.execute
    now=time.time()
    if stage==0:
        q("INSERT INTO users(name,pw,admin,created) VALUES('qa','',0,?)",(now,))
        q("INSERT INTO devices(id,user,ip,seen) VALUES(?,'qa','127.0.0.1',?)",('a'*32,now))
        q("INSERT INTO jobs(owner,url,title,status,created,updated) VALUES('user:other','https://example.test/other','other','done',?,?)",(now,now))
        q("INSERT INTO jobs(owner,url,title,status,created,updated) VALUES('user:qa','https://example.test/private','private','done',?,?)",(now,now))
        q("INSERT INTO privacy(owner,ids) VALUES('user:qa',?)",(json.dumps([q('SELECT last_insert_rowid()').fetchone()[0]]),))
    if stage in (1,3):
        assert 'capture_id' in [r[1] for r in q('PRAGMA table_info(notes)')]
    url=f'https://example.test/{stage}'
    jid=q("""INSERT INTO jobs(owner,url,key,status,title,analysis,files,created,updated)
            VALUES('user:qa',?,?,'done',?,'{}','[]',?,?)""",(url,core.link_key(url),f'lesson-{stage}',now,now)).lastrowid
    q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,1,'caption',?)",(jid,f'caption-{stage}'))
    q("INSERT INTO watch(owner,job_id,part,pos,dur,updated) VALUES('user:qa',?,0,12,100,?)",(jid,now))
    q("INSERT INTO notes(owner,text,created,updated) VALUES('user:qa',?,?,?)",(f'note-{stage}',now,now))
    if stage==1:
        q("UPDATE notes SET capture_id='upgrade-write' WHERE text='note-1'")
    if stage==2:
        q("UPDATE jobs SET title='edited-on-rollback' WHERE title='lesson-1'")
        q("UPDATE watch SET pos=40 WHERE job_id=(SELECT id FROM jobs WHERE title='lesson-0')")
    db.commit()
    if stage in (1,3):
        from shiguang import browse_index,library_facts
        for _ in range(4):
            browse_index.build_batch()
            library_facts.build_batch()
        if stage==3:
            assert q("SELECT capture_id FROM notes WHERE text='note-1'").fetchone()[0]=='upgrade-write'
            assert q("SELECT pos FROM watch WHERE job_id=(SELECT id FROM jobs WHERE title='lesson-0')").fetchone()[0]==40
    client=core.app.test_client()
    client.set_cookie(web.DEVICE_COOKIE,'a'*32)
    with client.session_transaction() as session:
        session['user']='qa'
    expected={f'lesson-{i}' for i in range(stage+1)}
    if stage>=2:
        expected.remove('lesson-1')
        expected.add('edited-on-rollback')
    paths=['/api/jobs?compact=1']
    if stage in (1,3):
        paths.append('/api/jobs?compact=1&defer_metadata=1&browse=1')
    for path in paths:
        response=client.get(path)
        assert response.status_code==200,(path,response.status_code)
        actual=[r['title'] for r in response.json['jobs']]
        assert len(actual)==len(expected) and set(actual)==expected,actual
    assert [r[0] for r in q('SELECT text FROM notes ORDER BY id')]==[f'note-{i}' for i in range(stage+1)]
    assert [r[0] for r in q("SELECT text FROM seg WHERE kind='job' ORDER BY ref")]==[f'caption-{i}' for i in range(stage+1)]
    assert q('PRAGMA integrity_check').fetchone()[0]=='ok'
    assert not list(q('PRAGMA foreign_key_check'))
    summary=dict(stage=stage,version=q('PRAGMA user_version').fetchone()[0],visible=len(expected),paths=paths,
                 notes=stage+1,integrity='ok',foreign_key_errors=0,tables=q("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0])
    db.close()
    print(json.dumps(summary))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--old',type=Path,required=True)
    parser.add_argument('--new',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    report=dict(passed=False,stages=[],runner=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    with tempfile.TemporaryDirectory(prefix='upgrade-rehearsal-') as folder:
        root=Path(folder)
        (root/'media').mkdir()
        for stage,directory in enumerate([args.old,args.new,args.old,args.new]):
            env=dict(PATH=os.environ['PATH'],HOME=folder,STATE_DIR=folder,DB_PATH=str(root/'db'),
                     MEDIA_ROOT=str(root/'media'),COMPUTE_TOKEN='qa-only',PYTHONDONTWRITEBYTECODE='1')
            command=f"import runpy;runpy.run_path({str(Path(__file__).resolve())!r})['exercise']({stage})"
            child=subprocess.run([sys.executable,'-c',command],cwd=directory,env=env,capture_output=True,text=True,timeout=120)
            result=dict(code=child.returncode,source={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (directory/'shiguang').glob('*.py')})
            if child.returncode:
                result['error']=child.stderr[-1600:]
            else:
                result.update(json.loads(child.stdout.splitlines()[-1]))
            report['stages'].append(result)
            report['passed']=stage==3 and child.returncode==0
            args.output.write_text(json.dumps(report,indent=2))
            if child.returncode:
                sys.exit(child.stderr[-1200:])
            print(stage,result['version'],result['visible'],result['integrity'])

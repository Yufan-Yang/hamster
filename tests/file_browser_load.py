"""Normal-login HTTP warm lookup and crash recovery against disposable files."""
import hashlib,json,math,os,sqlite3,sys,tempfile,threading,time,subprocess
from pathlib import Path
import requests
from werkzeug.serving import make_server,WSGIRequestHandler
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def interrupt(path,rid):
    from shiguang import file_index
    db=sqlite3.connect(path)
    assert file_index.scan_batch(db,rid)=='scanning'
    assert file_index.scan_batch(db,rid)=='scanning'
    os._exit(72)


def measure(output):
    class Quiet(WSGIRequestHandler):
        def log_request(self,*args,**kwargs):pass
    def hashes():
        return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in
                [Path(__file__),*Path('shiguang').glob('*.py'),*Path('static').glob('*.js'),Path('index.html')]}
    report=dict(passed=False,scope='loopback HTTP only; 100k synthetic files, 10k per folder',hashes=hashes(),rounds=[])
    def save():Path(output).write_text(json.dumps(report,indent=2))
    os.environ['GRABBER_FILE_ROOTS']='{"qa":"performance-qa"}'
    with tempfile.TemporaryDirectory(dir=os.environ.get('QA_DISK'),prefix='sg-file-check-') as tmp:
        core,_=prepare(tmp,3000,100000)
        from shiguang import file_browser,file_links,file_index
        folder=core.MEDIA/'Files'/'qa'
        start=time.monotonic()
        for n in range(10):
            child=folder/str(n)
            child.mkdir(parents=True)
            for i in range(10000):(child/f'样本 {i:05}.txt').touch()
        report['create_seconds']=time.monotonic()-start
        rid,=file_browser.sync_roots(core.DB)
        start=time.monotonic()
        crash=subprocess.run([sys.executable,__file__,'interrupt',str(core.DB_PATH),rid])
        assert crash.returncode==72
        report['checkpoint']=core.DB.execute("SELECT after_name FROM file_scan WHERE after_name!=''").fetchone()[0]
        while file_index.scan_batch(core.DB,rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        report['scan_seconds']=time.monotonic()-start
        counts=core.DB.execute("SELECT count(*),count(distinct rel) FROM file_nodes WHERE directory=0 AND state='available'").fetchone()
        assert tuple(counts)==(100000,100000)
        report['counts']=list(counts)
        server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base=f'http://127.0.0.1:{server.server_port}'
        url=base+'/api/files/'+rid
        session=requests.Session()
        session.trust_env=False
        try:
            assert session.post(base+'/api/login',json={'name':'performance-qa','password':'disposable-qa-password'},timeout=10).ok
            dirs=session.get(url,timeout=10).json()['items']
            assert len(dirs)==10
            for cycle in range(3):
                samples=[]
                errors=[]
                for n in range(105):
                    parent=dirs[(cycle+n)%10]['id']
                    start=time.monotonic()
                    try:
                        response=session.get(url,params=dict(parent=parent),timeout=10)
                        rows=response.json()['items']
                        assert len(rows)==100 and [r['name'] for r in rows]==[f'样本 {j:05}.txt' for j in range(100)]
                        ms=(time.monotonic()-start)*1000
                    except Exception as error:
                        errors.append([n,type(error).__name__])
                        ms=10000
                    samples.append(ms)
                ordered=sorted(samples[5:])
                report['rounds'].append(dict(warmup=samples[:5],measurements=samples[5:],errors=errors,
                        p50=ordered[49],p95=ordered[math.ceil(.95*len(ordered))-1],maximum=max(ordered)))
                save()
            report['stable']=report['hashes']==hashes()
            report['passed']=report['stable'] and all(not r['errors'] and r['p95']<=1000 for r in report['rounds'])
            assert report['passed']
        finally:
            server.shutdown()
            core.DB.close()
            save()


if __name__=='__main__':
    if sys.argv[1]=='interrupt':interrupt(*sys.argv[2:])
    else:measure(sys.argv[1])

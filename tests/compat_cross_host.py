"""Loopback-only disposable Pi fixture and Mac HTTP client, connected over SSH."""
import hashlib,json,shutil,sys,tempfile,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def serve():
    from performance_fixture import prepare
    from werkzeug.serving import make_server,WSGIRequestHandler
    class Quiet(WSGIRequestHandler):
        def log_request(self,*args,**kwargs):pass
    files=json.loads(Path('manifest.json').read_text())
    assert all(sha(Path(k))==v for k,v in files.items())
    with tempfile.TemporaryDirectory() as root:
        core,_=prepare(root,300,1000)
        source=core.MEDIA/'cross.mp4'
        shutil.copyfile('sg-f4-source.mp4',source)
        before=sha(source)
        core.q("INSERT INTO jobs(owner,url,title,status,files,analysis,created,updated) VALUES('user:performance-qa','https://example.test/f4','Cross','done',?,'{}',?,?)",(json.dumps([str(source)]),time.time(),time.time()))
        jid=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
        from shiguang import library
        from flask import jsonify
        import threading
        stop=threading.Event()
        @core.app.get('/api/qa/f4')
        def info():
            return jsonify(jid=jid,source=sha(source),parts=len(list(library.PLAY_CACHE.rglob('*.part'))))
        @core.app.post('/api/qa/stop')
        def close():
            stop.set()
            return jsonify(ok=True)
        server=make_server('127.0.0.1',18794,core.app,threaded=True,request_handler=Quiet)
        thread=threading.Thread(target=server.serve_forever)
        thread.start()
        print('ready',flush=True)
        stop.wait(600)
        server.shutdown()
        thread.join()
        assert before==sha(source) and all(sha(Path(k))==v for k,v in files.items())
        print('source stable',len(files),flush=True)

def run():
    import requests,subprocess
    from mac import compat_video
    base='http://127.0.0.1:18894'
    user=requests.Session()
    class Worker(requests.Session):
        def post(self,url,**kwargs):
            response=super().post(url,**kwargs)
            if url.endswith('/compat'):
                response.raise_for_status()
                chunks.append(response.json()['received'])
                if interrupt:
                    raise ConnectionAbortedError()
            return response
    worker=Worker()
    worker.trust_env=user.trust_env=False
    worker.headers['X-Compute-Token']='qa-only'
    def call(route,**body):
        r=worker.post(base+'/api/tasks/'+route,json=dict(worker='qa-cross',**body),timeout=20)
        r.raise_for_status()
        return r.json()
    def info():return user.get(base+'/api/qa/f4',timeout=10).json()
    assert user.post(base+'/api/login',json=dict(name='performance-qa',password='disposable-qa-password')).ok
    first=info()
    assert first['source']==sha(Path('/tmp/sg-f4-source.mp4'))
    media=user.get(base+'/api/jobs?only=1&ids='+str(first['jid'])).json()['jobs'][0]['media'][0]
    url=base+media['src'].replace('?','/compat?')+'&height=720'
    assert user.post(url).json()['state']=='offline'
    attempts=[]
    for interrupt in (True,False):
        task=call('claim',caps=['compat_video'])['task']
        token=task['claim_token']
        prefix=str(task['id'])+'/'
        chunks=[]
        def beat():assert call(prefix+'heartbeat',claim_token=token)['ok']
        try:
            result=compat_video.run(task,worker,base,'qa-cross','ffmpeg',beat)
        except ConnectionAbortedError:
            assert interrupt and chunks==[compat_video.BLOCK] and info()['parts']==1
            assert user.get(url+'&stream=1').status_code==404
            assert call(prefix+'release',claim_token=token)['ok']
            assert worker.get(base+'/api/tasks/'+prefix+'compat?worker=qa-cross',headers={'X-Task-Claim':token}).status_code==404
        else:
            assert not interrupt and len(chunks)>1
            call(prefix+'done',claim_token=token,result=result)
        attempts.append(chunks)
    assert user.get(url).json()['state']=='ready'
    final=info()
    assert final['parts']==0 and final['source']==first['source']
    data=user.get(url+'&stream=1').content
    assert len(data)==attempts[-1][-1]
    probe=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json','pipe:0'],input=data))
    codecs=[s['codec_name'] for s in probe['streams']]
    assert codecs==['h264','aac']
    print(json.dumps(dict(acknowledged_bytes=attempts,codecs=codecs,source=first['source'],partials=final['parts'],passed=True)))
    user.post(base+'/api/qa/stop').raise_for_status()

if __name__=='__main__':
    (serve if sys.argv[1]=='serve' else run)()

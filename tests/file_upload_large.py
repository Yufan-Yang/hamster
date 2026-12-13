"""5 GB loopback upload, three transport interruptions and full readback."""
import hashlib,json,os,socket,sys,tempfile,threading,time,uuid
from pathlib import Path
import requests
from werkzeug.serving import make_server,WSGIRequestHandler
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare


def run(output):
    class Quiet(WSGIRequestHandler):
        def log_request(self,*args,**kwargs):pass
    report={'passed':False,'offsets':[],'breaks':[]}
    def save():
        Path(output).write_text(json.dumps(report,indent=2))
    def verify():
        manifest=json.loads(Path('manifest.json').read_text())
        assert all(hashlib.sha256(Path(k).read_bytes()).hexdigest()==v for k,v in manifest.items())
        return manifest
    report['manifest']=verify()
    os.environ.update(GRABBER_FILE_ROOTS='{"qa":"performance-qa"}',GRABBER_FILE_OPERATIONS='upload')
    with tempfile.TemporaryDirectory(dir=os.environ['QA_DISK'],prefix='sg-upload-') as tmp:
        core,_=prepare(tmp,300,1000)
        from shiguang import file_browser,file_index,file_links,file_uploads
        folder=core.MEDIA/'Files'/'qa'
        folder.mkdir(parents=True)
        rid,=file_browser.sync_roots(core.DB)
        while file_index.scan_batch(core.DB,rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        stop=threading.Event()
        checker=threading.Thread(target=file_uploads.check_loop,args=(stop,),daemon=True)
        checker.start()
        server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base=f'http://127.0.0.1:{server.server_port}'
        url=base+'/api/files/'+rid+'/uploads/'+uuid.uuid4().hex
        def login():
            session=requests.Session()
            session.trust_env=False
            session.cookies.update(cookies)
            return session
        cookies={}
        client=login()
        try:
            assert client.post(base+'/api/login',json={'name':'performance-qa','password':'disposable-qa-password'},timeout=10).ok
            cookies=client.cookies.copy()
            size=5_000_000_000
            start=time.monotonic()
            info=client.post(url,json=dict(size=size,name='large.bin'),timeout=180).json()
            block=info['block']
            assert block==5_000_000 and info['offset']==0
            stream=hashlib.sha256()
            hashes=[]
            seed=os.urandom(block-8)
            for offset in range(0,size,block):
                data=offset.to_bytes(8,'big')+seed
                sha=hashlib.sha256(data).hexdigest()
                headers={'Upload-Offset':str(offset),'X-Chunk-SHA256':sha}
                if offset in (size//10,size//2,size*95//100):
                    req=client.prepare_request(requests.Request('PUT',url,data=data,headers=headers))
                    raw='PUT '+req.path_url+' HTTP/1.1\r\nHost: 127.0.0.1:'+str(server.server_port)+'\r\n'
                    raw+=''.join(f'{k}: {v}\r\n' for k,v in req.headers.items())+'\r\n'
                    with socket.create_connection(('127.0.0.1',server.server_port),timeout=10) as sock:
                        sock.sendall(raw.encode()+data[:123456])
                        sock.shutdown(socket.SHUT_WR)
                        status=sock.recv(128).split(b' ')[1]
                        assert status==b'400',status
                    client.close()
                    client=login()
                    resume=client.get(url,timeout=10).json()
                    assert resume['offset']==offset and resume['hashes']==hashes
                    report['breaks'].append(dict(confirmed=offset,partial=123456,resumed=resume['offset'],http=int(status)))
                    save()
                reply=client.put(url,headers=headers,data=data,timeout=90)
                assert reply.ok,reply.text
                assert reply.json()==dict(offset=offset+block,sha=sha)
                hashes.append(sha)
                stream.update(data)
                report['offsets'].append(offset)
                if len(hashes)%25==0:save()
            report['source']=stream.hexdigest()
            begin=time.monotonic()
            reply=client.post(url,json=dict(finish=True,sha=stream.hexdigest()),timeout=10)
            report['submit_seconds']=time.monotonic()-begin
            assert reply.status_code==202,reply.text
            result=reply.json()
            report['checks']=[]
            while result['state']=='checking':
                assert time.monotonic()-begin<900
                report['checks'].append(result['checked'])
                save()
                time.sleep(2)
                result=client.get(url,timeout=10).json()
            assert result['state']=='done',result
            assert report['checks']==sorted(report['checks'])
            report['result']=result['sha']
            target=folder/'large.bin'
            with target.open('rb') as handle:
                report['readback']=hashlib.file_digest(handle,'sha256').hexdigest()
            assert report['source']==report['result']==report['readback'] and target.stat().st_size==size
            assert result['state']=='done' and result['hashes']==hashes and len(set(report['offsets']))==1000
            assert client.get(base+'/api/files/'+rid,timeout=10).json()['items'][0]['size']==size
            report['seconds']=time.monotonic()-start
            report['passed']=verify()==report['manifest']
        finally:
            save()
            client.close()
            server.shutdown()
            stop.set()
            file_uploads._wake.set()
            checker.join(timeout=30)
            assert not checker.is_alive()
            core.DB.close()


if __name__=='__main__':run(sys.argv[1])

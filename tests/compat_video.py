"""Isolated HTTP Mac worker handoff with real ffmpeg and fresh test credentials."""
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
import shutil
import threading
import unittest
from unittest.mock import patch
import requests
from werkzeug.serving import make_server, WSGIRequestHandler
import playback_cache as fixtures
from shiguang import board,core
from mac import compat_video


class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):
        pass


class Compatibility(unittest.TestCase):
    client=fixtures.PlaybackCacheTests.client
    job=fixtures.PlaybackCacheTests.job
    collection=fixtures.PlaybackCacheTests.collection
    setUpClass=classmethod(fixtures.PlaybackCacheTests.setUpClass.__func__)

    def setUp(self):
        fixtures.PlaybackCacheTests.setUp(self)
        token=patch.object(board,'COMPUTE_TOKEN','disposable-test')
        token.start()
        self.addCleanup(token.stop)
        item=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        self.url=item['src'].replace('?','/compat?')+'&height='
        self.http=requests.Session()
        self.http.trust_env=False
        self.http.headers['X-Compute-Token']='disposable-test'
        self.addCleanup(self.http.close)
        server=make_server('127.0.0.1',0,core.app,threaded=True,request_handler=Quiet)
        self.base=f'http://127.0.0.1:{server.server_port}'
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def test_real_profiles_and_range(self):
        for height in ('720','1080'):
            url=self.url+height
            for _ in range(3):
                self.assertIn(self.alice.post(url).json['state'],('offline','queued'))
            task=board.claim_task('qa-mac',['compat_video'])
            self.assertIsNotNone(task)
            self.assertIsNone(board.claim_task('qa-other',['compat_video']))
            result=compat_video.run(task,self.http,self.base,'qa-mac',shutil.which('ffmpeg'),lambda:None)
            self.assertTrue(board.complete_task(task['id'],'qa-mac',result,claim_token=task['claim_token']))
            self.assertEqual(self.alice.get(url).json['state'],'ready')
            resp=self.alice.get(url+'&stream=1',headers={'Range':'bytes=0-15'})
            self.assertEqual(resp.status_code,206)
            self.assertIn(b'ftyp',resp.data)
            resp.close()
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)

    def test_concurrent_requests_and_real_dimensions(self):
        subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i','testsrc2=size=1920x1080:rate=8',
                        '-t','1','-c:v','libx264','-threads','2',str(self.source)],check=True,timeout=60)
        original=hashlib.sha256(self.source.read_bytes()).hexdigest()
        item=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        for height,width in [(720,1280),(1080,1920)]:
            url=item['src'].replace('?','/compat?')+'&height='+str(height)
            with ThreadPoolExecutor(6) as pool:
                codes=list(pool.map(lambda _:core.app.test_client().post(url).status_code,range(6)))
            self.assertEqual(codes,[200]*6)
            task=board.claim_task('qa-mac',['compat_video'])
            self.assertIsNone(board.claim_task('other',['compat_video']))
            result=compat_video.run(task,self.http,self.base,'qa-mac',shutil.which('ffmpeg'),lambda:None)
            self.assertTrue(board.complete_task(task['id'],'qa-mac',result,claim_token=task['claim_token']))
            with self.alice.get(url+'&stream=1') as resp:
                probe=subprocess.run(['ffprobe','-v','error','-show_streams','-of','json','pipe:0'],
                                     input=resp.data,capture_output=True,check=True,timeout=30)
            video=json.loads(probe.stdout)['streams'][0]
            self.assertEqual((video['width'],video['height'],video['codec_name']),(width,height,'h264'))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),original)

    def test_disk_pressure_blocks_publish_then_recovers(self):
        url=self.url+'720'
        self.alice.post(url)
        task=board.claim_task('qa-mac',['compat_video'])
        endpoint=self.base+f"/api/tasks/{task['id']}/compat?worker=qa-mac&offset=0&size=3"
        headers={'X-Task-Claim':task['claim_token'],'X-Block-SHA256':hashlib.sha256(b'abc').hexdigest()}
        with patch('shiguang.compat_video.shutil.disk_usage') as usage:
            usage.return_value.free=0
            self.assertEqual(self.http.post(endpoint,headers=headers,data=b'abc').status_code,507)
            with self.assertRaisesRegex(RuntimeError,'Mac 临时空间不足'):
                compat_video.run(task,self.http,self.base,'qa-mac','ffmpeg',lambda:None)
        self.assertEqual(self.alice.get(url+'&stream=1').status_code,404)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)
        self.assertTrue(board.release_task(task['id'],'qa-mac',claim_token=task['claim_token']))
        task=board.claim_task('qa-mac',['compat_video'])
        result=compat_video.run(task,self.http,self.base,'qa-mac','ffmpeg',lambda:None)
        self.assertTrue(board.complete_task(task['id'],'qa-mac',result,claim_token=task['claim_token']))
        self.assertEqual(self.alice.get(url).json['state'],'ready')

    def test_lost_claim_and_wrong_block(self):
        url=self.url+'720'
        self.assertEqual(self.alice.post(url).json['state'],'offline')
        task=board.claim_task('qa-mac',['compat_video'])
        endpoint=self.base+f"/api/tasks/{task['id']}/compat?worker=qa-mac"
        self.assertEqual(self.http.get(endpoint).status_code,404)
        self.http.headers['X-Task-Claim']=task['claim_token']
        self.assertEqual(self.http.post(endpoint+'&offset=0&size=3',data=b'bad').status_code,400)
        core.q("UPDATE tasks SET state='failed' WHERE id=?",(task['id'],))
        self.assertEqual(self.http.get(endpoint).status_code,404)
        self.assertEqual(self.alice.get(url+'&stream=1').status_code,404)
        self.assertIn(self.alice.post(url).json['state'],('queued','offline'))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)


if __name__=='__main__':
    unittest.main(verbosity=2)

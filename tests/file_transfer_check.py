import hashlib, tempfile, os, unittest, subprocess, sys, json
from unittest.mock import patch
import file_groups_check as fixture
from shiguang import core,file_browser,file_index,file_operations as ops


class Transfer(unittest.TestCase):
    client=fixture.Group.client
    job=fixture.Group.job
    collection=fixture.Group.collection
    move=fixture.Group.move

    def setUp(self):
        fixture.Group.setUp(self)
        if self._testMethodName=='test_copying':
            # A valid MP4 free box forces several writes before the first crash.
            with self.video.open('ab') as stream:
                length=4*1024*1024
                stream.write(length.to_bytes(4,'big')+b'free'+bytes(length-8))
            self.hashes['.mp4']=fixture.sha(self.video)
            while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
            while fixture.file_links.reconcile(core.DB):pass
            self.node=next(i for i in self.alice.get(self.url).json['items'] if i['name']=='clip.mp4')
        self.other=self.folder.parent/'second'
        self.other.mkdir()
        if os.environ.get('QA_SECOND_DISK'):
            # Run only inside a private mount namespace, with disposable roots.
            self.assertNotEqual(os.readlink('/proc/self/ns/mnt'),os.environ['QA_PARENT_NS'])
            backing=tempfile.TemporaryDirectory(dir=os.environ['QA_SECOND_DISK'])
            self.addCleanup(backing.cleanup)
            subprocess.run(['mount','--bind',backing.name,self.other],check=True)
            self.addCleanup(subprocess.run,['umount',self.other],check=True)
            self.assertNotEqual(self.folder.stat().st_dev,self.other.stat().st_dev)
        flags=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='transfer,copy',
                        GRABBER_FILE_ROOTS='{"alice":"alice","second":"alice"}')
        flags.start()
        self.addCleanup(flags.stop)
        _,self.second=file_browser.sync_roots(core.DB)
        while file_index.scan_batch(core.DB,self.second)=='scanning':pass
        while fixture.file_links.reconcile(core.DB):pass

    def request(self,kind='transfer'):
        return dict(self.move(kind,parent=self.second),destination=self.second)

    def check_files(self,folder):
        for suffix,digest in self.hashes.items():
            self.assertEqual(fixture.sha(folder/('clip'+suffix)),digest)

    def test_copy(self):
        body=self.request('copy')
        self.assertEqual(self.bob.post(self.endpoint,json=body).status_code,404)
        response=self.alice.post(self.endpoint,json=body)
        self.assertEqual(response.status_code,200,response.data)
        self.assertNotEqual(response.json['id'],self.node['id'])
        self.assertEqual(self.alice.post(self.endpoint,json=body).json,response.json)
        for folder in (self.folder,self.other):self.check_files(folder)
        self.assertEqual(self.alice.post(self.endpoint,json=self.request('copy')).status_code,409)

    def check_stream(self):
        media=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        with self.alice.get(media['src']) as response:
            self.assertEqual(hashlib.sha256(response.data).hexdigest(),self.hashes['.mp4'])
        self.assertIn(b'hello',self.alice.get(media['subsrc'][0]).data)
        self.assertIn(self.bob.get(media['src']).status_code,(403,404))

    def test_moves(self):
        print('devices',self.folder.stat().st_dev,self.other.stat().st_dev)
        for n in range(100):
            source,dest=(self.rid,self.second) if n%2==0 else (self.second,self.rid)
            path=self.other if n%2==0 else self.folder
            url='/api/files/'+source+'/operations'
            body=dict(self.request(),parent=dest,destination=dest)
            r=self.alice.post(url,json=body)
            self.assertEqual(r.status_code,200,r.data)
            self.assertEqual(self.alice.post(url,json=body).json,r.json)
            self.node['version']=r.json['version']
            self.assertEqual(r.json['id'],self.node['id'])
            self.url='/api/files/'+dest
            fixture.Group.check(self,path/'clip.mp4')
            self.check_stream()
            self.assertFalse(((self.folder if n%2==0 else self.other)/'clip.mp4').exists())

    def test_late_collision(self):
        body=self.request()
        def collide(phase):
            if phase=='verified':(self.other/'clip.mp4').write_bytes(b'occupied')
        from flask import g
        with core.app.test_request_context('/'):
            g.user='alice'
            g.owner='user:alice'
            g.device='a'*32
            g.admin=False
            with self.assertRaises(ValueError):ops.execute(self.rid,body,collide)
        self.assertEqual(ops.recover(),[body['request_id']])
        self.check_files(self.folder)
        self.assertEqual((self.other/'clip.mp4').read_bytes(),b'occupied')
        (self.other/'clip.mp4').unlink()
        self.assertEqual(ops.recover(),[])
        self.check_files(self.other)

    def interrupt(self,phase):
        body=self.request()
        child="""
import os,sys,json
from shiguang import core,file_operations
from flask import g
core.DB=core.db()
with core.app.test_request_context('/'):
    g.user='alice'
    g.owner='user:alice'
    g.device='a'*32
    g.admin=False
    def crash(phase):
        if phase==sys.argv[3]:os._exit(73)
    file_operations.execute(sys.argv[1],json.loads(sys.argv[2]),crash)
"""
        result=subprocess.run([sys.executable,'-c',child,self.rid,json.dumps(body),phase],
             env=dict(os.environ,STATE_DIR=str(self.path),MEDIA_ROOT=str(self.path),DB_PATH=str(core.DB_PATH),COMPUTE_TOKEN='qa-only'),
             timeout=15,capture_output=True)
        self.assertEqual(result.returncode,73,result.stderr)
        if phase=='copying':
            partial,=self.other.glob('.sg-copy-*')
            self.assertEqual(partial.stat().st_size,1024*1024)
            self.assertLess(partial.stat().st_size,self.video.stat().st_size)
            print('interrupted at',partial.stat().st_size,'of',self.video.stat().st_size)
        self.assertEqual(ops.recover(),[])
        self.assertEqual(ops.recover(),[])
        self.check_files(self.other)
        self.assertFalse(self.video.exists())
        self.check_stream()
        self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,200)


for phase in ('copying','verified','published','committed','cleaning'):
    setattr(Transfer,'test_'+phase,lambda self,p=phase:self.interrupt(p))

if __name__=='__main__':unittest.main()

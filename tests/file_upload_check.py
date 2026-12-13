import hashlib
import os
import subprocess
import sys
import unittest
import uuid
from unittest.mock import patch

import file_browser_api as fixture
from shiguang import core,file_uploads as uploads


class Upload(unittest.TestCase):
    job=fixture.FileBrowser.job
    client=fixture.FileBrowser.client
    collection=fixture.FileBrowser.collection
    data=b'abcdef'

    def setUp(self):
        fixture.FileBrowser.setUp(self)
        flags=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='upload')
        flags.start()
        self.addCleanup(flags.stop)
        self.key=uuid.uuid4().hex
        self.api=self.url+'/uploads/'+self.key
        self.target=self.folder/'new.txt'
        self.part=self.folder/uploads.temp(self.key)
        self.params=dict(name=self.target.name,size=len(self.data))
        self.sha=hashlib.sha256(self.data).hexdigest()

    def start(self):
        r=self.alice.post(self.api,json=self.params)
        self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(r.json['offset'],0)
        self.assertFalse(self.target.exists())

    def put(self,data=None,sha=None,offset=0,client=None):
        return (client or self.alice).put(self.api,data=data or self.data,
            headers={'Upload-Offset':str(offset),'X-Chunk-SHA256':sha or self.sha})

    def finish(self,sha=None):
        return self.alice.post(self.api,json=dict(finish=True,sha=sha or self.sha))

    def enqueue(self):
        self.start()
        self.assertEqual(self.put().status_code,200)
        for _ in range(2):
            response=self.alice.post(self.api,json=dict(finish=True,sha=self.sha,background=True))
            self.assertEqual(response.status_code,202,response.data)
            self.assertEqual(response.json['state'],'checking')
        self.assertEqual(core.q('SELECT count(*) FROM upload_checks',one=True)[0],1)
        self.assertFalse(self.target.exists())

    def test_background_revoke(self):
        self.enqueue()
        for user in (None,'alice'):
            core.q('UPDATE devices SET user=? WHERE id=?',(user,'a'*32))
        self.assertTrue(uploads.process_one())
        self.assertEqual(self.alice.get(self.api).json['state'],'failed')
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(),self.data)
        self.assertEqual(self.alice.post(self.api,json=dict(finish=True,sha=self.sha)).status_code,202)
        self.assertTrue(uploads.process_one())
        self.assertEqual(self.target.read_bytes(),self.data)

    def test_background_restart(self):
        self.enqueue()
        script="""
import os
from shiguang import core,file_uploads
core.DB=core.db()
def interrupted(fd,length):
    os._exit(77)
file_uploads.os.read=interrupted
file_uploads.process_one()
"""
        result=subprocess.run([sys.executable,'-c',script],timeout=20,capture_output=True,
            env=dict(os.environ,STATE_DIR=str(self.path),MEDIA_ROOT=str(self.path),
                     DB_PATH=str(core.DB_PATH),COMPUTE_TOKEN='qa-only'))
        self.assertEqual(result.returncode,77,result.stderr)
        self.assertEqual(self.alice.get(self.api).json['state'],'checking')
        self.assertFalse(self.target.exists())
        self.assertTrue(uploads.process_one())
        self.assertFalse(uploads.process_one())
        self.assertEqual(self.alice.get(self.api).json['sha'],self.sha)
        self.assertEqual(self.target.read_bytes(),self.data)
        self.assertEqual(core.q('SELECT count(*) FROM file_operations',one=True)[0],1)

    def test_background_replaced(self):
        self.enqueue()
        self.part.rename(self.folder/'original')
        self.part.write_bytes(b'abcdef')
        self.assertTrue(uploads.process_one())
        self.assertEqual(self.alice.get(self.api).json['state'],'failed')
        self.assertFalse(self.target.exists())

    def test_corruption(self):
        self.start()
        for response in (self.put(b'bad'),self.put(offset=1),self.put(sha='0'*64),self.finish()):
            self.assertEqual(response.status_code,409)
        self.assertEqual(self.alice.get(self.api).json['offset'],0)
        self.assertEqual(self.put().status_code,200)
        self.assertEqual(self.put().status_code,409)
        self.assertEqual(self.finish('0'*64).status_code,409)
        self.part.write_bytes(b'damage')
        self.assertEqual(self.finish().status_code,409)
        self.assertFalse(self.target.exists())

    def test_account(self):
        self.start()
        for response in (self.bob.get(self.api),self.put(client=self.bob),
                         self.bob.post(self.api,json=self.params),self.bob.post(self.api,json=dict(finish=True))):
            self.assertEqual(response.status_code,404)
        self.assertEqual(self.alice.get(self.api).json['offset'],0)
        with patch.dict(os.environ,GRABBER_FILE_OPERATIONS=''):
            self.assertEqual(self.put().status_code,404)

    def test_space(self):
        with patch.object(uploads.os,'fstatvfs') as fs:
            fs.return_value.f_bavail=0
            fs.return_value.f_frsize=4096
            self.assertEqual(self.alice.post(self.api,json=self.params).status_code,409)
        self.assertFalse(self.part.exists())
        self.assertFalse(self.target.exists())

    def test_symlink_and_replacement(self):
        self.start()
        other=self.folder/'existing'
        other.write_bytes(b'abcdef')
        self.part.rename(self.folder/'backup.bin')
        self.part.symlink_to(other)
        self.assertEqual(self.put().status_code,409)
        self.part.unlink()
        self.part.write_bytes(b'123456')
        self.assertEqual(self.put().status_code,409)
        core.q('UPDATE file_uploads SET expires=0')
        uploads.expire()
        self.assertEqual(self.part.read_bytes(),b'123456')
        self.assertEqual(other.read_bytes(),b'abcdef')

    def test_folder_swap(self):
        self.start()
        self.folder.rename(self.folder.with_name('original'))
        self.folder.mkdir()
        self.assertEqual(self.put().status_code,409)
        self.assertEqual(list(self.folder.iterdir()),[])
        self.assertEqual((self.folder.with_name('original')/self.part.name).read_bytes(),bytes(len(self.data)))
        self.assertEqual(core.q('SELECT offset FROM file_uploads',one=True)[0],0)

    def test_expired(self):
        self.start()
        core.q('UPDATE file_uploads SET expires=0')
        self.assertEqual(self.put().status_code,409)
        uploads.expire()
        uploads.expire()
        self.assertFalse(self.part.exists())
        self.assertEqual(self.alice.get(self.api).status_code,404)

    def test_collision(self):
        self.start()
        self.assertEqual(self.put().status_code,200)
        self.target.write_bytes(b'occupied')
        self.assertEqual(self.finish().status_code,409)
        self.assertEqual(self.target.read_bytes(),b'occupied')
        self.assertEqual(self.part.read_bytes(),self.data)

    def test_publish_crash(self):
        self.start()
        self.assertEqual(self.put().status_code,200)
        rename=uploads.ops.no_replace
        def stop(*args):
            rename(*args)
            raise InterruptedError()
        with patch.object(uploads.ops,'no_replace',side_effect=stop):
            self.assertEqual(self.finish().status_code,409)
        self.assertEqual(self.alice.get(self.api).json['state'],'publishing')
        for _ in range(2):
            result=self.finish()
            self.assertEqual(result.status_code,200,result.data)
            self.assertEqual(result.json['sha'],self.sha)
        self.assertEqual(self.target.read_bytes(),self.data)
        self.assertEqual(core.q('SELECT count(*) FROM file_nodes WHERE name=?',(self.target.name,),one=True)[0],1)
        self.assertEqual(core.q('SELECT count(*) FROM file_operations',one=True)[0],1)


if __name__=='__main__':unittest.main(verbosity=2)

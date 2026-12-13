import hashlib,os,shutil,subprocess,time,unittest
from unittest.mock import patch
import file_groups_check as fixture
from shiguang import core,file_index,file_links


class Duplicates(unittest.TestCase):
    client=fixture.Group.client
    collection=fixture.Group.collection
    job=fixture.Group.job

    def setUp(self):
        fixture.Group.setUp(self)
        self.api=self.url+'/duplicates'
        flag=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='duplicates')
        flag.start()
        self.addCleanup(flag.stop)
        self.copy=self.dest/'copy.mp4'
        shutil.copyfile(self.video,self.copy)
        self.other=self.dest/'clip.mp4'
        self.other.write_bytes(b'Z'*self.video.stat().st_size)
        self.version=self.dest/'version.mp4'
        subprocess.run(['ffmpeg','-v','error','-nostdin','-i',str(self.video),'-c','copy',
                        '-metadata','title=alternate version',str(self.version)],check=True)
        def frames(path):
            return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-f','hash','-hash','sha256','-'])
        self.assertEqual(frames(self.video),frames(self.version))
        self.assertNotEqual(fixture.sha(self.video),fixture.sha(self.version))
        self.scan()

    def scan(self):
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass

    def run_check(self):
        response=self.alice.post(self.api)
        self.assertEqual(response.status_code,200,response.data)
        for _ in range(200):
            result=self.alice.get(self.api).json
            if result['status']['state']!='running':break
            time.sleep(.025)
        self.assertEqual(result['status']['state'],'done')
        return result

    def test_exact_only(self):
        before={p:fixture.sha(p) for p in self.folder.rglob('*') if p.is_file()}
        self.assertEqual(self.bob.post(self.api).status_code,404)
        for _ in range(2):
            row,=self.run_check()['groups']
            self.assertEqual(row['sha'],self.hashes['.mp4'])
            self.assertEqual(row['count'],2)
            self.assertEqual({i['name'] for i in row['items']},{'copy.mp4','clip.mp4'})
        self.assertEqual(self.bob.get(self.api).status_code,404)
        self.assertEqual(before,{p:fixture.sha(p) for p in self.folder.rglob('*') if p.is_file()})
        self.copy.write_bytes(b'Q'*self.copy.stat().st_size)
        self.assertFalse(self.alice.get(self.api).json['groups'])
        self.scan()
        self.assertFalse(self.run_check()['groups'])

    def test_hidden(self):
        self.assertEqual(len(self.run_check()['groups']),1)
        core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",('[%d]'%self.jid,))
        self.assertFalse(self.alice.get(self.api).json['groups'])
        self.assertFalse(self.run_check()['groups'])


if __name__=='__main__':unittest.main(verbosity=2)

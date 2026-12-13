import json,os,sqlite3,sys,tempfile,time,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import file_index as files


class Catalog(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve()
        self.root=self.base/'A'
        self.root.mkdir()
        self.owner='user:alice'
        self.connect()
        self.rid=files.register(self.db,self.base,'A',self.owner)

    def connect(self):
        self.db=sqlite3.connect(self.base/'index.db')
        self.addCleanup(self.db.close)
        files.install(self.db)

    def scan(self):
        while files.scan_batch(self.db,self.rid)=='scanning':pass

    def ls(self,*args):
        return files.listing(self.db,self.owner,self.rid,*args)

    def test_deny(self):
        secret=self.base/'outside'
        secret.write_text('secret')
        for name in ['.env','pw.db','backup','a.part','cookies.txt','x.pem']:
            (self.root/name).touch()
        os.link(secret,self.root/'hard')
        (self.root/'link').symlink_to(secret)
        (self.root/'dir').symlink_to(self.base)
        (self.root/'read.txt').write_text('hello')
        self.scan()
        items=self.ls()['items']
        self.assertEqual([i['name'] for i in items],['read.txt'])
        with self.assertRaises(PermissionError):files.listing(self.db,'user:bob',self.rid)
        with self.assertRaises(ValueError):files.register(self.db,self.base,'A/../B',self.owner)
        with self.assertRaises(ValueError):files.register(self.db,self.base,'A','user:bob')
        def read(owner):
            with files.open_file(self.db,owner,self.rid,items[0]['id']) as f:return f.read()
        self.assertEqual(read(self.owner),b'hello')
        with self.assertRaises(PermissionError):read('user:bob')
        (self.root/'read.txt').unlink()
        (self.root/'read.txt').symlink_to(secret)
        with self.assertRaises(OSError):read(self.owner)

    def test_offline_and_rename(self):
        for name in ['中文 #+?.txt','a','A']:(self.root/name).write_text(name)
        (self.root/'空目录').mkdir()
        self.scan()
        before=self.ls()
        moved=self.base/'moved'
        self.root.rename(moved)
        self.root.mkdir()
        self.assertEqual(files.scan_batch(self.db,self.rid),'offline')
        with self.assertRaises(PermissionError):self.ls()
        self.root.rmdir()
        moved.rename(self.root)
        self.scan()
        self.assertEqual(before,self.ls())
        (self.root/'中文 #+?.txt').rename(self.root/'changed')
        self.scan()
        states=dict(self.db.execute('SELECT name,state FROM file_nodes'))
        self.assertEqual(states['changed'],'review')
        self.assertEqual(states['中文 #+?.txt'],'missing')
        self.assertEqual((self.root/'changed').read_text(),'中文 #+?.txt')

    def test_resume_and_page(self):
        scale=int(os.environ.get('QA_FILE_COUNT','600'))
        width=min(10000,scale)
        start=time.monotonic()
        for offset in range(0,scale,width):
            folder=self.root/f'd{offset:08}'
            folder.mkdir()
            for n in range(offset,min(offset+width,scale)):(folder/f'f{n:08}').touch()
        scan=time.monotonic()
        for _ in range(2):self.assertEqual(files.scan_batch(self.db,self.rid),'scanning')
        checkpoint=self.db.execute("SELECT after_name FROM file_scan WHERE after_name!=''").fetchone()[0]
        self.db.close()
        self.connect()
        self.scan()
        self.assertEqual(self.db.execute('SELECT count(*) FROM file_nodes WHERE directory=0').fetchone()[0],scale)
        parent=self.ls()['items'][0]['id']
        timings=[]
        for _ in range(105):
            tick=time.perf_counter()
            page=self.ls(parent)
            timings.append((time.perf_counter()-tick)*1000)
            self.assertEqual(len(page['items']),100)
        ids=[]
        while True:
            ids.extend(i['id'] for i in page['items'])
            if not page['next']:break
            page=self.ls(parent,page['next'])
        self.assertEqual(len(set(ids)),width)
        self.assertEqual(len(ids),width)
        print(json.dumps(dict(files=scale,width=width,checkpoint=checkpoint,create_seconds=scan-start,
             elapsed=time.monotonic()-scan,first100_p95_ms=sorted(timings[5:])[94],samples_ms=timings)))
        self.assertLessEqual(sorted(timings[5:])[94],1000)

if __name__=='__main__':unittest.main(verbosity=2)

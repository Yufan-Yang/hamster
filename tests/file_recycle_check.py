import json,os,sqlite3,time,unittest,uuid
from contextlib import closing
from unittest.mock import patch
import file_mutations as fixture
from shiguang import core,file_index,file_links,file_operations,file_recycle


class Recycle(unittest.TestCase):
    client=fixture.Operations.client
    job=fixture.Operations.job
    collection=fixture.Operations.collection

    def setUp(self):
        fixture.Operations.setUp(self)
        flag=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='trash,restore')
        flag.start()
        self.addCleanup(flag.stop)
        self.bin=self.url+'/recycle'
        self.preview=self.bin+'/preview/'+self.node['id']
        self.path0=self.folder/'text.txt'
        self.body=dict(kind='trash',request_id=uuid.uuid4().hex,id=self.node['id'],version=self.node['version'])

    def trash(self):
        self.assertEqual(self.alice.get(self.preview).json['estimated'],6)
        for _ in range(2):
            r=self.alice.post(self.endpoint,json=self.body)
            self.assertEqual(r.status_code,200,r.data)
        self.assertFalse(self.path0.exists())
        self.assertEqual(len(self.alice.get(self.url).json['items']),1)
        item,=self.alice.get(self.bin).json['items']
        self.assertEqual(item['name'],'text.txt')
        self.assertGreater(item['expires'],time.time()+29*86400)
        self.hidden,=self.folder.glob('.sg-trash-*')
        return dict(kind='restore',request_id=uuid.uuid4().hex,id=item['id'],version=item['version'])

    def test_conflict(self):
        restore=self.trash()
        self.path0.write_bytes(b'other')
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        self.assertEqual(self.alice.post(self.endpoint,json=restore).status_code,409)
        restore.update(name='recovered.txt')
        for _ in range(2):
            r=self.alice.post(self.endpoint,json=restore)
            self.assertEqual(r.status_code,200,r.data)
            self.assertEqual(r.json['id'],self.node['id'])
        self.assertEqual(self.path0.read_bytes(),b'other')
        self.assertEqual((self.folder/'recovered.txt').read_bytes(),b'abcdef')
        self.assertEqual(self.alice.get(self.bin).json['items'],[])

    def test_expiry(self):
        self.trash()
        file_recycle.expire(time.time()+29*86400)
        self.assertEqual(self.hidden.read_bytes(),b'abcdef')
        file_recycle.expire(time.time()+31*86400)
        self.assertFalse(self.hidden.exists())
        self.assertEqual(self.alice.get(self.bin).json['items'],[])

    def test_offline_roots_do_not_starve_later_expirations(self):
        self.trash()
        now=time.time()+31*86400
        # Identical deadlines can straddle multiple bounded cleanup passes.
        with core.DB:
            core.DB.executemany("INSERT INTO file_recycle VALUES(?,?,?,?,?,?,?)",
                [(f'offline-{n:02d}','user:bob','offline-root','parent','name','original',1)
                 for n in range(33)])
        file_recycle.expire(now)
        self.assertEqual(self.hidden.read_bytes(),b'abcdef')
        file_recycle.expire(now)
        self.assertFalse(self.hidden.exists())
        self.assertEqual(core.q('SELECT count(*) FROM file_recycle',one=True)[0],33)

    def test_cleanup_rotation_survives_reopen_and_rollback(self):
        ids=[f'held-{n:02d}' for n in range(65)]
        with core.DB:
            core.DB.executemany("INSERT INTO file_recycle VALUES(?,?,?,?,?,?,?)",
                [(ident,'user:alice','offline','parent','name','original',2) for ident in reversed(ids)])
        def next_batch(commit=True):
            with closing(sqlite3.connect(core.DB_PATH)) as db:
                db.row_factory=sqlite3.Row
                db.execute('BEGIN IMMEDIATE')
                result=[row['id'] for row in file_recycle._expiry_batch(db,2)]
                if commit:db.commit()
                else:db.rollback()
                return result
        self.assertEqual(next_batch(),ids[:32])
        self.assertEqual(next_batch(False),ids[32:64])
        self.assertEqual(next_batch(),ids[32:64])
        self.assertEqual(next_batch(),ids[64:])
        self.assertEqual(next_batch(),ids[:32])

    def test_protected(self):
        self.trash()
        jid=self.job('user:bob','shared')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.path0)]),jid))
        while file_links.reconcile(core.DB):pass
        file_recycle.expire(time.time()+31*86400)
        self.assertEqual(self.hidden.read_bytes(),b'abcdef')

    def test_access(self):
        restore=self.trash()
        self.assertEqual(self.bob.get(self.bin).status_code,404)
        self.assertEqual(self.bob.post(self.endpoint,json=restore).status_code,404)
        self.hidden.write_bytes(b'replacement')
        self.assertEqual(self.alice.post(self.endpoint,json=restore).status_code,409)
        file_recycle.expire(time.time()+31*86400)
        self.assertEqual(self.hidden.read_bytes(),b'replacement')

    def test_recover(self):
        original=file_operations.finish
        def crash(event):
            if event=='published':raise InterruptedError()
        with patch.object(file_operations,'finish',side_effect=lambda owner,key,hook:original(owner,key,crash)):
            self.assertEqual(self.alice.post(self.endpoint,json=self.body).status_code,409)
        self.assertEqual(file_operations.recover(),[])
        self.assertEqual(file_operations.recover(),[])
        self.assertEqual(len(self.alice.get(self.bin).json['items']),1)


class SharedMedia(unittest.TestCase):
    import file_groups_check as groups
    client=groups.Group.client
    job=groups.Group.job
    collection=groups.Group.collection
    setUp=groups.Group.setUp

    def test_other_account_stream_after_delete_and_expiry(self):
        import hashlib
        from shiguang import trash
        peer=self.job('user:bob','peer')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.video)]),peer))
        media=self.bob.get('/api/jobs',query_string={'only':1,'ids':peer}).json['jobs'][0]['media'][0]
        def verify():
            with self.bob.get(media['src']) as response:
                self.assertEqual(response.status_code,200)
                self.assertEqual(hashlib.sha256(response.data).hexdigest(),self.hashes['.mp4'])
            self.assertIn(b'hello',self.bob.get(media['subsrc'][0]).data)
        with patch.object(trash,'MEDIA',self.path):
            verify()
            self.assertEqual(trash.trash_job(self.jid,'user:alice')[0],'trashed')
            verify()
            self.assertEqual(trash.cleanup_expired(now=time.time()+31*86400),1)
            verify()


if __name__=='__main__':unittest.main(verbosity=2)

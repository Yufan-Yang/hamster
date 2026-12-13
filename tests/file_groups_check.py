import hashlib,json,subprocess,unittest,uuid
from pathlib import Path
from unittest.mock import patch
import file_mutations as fixtures
from shiguang import core,file_index,file_links,file_operations as ops


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Group(unittest.TestCase):
    client=fixtures.Operations.client
    job=fixtures.Operations.job
    collection=fixtures.Operations.collection

    def setUp(self):
        fixtures.Operations.setUp(self)
        wake=patch.object(core,'WAKE_DIR',self.path/'wake')
        wake.start()
        self.addCleanup(wake.stop)
        self.dest=self.folder/'destination'
        self.dest.mkdir()
        self.video=self.folder/'clip.mp4'
        subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                        '-t','3','-c:v','libx264','-threads','1',str(self.video)],check=True,timeout=30)
        self.video.with_suffix('.en.srt').write_text('1\n00:00:00,000 --> 00:00:02,000\nhello\n')
        self.video.with_suffix('.jpg').write_bytes(b'cover')
        self.hashes={s:sha(self.video.with_suffix(s)) for s in ('.mp4','.en.srt','.jpg')}
        self.jid=self.job('user:alice','clip')
        self.anchor=dict(kind='film',id=self.jid,part=0,seconds=1.2)
        core.q("UPDATE jobs SET files=?,thumb=? WHERE id=?",(json.dumps([str(self.video)]),str(self.video.with_suffix('.jpg')),self.jid))
        core.q("INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES('user:alice',?,0,1.2,3,0,1)",(self.jid,))
        response=self.alice.post('/api/notes/capture',json=dict(capture_id=str(uuid.uuid4()),text='note',source=self.anchor))
        self.assertEqual(response.status_code,200,response.data)
        self.source_url='/api/notes/'+str(response.json['note']['id'])+'/source'
        core.q("INSERT INTO personal_collections(owner,name) VALUES('user:alice','test group')")
        core.q("INSERT INTO personal_collection_items(collection_id,job_id,position) SELECT id,?,0 FROM personal_collections WHERE name='test group'",(self.jid,))
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        self.items={r['name']:r for r in self.alice.get(self.url).json['items']}
        self.node=self.items['clip.mp4']

    def move(self,kind='move',name=None,parent=None):
        return dict(kind=kind,name=name,parent=parent or self.rid,id=self.node['id'],
                    version=self.node['version'],request_id=uuid.uuid4().hex)

    def check(self,video):
        for suffix,digest in self.hashes.items():self.assertEqual(sha(video.with_suffix(suffix)),digest)
        record=core.q('SELECT files,thumb FROM jobs WHERE id=?',(self.jid,),one=True)
        self.assertEqual(json.loads(record['files']),[str(video)])
        self.assertEqual(record['thumb'],str(video.with_suffix('.jpg')))
        self.assertEqual(core.q('SELECT pos FROM watch WHERE job_id=?',(self.jid,),one=True)[0],1.2)
        source=self.alice.get(self.source_url).json['source']
        self.assertEqual({k:source[k] for k in self.anchor},self.anchor)
        self.assertEqual(self.bob.get(self.source_url).status_code,404)
        self.assertEqual(core.q('SELECT position FROM personal_collection_items WHERE job_id=?',(self.jid,),one=True)[0],0)
        self.assertEqual(len(self.alice.get(self.url+'/job/'+str(self.jid)).json['items']),3)
        self.assertEqual(self.bob.get(self.url+'/job/'+str(self.jid)).status_code,404)

    def test_hundred_moves_and_rename(self):
        for i in range(100):
            req=self.move(parent=self.items['destination']['id'] if i%2==0 else self.rid)
            response=self.alice.post(self.endpoint,json=req)
            self.assertEqual(response.status_code,200,response.data)
            self.assertEqual(self.alice.post(self.endpoint,json=req).json,response.json)
            self.assertEqual(response.json['id'],self.node['id'])
            self.node['version']=response.json['version']
            self.check((self.dest if i%2==0 else self.folder)/'clip.mp4')
        response=self.alice.post(self.endpoint,json=self.move('rename','改名.mp4'))
        self.assertEqual(response.status_code,200,response.data)
        self.check(self.folder/'改名.mp4')

    def test_interrupted_group_recovery(self):
        body=self.move(parent=self.items['destination']['id'])
        original=ops.finish
        def crash(phase):
            if phase=='published':raise InterruptedError()
        with patch.object(ops,'finish',side_effect=lambda owner,key,hook:original(owner,key,crash)):
            self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
        self.assertTrue((self.dest/'clip.mp4').exists())
        self.assertTrue(self.video.with_suffix('.en.srt').exists())
        self.assertEqual(ops.recover(),[])
        self.check(self.dest/'clip.mp4')
        media=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        with self.alice.get(media['src']) as response:
            self.assertEqual(hashlib.sha256(response.data).hexdigest(),self.hashes['.mp4'])
        self.assertIn(b'hello',self.alice.get(media['subsrc'][0]).data)

    def test_shared_and_conflict(self):
        body=self.move(parent=self.items['destination']['id'])
        other=self.job('user:bob','other')
        core.q('UPDATE jobs SET ref=? WHERE id=?',(self.jid,other))
        self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
        core.q('UPDATE jobs SET ref=NULL WHERE id=?',(other,))
        core.q("INSERT INTO shares(code,job_id,owner) VALUES('qa',?,'user:alice')",(self.jid,))
        self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
        core.q("UPDATE shares SET revoked=1 WHERE code='qa'")
        (self.dest/'clip.en.srt').write_text('existing')
        self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
        self.assertEqual((self.dest/'clip.en.srt').read_text(),'existing')
        self.check(self.video)

if __name__=='__main__':unittest.main(verbosity=2)

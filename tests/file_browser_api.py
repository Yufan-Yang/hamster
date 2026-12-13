import os,unittest,json,random
from unittest.mock import patch
import playback_cache as fixtures
from shiguang import core,file_browser,file_index,file_links


class FileBrowser(unittest.TestCase):
    client=fixtures.PlaybackCacheTests.client
    job=fixtures.PlaybackCacheTests.job
    collection=fixtures.PlaybackCacheTests.collection

    def setUp(self):
        fixtures.fixtures.HomeSearchTests.setUp(self)
        self.folder=self.path/'Files'/'alice'
        self.folder.mkdir(parents=True)
        (self.folder/'text.txt').write_text('abcdef')
        (self.folder/'unknown.html').write_text('<script>bad()</script>')
        for mock in [patch.object(core,'MEDIA',self.path),patch.dict(os.environ,GRABBER_FILE_ROOTS='{"alice":"alice"}')]:
            mock.start()
            self.addCleanup(mock.stop)
        self.rid,=file_browser.sync_roots(core.DB)
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        self.url='/api/files/'+self.rid
        self.items=self.alice.get(self.url).json['items']
        self.file=self.url+'/'+self.items[0]['id']

    def test_listing_range_and_favorite(self):
        self.assertEqual(len(self.items),2)
        self.assertEqual(self.alice.get('/api/files').json['roots'][0]['name'],'alice')
        for _ in range(2):
            self.assertTrue(self.alice.post(self.file+'/favorite',json={'favorite':True}).json['favorite'])
        self.assertEqual(len(self.alice.get(self.url+'?mode=favorites').json['items']),1)
        with self.alice.get(self.file+'/content',headers={'Range':'bytes=1-3'}) as r:
            self.assertEqual((r.status_code,r.data),(206,b'bcd'))
            self.assertIn('no-store',r.headers['Cache-Control'])
        with self.alice.get(self.url+'/'+self.items[1]['id']+'/content') as r:
            self.assertIn('attachment',r.headers['Content-Disposition'])

    def test_unmapped_and_removed(self):
        for client in (self.bob,self.admin):
            self.assertEqual(client.get('/api/files').json['roots'],[])
            for url in (self.url,self.file+'/content',self.url+'?mode=recent'):
                self.assertEqual(client.get(url).status_code,404)
            self.assertEqual(client.post(self.file+'/favorite',json={'favorite':True}).status_code,404)
        with patch.dict(os.environ,GRABBER_FILE_ROOTS='{}'):
            self.assertEqual(self.alice.get(self.file+'/content').status_code,404)
        core.q("DELETE FROM devices WHERE user='alice'")
        self.assertEqual(self.alice.get(self.file+'/content').status_code,404)

    def test_active_stream_stops_after_unbind(self):
        (self.folder/'text.txt').write_bytes(b'x'*262144)
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        response=self.alice.get(self.file+'/content',buffered=False)
        iterator=iter(response.response)
        chunk=next(iterator)
        self.assertTrue(0<len(chunk)<262144)
        core.q("DELETE FROM devices WHERE user='alice'")
        import time
        time.sleep(.55)
        with self.assertRaises(PermissionError):next(iterator)
        response.close()

    def test_mixed_folder_and_private_branch(self):
        mixed=self.folder/'sensitive-parent'
        private=mixed/'sensitive-child'
        private.mkdir(parents=True)
        (mixed/'ordinary.txt').write_text('ok')
        sources=[mixed/'hidden.mp4',private/'hidden-two.mp4']
        for path in sources:
            path.touch()
            path.with_suffix('.zh.vtt').touch()
        jid=self.job('user:alice','hidden')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps(list(map(str,sources))),jid))
        while file_index.scan_batch(core.DB,self.rid)=='scanning':pass
        while file_links.reconcile(core.DB):pass
        folder=next(r for r in self.alice.get(self.url).json['items'] if r['directory'])
        sub=self.url+'?parent='+folder['id']
        nested=next(r for r in self.alice.get(sub).json['items'] if r['directory'])
        for node in (folder,nested):
            self.alice.post(self.url+'/'+node['id']+'/favorite',json={'favorite':True})
        core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",(json.dumps([jid]),))
        for path in (self.url,sub,self.url+'?mode=favorites',self.url+'?mode=recent'):
            result=self.alice.get(path)
            self.assertEqual(result.status_code,200)
            self.assertNotIn(b'sensitive',result.data)
            self.assertNotIn(b'hidden',result.data)
        self.assertEqual(self.alice.get(self.url+'?parent='+nested['id']).status_code,404)
        ordinary,=self.alice.get(sub).json['items']
        self.assertEqual(ordinary['name'],'ordinary.txt')
        with self.alice.get(self.url+'/'+ordinary['id']+'/content') as response:
            self.assertEqual(response.data,b'ok')
        core.q("DELETE FROM privacy WHERE owner='user:alice'")
        self.assertEqual(len(self.alice.get(sub).json['items']),4)

    def test_hundred_references_and_privacy(self):
        ids={}
        for n in range(100):
            stem=f'clip{n:03}'
            v=self.folder/(stem+'.mp4')
            v.write_bytes(b'media')
            v.with_suffix('.zh.srt').write_text('caption')
            v.with_suffix('.jpg').write_bytes(b'cover')
            jid=self.job('user:alice',stem)
            ids[jid]=stem
            core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(v)]),jid))
        self.assertEqual(file_index.scan_batch(core.DB,self.rid),'scanning')
        self.assertEqual(self.alice.get(self.url).status_code,404)
        self.assertEqual(file_index.scan_batch(core.DB,self.rid),'ready')
        self.assertEqual(self.alice.get(self.url).status_code,404)
        while file_links.reconcile(core.DB):pass
        def listed():
            items={}
            cursor=''
            while True:
                page=self.alice.get(self.url,query_string={'after':cursor}).json
                items.update((item['id'],item) for item in page['items'])
                cursor=page['next']
                if not cursor:return items
        files=listed()
        self.assertEqual(len(files),302)
        recent=[]
        cursor=''
        while True:
            result=self.alice.get(self.url,query_string=dict(mode='recent',after=cursor)).json
            recent.extend(r['id'] for r in result['items'])
            cursor=result['next']
            if not cursor:break
        self.assertEqual(len(recent),302)
        self.assertEqual(set(recent),set(files))
        for jid in random.Random(19).sample(list(ids),100):
            matches=self.alice.get(self.url+f'/job/{jid}').json['items']
            self.assertEqual({m['role'] for m in matches},{'media','cover','subtitle'})
            for m in matches:
                self.assertEqual(files[m['id']]['links'],[dict(job=jid,part=0,role=m['role'])])
                self.assertTrue(m['name'].startswith(ids[jid]+'.'))
        for m in matches:
            self.alice.post(self.url+'/'+m['id']+'/favorite',json={'favorite':True})
        core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",(json.dumps([jid]),))
        visible=listed()
        self.assertEqual(len(visible),299)
        self.assertEqual(self.alice.get(self.url+f'/job/{jid}').json['items'],[])
        self.assertEqual(self.alice.get(self.url+'?mode=favorites').json['items'],[])
        for m in matches:
            self.assertNotIn(m['id'],visible)
            self.assertEqual(self.alice.get(self.url+'/'+m['id']+'/content').status_code,404)

if __name__=='__main__':unittest.main(verbosity=2)

import json,os,unittest
from unittest.mock import patch
import file_groups_check as fixture
from shiguang import core


class CrossSearch(unittest.TestCase):
    client=fixture.Group.client
    job=fixture.Group.job
    collection=fixture.Group.collection

    def setUp(self):
        fixture.Group.setUp(self)
        flag=patch.dict(os.environ,GRABBER_CONTENT_SEARCH='1')
        flag.start()
        self.addCleanup(flag.stop)
        books=patch.object(core,'BOOKS_DIR',self.path/'books')
        books.start()
        self.addCleanup(books.stop)
        core.BOOKS_DIR.mkdir()
        self.url='/api/content-search'
        core.q("UPDATE jobs SET title='望远镜的故事' WHERE id=?",(self.jid,))
        core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,1.2,'字幕','望远镜能看到什么')",(self.jid,))
        core.q("INSERT INTO books(owner,title,status,chapters) VALUES('user:alice','天文入门','ready',2)")
        self.book=core.q("SELECT id FROM books WHERE title='天文入门'",one=True)[0]
        import gzip
        self.pack=core.BOOKS_DIR/f'{self.book}.pack.json.gz'
        self.pack.write_bytes(gzip.compress(json.dumps({'id':self.book,'v':1,'view':'flow',
            'chapters':[{'h':'前言'},{'h':'望远镜操作指南'}]}).encode()))
        core.q("INSERT INTO book_ch(book,idx,text) VALUES(?,1,'望远镜操作指南')",(self.book,))
        core.q("UPDATE notes SET text='望远镜笔记' WHERE text='note'")

    def search(self,term='望远镜'):
        r=self.alice.post(self.url,json={'q':term})
        self.assertEqual(r.status_code,200,r.data)
        self.assertIn('no-store',r.headers['Cache-Control'])
        return {row['kind']:row for row in r.json['hits']}

    def test_rollout_scope_controls_navigation_and_direct_requests(self):
        def flags(client):
            return client.get('/api/jobs?compact=1&defer_metadata=1').json['features']
        with patch.dict(os.environ, GRABBER_CONTENT_USERS='["alice"]'):
            self.assertTrue(flags(self.alice)['content_search'])
            self.assertFalse(flags(self.bob)['content_search'])
            self.assertTrue(flags(self.alice)['files'])
            self.assertFalse(flags(self.bob)['files'])
            self.assertEqual(self.bob.post(self.url,json={'q':'test'}).status_code,404)
            self.assertEqual(self.bob.post(self.url+'/preferences',json={'action':'on'}).status_code,404)
            self.assertTrue(self.search())
        for invalid in ('[]','bad','"alice"','["alice",null]'):
            with patch.dict(os.environ, GRABBER_CONTENT_USERS=invalid, GRABBER_FILE_ROOTS='invalid'):
                self.assertFalse(flags(self.alice)['content_search'])
                self.assertFalse(flags(self.alice)['files'])
                self.assertEqual(self.alice.post(self.url,json={'q':'test'}).status_code,404)

    def test_four_sources(self):
        hits=self.search()
        self.assertEqual(set(hits),{'video','subtitle','book','note'})
        for kind,hit in hits.items():
            self.assertIn('望远镜',hit['text'])
            self.assertNotIn(str(self.folder),json.dumps(hit))
            self.assertEqual(self.bob.post(self.url,json=dict(source=hit)).status_code,404)
            response=self.alice.post(self.url,json=dict(source=hit))
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json['source']['kind'],kind)
        self.assertEqual(hits['subtitle']['seconds'],1.2)
        self.assertEqual(hits['book']['part'],1)
        self.assertFalse(self.search('%'))
        self.assertFalse(self.search('不相关'))

    def test_visible_citations_revalidated_without_echoing_content(self):
        hits=list(self.search().values())
        url=self.url+'/validate'
        body={'items':hits}
        response=self.alice.post(url,json=body)
        self.assertEqual(response.json,{'valid':True,'storage_owner':'user:alice'})
        self.assertIn('no-store',response.headers['Cache-Control'])
        self.assertEqual(self.bob.post(url,json=body).status_code,404)
        self.assertEqual(self.alice.post(url,json={'items':[hits[0]]*51}).status_code,404)
        self.pack.unlink()
        self.assertEqual(self.alice.post(url,json=body).status_code,404)

    def test_physical_replacement(self):
        hits=self.search()
        self.pack.unlink()
        self.video.rename(self.dest/'old.mp4')
        self.video.write_bytes((self.dest/'old.mp4').read_bytes())
        for kind in ('video','book','subtitle'):
            self.assertEqual(self.alice.post(self.url,json=dict(source=hits[kind])).status_code,404)
        self.assertNotIn('book',self.search())

    def test_dates_and_combined_terms(self):
        self.assertEqual(set(self.search('手记 望远镜')),set())
        self.assertEqual(set(self.search('望远镜 指南')),{'book'})
        core.q("UPDATE jobs SET created=1704038400 WHERE id=?",(self.jid,))
        self.assertEqual(set(self.search('2024年1月1日')),{'video'})
        self.assertFalse(self.search('2023-12-31'))
        self.assertFalse(self.search('2024-02-30'))

    def test_changes(self):
        hits=self.search()
        core.q("UPDATE book_ch SET text='已修改'")
        core.q("DELETE FROM notes")
        core.q("UPDATE seg SET t=2.7")
        core.q("UPDATE jobs SET title='改名' WHERE id=?",(self.jid,))
        for hit in hits.values():
            self.assertEqual(self.alice.post(self.url,json=dict(source=hit)).status_code,404)

    def test_lock_and_revoke(self):
        hits=self.search()
        core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",(json.dumps([self.jid]),))
        self.assertEqual(set(self.search()),{'book'})
        for kind in ['video','subtitle','note']:
            self.assertEqual(self.alice.post(self.url,json=dict(source=hits[kind])).status_code,404)
        core.q("UPDATE devices SET user=NULL WHERE id=?",('a'*32,))
        self.assertEqual(self.alice.post(self.url,json=dict(source=hits['book'])).status_code,404)

    def test_related_grounding_and_offline(self):
        from shiguang import llm
        with patch.dict(os.environ,GRABBER_CONTENT_SEMANTIC='1'),patch.object(core,'LLM_API_KEY','fixture'),patch.object(llm,'parse_query') as parse:
            parse.return_value={'keywords':['望远镜','无依据的词','望远镜']}
            self.search()
            parse.assert_not_called()
            hits=self.alice.post(self.url+'/related',json={'q':'天文设备'}).json['hits']
            self.assertEqual(len(hits),4)
            for hit in hits:
                self.assertEqual(hit['matched'],['望远镜'])
                self.assertIn('望远镜',hit['text'])
            self.assertEqual(parse.call_args.args[:2],('天文设备',''))
            parse.side_effect=TimeoutError()
            self.assertTrue(self.alice.post(self.url+'/related',json={'q':'天文设备'}).json['offline'])
            self.assertEqual(len(self.search()),4)
            def lock_during_search(*args):
                core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",(json.dumps([self.jid]),))
                return {'keywords':['望远镜']}
            parse.side_effect=lock_during_search
            visible=self.alice.post(self.url+'/related',json={'q':'天文设备'}).json['hits']
            self.assertEqual([h['kind'] for h in visible],['book'])

    def test_recommendation_controls(self):
        url=self.url+'/preferences'
        def action(name,hit=None):
            response=self.alice.post(url,json=dict(action=name,recommendation=hit and hit['recommendation']))
            self.assertEqual(response.status_code,200,response.data)
            return response.json['hits']
        core.q('UPDATE jobs SET analysis=? WHERE id=?',(json.dumps(dict(tags=['天文'])),self.jid))
        for title in ('月面','行星'):
            peer=self.job('user:alice',title)
            core.q('UPDATE jobs SET analysis=?,files=? WHERE id=?',
                   (json.dumps(dict(creator='观测站',tags=['天文'])),json.dumps([str(self.video)]),peer))
        self.assertFalse(action('list'))
        hits=action('on')
        self.assertEqual(len(hits),2)
        self.assertIn('天文',hits[0]['text'])
        self.assertFalse(self.bob.post(url,json={}).json['hits'])
        self.assertEqual(len(action('dismiss',hits[0])),1)
        self.assertFalse(action('source',hits[1]))
        self.assertEqual(self.alice.post(self.url,json=dict(source=hits[1])).status_code,404)
        self.assertEqual(len(action('reset')),2)
        self.assertEqual(self.alice.post(self.url+'/validate',json={'items':hits}).status_code,200)
        self.assertFalse(action('off'))
        self.assertEqual(self.alice.post(self.url+'/validate',json={'items':hits}).status_code,404)
        self.assertEqual(self.alice.post(self.url,json=dict(source=hits[0])).status_code,404)
        self.assertEqual(len(action('on')),2)
        core.q("INSERT INTO privacy(owner,ids) VALUES('user:alice',?)",(json.dumps([self.jid]),))
        self.assertFalse(action('list'))
        self.assertEqual(self.alice.post(self.url,json=dict(source=hits[0])).status_code,404)

    def test_literal_and_tamper(self):
        hit=self.search()['subtitle']
        self.assertEqual(self.alice.post(self.url,json=dict(source=dict(hit,proof='invalid'))).status_code,404)
        source=self.alice.post(self.url,json=dict(source=dict(hit,seconds=200))).json['source']
        self.assertEqual(source['seconds'],1.2)
        self.video.unlink()
        self.assertEqual(self.alice.post(self.url,json=dict(source=hit)).status_code,404)
        with patch.dict(os.environ,GRABBER_CONTENT_SEARCH='0'):
            self.assertEqual(self.alice.post(self.url,json={'q':'望远镜'}).status_code,404)


if __name__=='__main__':unittest.main(verbosity=2)

"""Bounded, nonempty homepage collections retain ordinary collection permissions."""
import importlib.util
import json
from pathlib import Path
import unittest
spec=importlib.util.spec_from_file_location('shell_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core
class ShellTests(fixtures.HomeSearchTests):
    def collection_item(self,name,job,client=None):
        response=(client or self.alice).post('/api/collections',json={'name':name})
        self.assertEqual(response.status_code,200,response.json)
        ident=response.json['item']['id']
        response=(client or self.alice).post(f'/api/collections/{ident}/items',json={'action':'add','job_ids':[job]})
        self.assertEqual(response.status_code,200,response.json);return ident
    def test_summary_pages_bounded_complete_and_scoped(self):
        job=self.job('user:alice','Clip')
        ids=[self.collection_item('Shelf '+str(i),job) for i in range(16)]
        bob=self.job('user:bob','Foreign');self.collection_item('BOB_PRIVATE_SHELF',bob,self.bob)
        seen=[]
        for offset in (0,7,14):
            response=self.alice.get('/api/collections',query_string={'limit':7,'offset':offset,'nonempty':1})
            self.assertEqual(response.status_code,200)
            data=response.json;self.assertLessEqual(len(data['items']),7);seen.extend(item['id'] for item in data['items'])
            self.assertNotIn('BOB_PRIVATE_SHELF',json.dumps(data))
        self.assertEqual(seen,ids)
        self.assertEqual(len(self.alice.get('/api/collections').json['items']),17,'legacy API still returns all including watch later')
    def test_hidden_jobs_remove_summary_name_and_count(self):
        job=self.job('user:alice','Clip');self.collection_item('HIDDEN_SHELF_NAME',job)
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([job]),))
        response=self.alice.get('/api/collections?limit=12&nonempty=1')
        self.assertEqual(response.status_code,200);self.assertEqual(response.json['items'],[])
        self.assertNotIn('HIDDEN_SHELF_NAME',response.text)
    def test_bad_summary_pagination_rejected(self):
        for query in ('limit=0','limit=101','limit=abc','limit=2&offset=-1'):
            self.assertEqual(self.alice.get('/api/collections?'+query).status_code,400)
if __name__=='__main__':unittest.main()

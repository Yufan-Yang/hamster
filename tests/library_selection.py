"""Selection snapshots, exclusions, live authorization and atomic replay receipts."""
import importlib.util,json,time,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('selection_fixture',Path(__file__).with_name('library_query.py'))
fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
from shiguang import core,library_selection as selection,web

class SelectionTests(unittest.TestCase):
    client=fixture.fixtures.HomeSearchTests.client
    collection=fixture.fixtures.HomeSearchTests.collection
    job=fixture.fixtures.HomeSearchTests.job
    sample=fixture.QueryTests.sample
    seed=fixture.QueryTests.seed
    build=fixture.QueryTests.build
    get=fixture.QueryTests.get
    def setUp(self):
        fixture.fixtures.HomeSearchTests.setUp(self)
        self.media=self.path/'media';self.media.mkdir()
        mock=patch.object(core,'MEDIA',self.media);mock.start();self.addCleanup(mock.stop)
        self.seed()
    def value(self,mode='all',ids=None,exclude=None,target='later'):
        result=self.get().json
        return {'rule':result['rule'],'snapshot':result['snapshot'],'selection':{'mode':mode,**({'ids':ids} if mode=='ids' else {'exclude':exclude or []})},'target':target}
    def preview(self,value,client=None,headers=None):return (client or self.alice).post('/api/library/selection/preview',json=value,headers=headers)
    def commit(self,value,review,request_id='qa-selection-request-0001',client=None,headers=None):
        return (client or self.alice).post('/api/library/selection/commit',json={**value,'confirmation':review['confirmation'],'request_id':request_id},headers=headers)
    def members(self):return [row['job_id'] for row in core.q('SELECT job_id FROM personal_collection_items ORDER BY position')]
    def test_all_exclusions_exact_range_and_query_order(self):
        value=self.value(exclude=[self.b]);response=self.preview(value);self.assertEqual(response.status_code,200,response.json)
        review=response.json;self.assertEqual((review['matched'],review['selected'],review['excluded'],review['will_add']),(5,4,1,4))
        self.assertEqual(review['excluded_preview'][0]['id'],self.b)
        result=self.commit(value,review);self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(self.members(),[self.d,self.link,self.c,self.a]);self.assertNotIn(self.hidden,self.members())
    def test_page_ids_and_idempotent_replay(self):
        value=self.value('ids',ids=[self.a,self.c]);review=self.preview(value).json
        first=self.commit(value,review);self.assertEqual(first.status_code,200,first.json)
        second=self.commit(value,review);self.assertEqual(second.status_code,200,second.json)
        self.assertTrue(second.json['replayed']);self.assertEqual(self.members(),[self.c,self.a])
        changed={**value,'selection':{'mode':'ids','ids':[self.b]}}
        self.assertEqual(self.commit(changed,review).status_code,400);self.assertEqual(self.members(),[self.c,self.a])
    def test_new_matching_job_requires_new_confirmation(self):
        value=self.value();review=self.preview(value).json
        self.sample('New match',700);self.build()
        response=self.commit(value,review);self.assertEqual(response.status_code,409,response.json);self.assertEqual(self.members(),[])
    def test_tampered_exclusions_or_rule_cannot_reuse_confirmation(self):
        value=self.value();review=self.preview(value).json
        value['selection']['exclude']=[self.a]
        self.assertEqual(self.commit(value,review).status_code,409);self.assertEqual(self.members(),[])
        value=self.value();review=self.preview(value).json;value['rule']['filters']={'q':'中文'}
        self.assertEqual(self.commit(value,review).status_code,409)
    def test_foreign_or_hidden_ids_fail_without_metadata_disclosure(self):
        for ident in (self.hidden,999999):
            response=self.preview(self.value('ids',ids=[ident]));self.assertEqual(response.status_code,409);self.assertNotIn('HIDDEN_SECRET',response.text)
        value=self.value();self.assertEqual(self.preview(value,self.bob).status_code,403)
    def test_existing_members_not_duplicated_or_reordered(self):
        value=self.value('ids',ids=[self.a]);review=self.preview(value).json;self.assertEqual(self.commit(value,review).status_code,200)
        value=self.value('ids',ids=[self.a,self.b]);review=self.preview(value).json
        self.assertEqual((review['already_present'],review['will_add']),(1,1))
        self.assertEqual(self.commit(value,review,'qa-selection-request-0002').status_code,200)
        self.assertEqual(self.members(),[self.a,self.b])
    def test_destination_rename_or_membership_change_requires_review(self):
        response=self.alice.post('/api/collections',json={'name':'QA destination'});target=response.json['item']['id']
        value=self.value(target=target);review=self.preview(value).json
        core.q('UPDATE personal_collections SET name=? WHERE id=?',('Changed destination',target))
        self.assertEqual(self.commit(value,review).status_code,409);self.assertEqual(self.members(),[])
        value=self.value(target=target);review=self.preview(value).json
        core.q('INSERT INTO personal_collection_items(collection_id,job_id,position) VALUES(?,?,1)',(target,self.a))
        self.assertEqual(self.commit(value,review).status_code,409);self.assertEqual(self.members(),[self.a])
    def test_revoked_device_after_preview_cannot_commit(self):
        value=self.value();review=self.preview(value).json
        core.q('DELETE FROM devices WHERE id=?',('a'*32,))
        self.assertEqual(self.commit(value,review).status_code,403);self.assertEqual(self.members(),[])
    def test_private_selection_lock_invalidates_confirmation(self):
        web.privacy_tokens['qa-private']={'owner':'user:alice','expires':time.time()+60,'reveal':True}
        headers={'X-Privacy-Token':'qa-private','X-Expected-Private':'1'}
        result=self.alice.get('/api/library/query',headers=headers).json
        value={'rule':result['rule'],'snapshot':result['snapshot'],'selection':{'mode':'all','exclude':[]},'target':'later'}
        review=self.preview(value,headers=headers);self.assertEqual(review.status_code,200,review.json)
        web.privacy_tokens.clear()
        self.assertEqual(self.commit(value,review.json,headers=headers).status_code,403);self.assertEqual(self.members(),[])
    def test_append_failure_rolls_back_members_and_receipt(self):
        from shiguang import collections
        value=self.value();review=self.preview(value).json;original=collections._append
        def fail(db,ident,pairs):original(db,ident,pairs);raise ValueError('synthetic write interruption')
        with patch.object(collections,'_append',fail):self.assertEqual(self.commit(value,review).status_code,400)
        self.assertEqual(self.members(),[]);self.assertEqual(core.q('SELECT COUNT(*) FROM library_selection_requests',one=True)[0],0)
        self.assertEqual(self.commit(value,review).status_code,200)
    def test_invalid_shapes_and_nonmatching_exclusion_rejected(self):
        value=self.value()
        for selected in ({'mode':'all','exclude':[True]},{'mode':'all','exclude':[self.a,self.a]},{'mode':'ids','ids':[]},{'mode':'all','ids':[]}):
            self.assertEqual(self.preview({**value,'selection':selected}).status_code,400)
        self.assertEqual(self.preview({**value,'selection':{'mode':'all','exclude':[self.hidden]}}).status_code,409)

    def test_progress_only_update_keeps_confirmed_membership(self):
        value=self.value();review=self.preview(value).json
        core.q('UPDATE watch SET pos=30 WHERE job_id=? AND owner=?',(self.b,'user:alice'))
        self.assertEqual(self.commit(value,review).status_code,200)

    def test_watched_class_change_invalidates_snapshot(self):
        value=self.value();review=self.preview(value).json
        core.q('UPDATE watch SET done=1 WHERE job_id=? AND owner=?',(self.b,'user:alice'))
        self.assertEqual(self.commit(value,review).status_code,409);self.assertEqual(self.members(),[])

    def test_expired_confirmation_does_not_write(self):
        value=self.value();review=self.preview(value).json;future=time.time()+301
        with patch('itsdangerous.timed.time.time',return_value=future):
            response=self.commit(value,review)
        self.assertEqual(response.status_code,409,response.json);self.assertEqual(self.members(),[])

    def test_private_positive_and_post_append_revocation_rolls_back(self):
        from shiguang import collections
        web.privacy_tokens['qa-private']={'owner':'user:alice','expires':time.time()+60,'reveal':True}
        headers={'X-Privacy-Token':'qa-private','X-Expected-Private':'1'}
        result=self.alice.get('/api/library/query',headers=headers).json
        value={'rule':result['rule'],'snapshot':result['snapshot'],'selection':{'mode':'all','exclude':[]},'target':'later'}
        review=self.preview(value,headers=headers).json;original=collections._append
        def revoke(db,ident,pairs):original(db,ident,pairs);web.privacy_tokens.clear()
        with patch.object(collections,'_append',revoke):response=self.commit(value,review,headers=headers)
        self.assertEqual(response.status_code,403);self.assertEqual(self.members(),[])
        web.privacy_tokens['qa-private']={'owner':'user:alice','expires':time.time()+60,'reveal':True}
        self.assertEqual(self.commit(value,review,headers=headers).status_code,200);self.assertEqual(self.members(),[self.hidden])

    def test_collection_append_matches_all_ten_query_orders(self):
        for field in fixture.library_query.SORT_FIELDS:
            for direction in ('asc','desc'):
                with self.subTest(field=field,direction=direction):
                    page=self.get(sort={'field':field,'direction':direction}).json
                    name='Order '+field+' '+direction
                    target=self.alice.post('/api/collections',json={'name':name}).json['item']['id']
                    value={'rule':page['rule'],'snapshot':page['snapshot'],'selection':{'mode':'all','exclude':[]},'target':target}
                    review=self.preview(value);self.assertEqual(review.status_code,200,review.json)
                    response=self.commit(value,review.json,'qa-order-'+field+'-'+direction+'-0001');self.assertEqual(response.status_code,200,response.json)
                    actual=[r['job_id'] for r in core.q('SELECT job_id FROM personal_collection_items WHERE collection_id=? ORDER BY position',(target,))]
                    self.assertEqual(actual,[item['id'] for item in page['items']])

    def test_administrator_cannot_add_foreign_records_to_personal_collection(self):
        page=self.admin.get('/api/library/query').json
        value={'rule':page['rule'],'snapshot':page['snapshot'],'selection':{'mode':'all','exclude':[]},'target':'later'}
        response=self.preview(value,self.admin);self.assertEqual(response.status_code,403,response.json);self.assertEqual(self.members(),[])

    def excluded(self,value,review,offset,client=None):
        return (client or self.alice).post('/api/library/selection/excluded',json={**value,'confirmation':review['confirmation'],'offset':offset})

    def many_exclusions(self):
        excluded=[self.sample('Excluded QA '+str(n),1000+n) for n in range(47)]
        self.build();value=self.value(exclude=excluded);response=self.preview(value)
        self.assertEqual(response.status_code,200,response.json)
        return value,response.json,list(reversed(excluded))

    def test_all_excluded_names_are_paged_without_duplicates(self):
        value,review,expected=self.many_exclusions();actual=[]
        for offset,count in [(0,20),(20,20),(40,7)]:
            response=self.excluded(value,review,offset);self.assertEqual(response.status_code,200,response.json)
            self.assertEqual(len(response.json['items']),count);self.assertEqual(response.json['total'],47)
            self.assertEqual(response.json['next_offset'],offset+20 if offset<40 else None)
            actual.extend(item['id'] for item in response.json['items'])
        self.assertEqual(actual,expected);self.assertEqual(len(set(actual)),47)
        self.assertEqual(self.members(),[])
        self.assertEqual(self.commit(value,review).status_code,200)
        self.assertFalse(set(expected)&set(self.members()))

    def test_excluded_paging_rejects_invalid_or_changed_confirmation(self):
        value,review,expected=self.many_exclusions()
        for offset in (-20,1,True,60,50020):self.assertEqual(self.excluded(value,review,offset).status_code,400)
        changed={**value,'selection':{'mode':'all','exclude':expected[:-1]}}
        self.assertEqual(self.excluded(changed,review,20).status_code,409)
        self.assertEqual(self.excluded(value,review,20,self.bob).status_code,403)
        with patch('itsdangerous.timed.time.time',return_value=time.time()+301):
            self.assertEqual(self.excluded(value,review,20).status_code,409)

    def test_excluded_names_not_returned_after_device_revoked_during_read(self):
        value,review,_=self.many_exclusions();original=selection.resolve
        def revoke(*args,**kwargs):
            result=original(*args,**kwargs)
            with fixture.read_connection.live():core.q('DELETE FROM devices WHERE id=?',('a'*32,))
            return result
        with patch.object(selection,'resolve',revoke):response=self.excluded(value,review,20)
        self.assertEqual(response.status_code,403);self.assertNotIn('Excluded QA',response.text)

    def test_target_membership_changed_during_excluded_read_requires_review(self):
        target=self.alice.post('/api/collections',json={'name':'Changing target'}).json['item']['id']
        value,_,_=self.many_exclusions();value['target']=target;review=self.preview(value).json;original=selection.resolve
        def append(*args,**kwargs):
            result=original(*args,**kwargs)
            with fixture.read_connection.live():core.q('INSERT INTO personal_collection_items(collection_id,job_id,position) VALUES(?,?,1)',(target,self.a))
            return result
        with patch.object(selection,'resolve',append):response=self.excluded(value,review,20)
        self.assertEqual(response.status_code,409);self.assertNotIn('Excluded QA',response.text)

    def test_partial_projection_cannot_be_confirmed_until_reloaded_complete(self):
        from shiguang import library_query
        value=self.value();saved=library_query.serializer().loads(value['snapshot']);saved['complete']=False
        partial={**value,'snapshot':library_query.serializer().dumps(saved)}
        self.assertEqual(self.preview(partial).status_code,409)
        self.sample('Pending materialization',1000)
        response=self.get();self.assertEqual(response.status_code,200,response.json);self.assertTrue(response.json['indexing']);self.assertIsNone(response.json['snapshot'])
        self.assertEqual(self.preview(value).status_code,409);self.assertEqual(self.members(),[])
        self.build();fresh=self.value();review=self.preview(fresh);self.assertEqual(review.status_code,200,review.json)
        self.assertEqual(self.commit(fresh,review.json).status_code,200)

if __name__=='__main__':unittest.main(verbosity=2)

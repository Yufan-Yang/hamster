"""Fixed combinations, null/zero, shared references and scoped query cursors."""
import importlib.util
import json
import time
from pathlib import Path
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('query_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core, library_facts, library_query, read_connection, query_cache


class QueryTests(fixtures.HomeSearchTests):
    def setUp(self):
        super().setUp()
        self.media=self.path/'media';self.media.mkdir()
        mock=patch.object(core,'MEDIA',self.media);mock.start();self.addCleanup(mock.stop)

    def build(self):
        for _ in range(100):
            library_facts.build_batch(limit=2)
            if library_facts.state()['ready']:return
        self.fail('facts did not finish')

    def sample(self,title,created,author=None,duration=None,size=None,audio=False,tags=(),source=None,owner='user:alice'):
        ident=self.job(owner,title,tags=tags)
        files=[]
        if size is not None:
            path=self.media/(str(ident)+('.mp3' if audio else '.mp4'));path.write_bytes(b'x'*size);files=[str(path)]
            if duration is not None:core.q('INSERT OR REPLACE INTO probes(path,mtime,duration,vcodec) VALUES(?,?,?,?)',(str(path),path.stat().st_mtime,duration,'h264'))
        analysis={'title':title,'creator':author,'tags':list(tags),'library':'Videos' if files and not audio else 'Other'}
        core.q('UPDATE jobs SET files=?,analysis=?,created=?,source=? WHERE id=?',(json.dumps(files),json.dumps(analysis),created,source,ident))
        return ident

    def seed(self):
        self.a=self.sample('中文 样本',100,'Alice',0,0,tags=['教育','NEW'],source='sub:1')
        self.b=self.sample('中文 样本',200,'alice',60,20,True,['科研'],'sub:2')
        self.c=self.sample('Gamma',300,'Bob',120,30,tags=['教育','科研'],source='sub:1')
        self.d=self.sample('Unknown',400)
        self.hidden=self.sample('HIDDEN_SECRET',500,'Alice',60,20)
        foreign=self.sample('FOREIGN_SECRET',600,'Carol',90,40,True,['共享'],owner='user:bob')
        self.link=self.job('user:alice','Linked')
        core.q("UPDATE jobs SET status='linked',ref=?,analysis='{}',created=350,source='sub:3' WHERE id=?",(foreign,self.link))
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([self.hidden]),))
        for ident in (self.a,self.c,foreign):core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,0,'subtitle','Synthetic')",(ident,))
        for ident,pos,done in ((self.b,20,0),(self.c,120,1)):
            core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,?,120,?,1)",(ident,pos,done))
        self.build()

    def get(self,filters=None,sort=None,**args):
        rule={'version':1,'filters':filters or {}}
        if sort:rule['sort']=sort
        return self.alice.get('/api/library/query',query_string={'rule':json.dumps(rule),**args})

    def test_fixed_combination_matrix(self):
        self.seed();a,b,c,d,l=self.a,self.b,self.c,self.d,self.link
        cases=[({'type':['video']},{a,c}),({'type':['audio']},{b,l}),({'type':['unknown']},{d}),
               ({'source':['sub:1','sub:2']},{a,b,c}),({'author':['ALICE']},{a,b}),({'author':['alice','bob']},{a,b,c}),
               ({'added':{'min':100,'max':200}},{a,b}),({'added':{'max':99}},set()),
               ({'duration':{'min':0,'max':0}},{a}),({'duration':{'max':60}},{a,b}),({'duration':{'min':60}},{b,c,l}),
               ({'duration':{'unknown':True}},{d}),({'duration':{'max':0,'unknown':True}},{a,d}),
               ({'size':{'min':0,'max':0}},{a}),({'size':{'unknown':True}},{d}),({'size':{'min':20,'max':40}},{b,c,l}),
               ({'subtitles':True},{a,c,l}),({'subtitles':False},{b,d}),
               ({'watch':['unwatched']},{a,d,l}),({'watch':['in_progress']},{b}),({'watch':['watched']},{c}),
               ({'tags':['教育']},{a,c}),({'tags':['教育','科研']},{a,b,c}),({'q':'中文'},{a,b}),
               ({'type':['audio'],'source':['sub:2'],'author':['Alice'],'size':{'max':20},'subtitles':False,'watch':['in_progress'],'tags':['科研']},{b})]
        for filters,expected in cases:
            with self.subTest(filters=filters):
                response=self.get(filters);self.assertEqual(response.status_code,200,response.json)
                self.assertEqual({row['id'] for row in response.json['items']},expected)
                self.assertEqual(response.json['total'],len(expected))
                self.assertNotIn('HIDDEN_SECRET',response.text);self.assertNotIn('FOREIGN_SECRET',response.text)

    def test_all_sorts_keyset_duplicates_and_unknown_last(self):
        self.seed()
        for field in library_query.SORT_FIELDS:
            for direction in ('asc','desc'):
                sort={'field':field,'direction':direction};expected=self.get(sort=sort).json['items'];rows=[];cursor=''
                for _ in range(10):
                    response=self.get(sort=sort,limit=2,**({'cursor':cursor} if cursor else {}))
                    self.assertEqual(response.status_code,200,response.json)
                    rows+=response.json['items'];cursor=response.json['next_cursor']
                    if not cursor:break
                self.assertEqual([row['id'] for row in rows],[row['id'] for row in expected])
                self.assertEqual(len({row['id'] for row in rows}),5)
                if field in ('duration','size','author'):self.assertEqual(rows[-1]['id'],self.d)
        first=self.get(sort={'field':'title','direction':'asc'},limit=2).json
        saved=library_query.serializer().loads(first['next_cursor'])
        self.assertIs(type(saved['anchor']),int)
        self.assertNotIn('中文',json.dumps(saved,ensure_ascii=False))

    def test_unknown_zero_and_no_filesystem_work_during_query(self):
        self.seed()
        with patch.object(library_facts.Path,'stat',side_effect=AssertionError('foreground stat')):
            response=self.get({'size':{'max':0}})
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(response.json['items'][0]['size'],0)
        self.assertEqual(response.json['items'][0]['duration'],0)

    def test_new_matching_content_and_watch_completion_update_membership(self):
        now=time.time()
        ident=self.sample('Smart collection match',now-86400,size=10,duration=20)
        core.q("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,0,'Subtitle')",(ident,))
        self.build();rule={'recent_days':30,'watch':['unwatched'],'subtitles':True}
        self.assertEqual([row['id'] for row in self.get(rule).json['items']],[ident])
        core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,20,20,1,?)",(ident,now))
        self.assertEqual(self.get(rule).json['items'],[])

    def test_pending_backfill_is_explicit_and_progress_does_not_invalidate_cursor(self):
        self.seed();first=self.get(limit=2).json;revision=library_facts.state()['revision']
        core.q('UPDATE jobs SET progress=42,speed=?,updated=9 WHERE id=?',('synthetic',self.a))
        core.q('UPDATE watch SET pos=21 WHERE job_id=?',(self.b,))
        core.q("UPDATE seg SET text='New subtitle words' WHERE ref=?",(self.a,))
        self.assertEqual(library_facts.state()['revision'],revision)
        self.assertEqual(self.get(limit=2,cursor=first['next_cursor']).status_code,200)
        self.sample('New result',1000)
        pending=self.get();self.assertEqual(pending.status_code,200,pending.json)
        self.assertTrue(pending.json['indexing']);self.assertIsNone(pending.json['snapshot']);self.assertIsNone(pending.json['next_cursor'])
        self.assertEqual({item['id'] for item in pending.json['items']},{self.a,self.b,self.c,self.d,self.link})
        self.build()
        self.assertEqual(self.get(limit=2,cursor=first['next_cursor']).status_code,409)

    def test_cursor_binds_filter_and_owner_and_permission_guard_is_live(self):
        self.seed();cursor=self.get(limit=2).json['next_cursor']
        self.assertEqual(self.get({'type':['video']},cursor=cursor).status_code,409)
        self.assertEqual(self.bob.get('/api/library/query',query_string={'cursor':cursor}).status_code,403)
        original=library_query.predicate
        def revoke(rule,at):
            with read_connection.live():core.q("UPDATE devices SET user=NULL WHERE user='alice'")
            return original(rule,at)
        with patch.object(library_query,'predicate',side_effect=revoke):response=self.get()
        self.assertEqual(response.status_code,403)
        self.assertNotIn('中文',response.text)

    def test_new_owner_assignment_invalidates_existing_query_snapshot(self):
        self.seed();first=self.get(limit=2).json
        other=self.sample('Assigned later',1000,owner='user:bob');self.build()
        first=self.get(limit=2).json
        core.q("UPDATE jobs SET owner='user:alice' WHERE id=?",(other,));self.build()
        self.assertEqual(self.get(limit=2,cursor=first['next_cursor']).status_code,409)

    def test_rule_validation_rejects_injection_nonfinite_and_unknown_fields(self):
        bad=[{'bogus':['x']},{'duration':{'min':True}},{'size':{'min':1.2}},{'added':{'min':float('nan')}},
             {'duration':{'min':20,'max':10}},{'subtitles':1},{'type':['video OR 1=1']},{'watch':['done']},{'author':'Alice'}]
        for filters in bad:
            with self.subTest(filters=filters):self.assertEqual(self.get(filters).status_code,400)
        self.assertEqual(self.get(sort={'field':'title;DROP TABLE jobs','direction':'asc'}).status_code,400)
        self.assertEqual(self.alice.get('/api/library/query',query_string={'rule':'{"version":true}'}).status_code,400)

    def test_missing_member_and_outside_path_remain_unknown(self):
        ident=self.sample('Incomplete',1,'A',10,4)
        row=core.q('SELECT files FROM jobs WHERE id=?',(ident,),one=True)
        files=json.loads(row['files'])+[str(self.media/'missing.mp4')]
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps(files),ident))
        outside=self.path/'outside.mp4';outside.write_bytes(b'not-managed')
        other=self.sample('Outside',2)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(outside)]),other))
        self.build();rows=self.get().json['items']
        self.assertTrue(all(row['duration'] is None and row['size'] is None for row in rows))

    def test_late_probe_invalidates_both_source_and_shared_reference(self):
        original=self.sample('Original',1,size=10)
        linked=self.job('user:alice','Shared')
        core.q("UPDATE jobs SET ref=?,status='linked' WHERE id=?",(original,linked))
        self.build()
        self.assertEqual(len(self.get({'duration':{'unknown':True}}).json['items']),2)
        path=self.media/(str(original)+'.mp4')
        core.q('INSERT INTO probes(path,mtime,duration,vcodec) VALUES(?,?,45,?)',(str(path),path.stat().st_mtime,'h264'))
        pending=self.get();self.assertEqual(pending.status_code,200,pending.json)
        self.assertTrue(pending.json['indexing']);self.assertEqual(pending.json['items'],[]);self.assertIsNone(pending.json['snapshot'])
        self.build()
        self.assertEqual({row['id'] for row in self.get({'duration':{'min':45,'max':45}}).json['items']},{original,linked})

    def test_background_addition_visible_within_ten_seconds(self):
        import threading
        stop=threading.Event();thread=library_facts.start_background(stop)
        self.addCleanup(lambda:(stop.set(),thread.join(5)))
        ident=self.sample('New smart match',time.time()-100,size=10,duration=20)
        core.q("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,0,'Subtitle')",(ident,))
        start=time.monotonic();ids=[]
        while time.monotonic()-start<10:
            response=self.get({'recent_days':30,'watch':['unwatched'],'subtitles':True})
            if response.status_code==200:
                ids=[row['id'] for row in response.json['items']]
                if ident in ids:break
            else:self.assertIn(response.status_code,(409,503))
            time.sleep(.05)
        self.assertIn(ident,ids)
        self.assertLess(time.monotonic()-start,10)
        core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,20,20,1,?)",(ident,time.time()))
        self.assertEqual(self.get({'recent_days':30,'watch':['unwatched'],'subtitles':True}).json['items'],[])

    def test_smart_collection_reuses_saved_searches_and_keeps_legacy_contract(self):
        rule={'version':1,'filters':{'recent_days':30,'watch':['unwatched'],'subtitles':True},'sort':{'field':'added','direction':'desc'}}
        body={'name':'最近未看的字幕视频','rule':rule}
        first=self.alice.post('/api/library/collections',json=body)
        self.assertEqual(first.status_code,200,first.json)
        item=first.json['item'];self.assertEqual(item['rule'],rule);self.assertEqual(item['mode'],'library');self.assertEqual(item['q'],'')
        again=self.alice.post('/api/library/collections',json=body)
        self.assertFalse(again.json['created']);self.assertEqual(again.json['item']['id'],item['id'])
        self.assertEqual(self.bob.get('/api/searches/'+str(item['id'])).status_code,404)
        legacy=self.alice.post('/api/searches',json={'name':'旧搜索','q':'字幕','mode':'exact'})
        self.assertEqual(legacy.status_code,200,legacy.json)
        self.assertEqual(set(legacy.json['item']),{'id','name','q','mode','private','created','updated'})
        listing=self.alice.get('/api/searches').json
        self.assertEqual({row['mode'] for row in listing['items']},{'library','exact'})
        self.assertEqual(core.q('SELECT COUNT(*) FROM saved_searches',one=True)[0],2)

    def test_private_smart_rule_disappears_when_locked(self):
        from shiguang import web
        rule={'version':1,'filters':{'author':['私密作者']}}
        body={'name':'PRIVATE_RULE_NAME','rule':rule,'expected_private':True}
        token={'secret-unlock':{'owner':'user:alice','expires':time.time()+60,'reveal':True}}
        with patch.dict(web.privacy_tokens,token,clear=True):
            response=self.alice.post('/api/library/collections',json=body,headers={'X-Privacy-Token':'secret-unlock'})
            self.assertEqual(response.status_code,200,response.json)
            self.assertTrue(response.json['item']['private'])
            ident=response.json['item']['id']
            self.assertNotIn('PRIVATE_RULE_NAME',self.alice.get('/api/searches').text)
            self.assertEqual(self.alice.get('/api/searches/'+str(ident)).status_code,404)
            self.assertEqual(self.alice.post('/api/library/collections',json=body).status_code,403)
            self.assertEqual(self.alice.post('/api/library/collections',json=body,headers={'X-Privacy-Token':'expired'}).status_code,403)

    def test_saved_rule_read_rechecks_device_after_loading_record(self):
        from shiguang import saved_search
        response=self.alice.post('/api/library/collections',json={'name':'REVOKED_RULE_NAME','rule':{'version':1}})
        self.assertEqual(response.status_code,200,response.json)
        ident=response.json['item']['id'];original=saved_search.q
        def revoke(sql,args=(),one=False):
            result=original(sql,args,one)
            if sql.startswith('SELECT * FROM saved_searches WHERE id='):
                core.q("UPDATE devices SET user=NULL WHERE user='alice'")
            return result
        with patch.object(saved_search,'q',side_effect=revoke):response=self.alice.get('/api/searches/'+str(ident))
        self.assertEqual(response.status_code,403)
        self.assertNotIn('REVOKED_RULE_NAME',response.text)

    def test_plain_keyword_keeps_metadata_subtitles_and_literal_characters(self):
        self.seed()
        core.q("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,0,'只有字幕包含这句话')",(self.a,))
        core.q('UPDATE jobs SET analysis=? WHERE id=?',(json.dumps({'title':'Literal 100%_case','summary':'special metadata phrase','library':'Videos'}),self.b))
        self.build()
        self.assertEqual([row['id'] for row in self.get({'text':'只有字幕包含'}).json['items']],[self.a])
        self.assertEqual([row['id'] for row in self.get({'text':'special metadata'}).json['items']],[self.b])

        self.assertEqual([row['id'] for row in self.get({'text':'100%_case'}).json['items']],[self.b])
        self.assertEqual(self.get({'text':'只有字幕包含','subtitles':False}).json['items'],[])
        from shiguang import search_index
        for name in search_index.TABLES:
            for _ in range(30):
                status=search_index.status()[name]
                if not status['supported'] or status['ready']:break
                search_index.build_batch(core.DB,name,limit=256)
        self.assertEqual([row['id'] for row in self.get({'text':'只有字幕包含'}).json['items']],[self.a])
        self.assertEqual([row['id'] for row in self.get({'text':'special metadata'}).json['items']],[self.b])

    def test_subtitle_edit_invalidates_keyword_cursor_but_keeps_plain_cursor(self):
        self.seed();plain=self.get(limit=1).json;keyword=self.get({'text':'Synthetic'},limit=1).json
        self.assertTrue(keyword['next_cursor'])
        core.q("UPDATE seg SET text='Changed words' WHERE ref=?",(self.a,))
        self.assertEqual(self.get(limit=1,cursor=plain['next_cursor']).status_code,200)
        self.assertEqual(self.get({'text':'Synthetic'},limit=1,cursor=keyword['next_cursor']).status_code,409)

    def test_first_keyword_snapshot_survives_edit_with_update_marker(self):
        self.seed();original=library_query.predicate
        def edit(rule,at):
            with read_connection.live():core.q("UPDATE seg SET text='Changed words' WHERE ref=?",(self.a,))
            return original(rule,at)
        with patch.object(library_query,'predicate',side_effect=edit):response=self.get({'text':'Synthetic'},limit=1)
        self.assertEqual(response.status_code,200,response.json)
        self.assertTrue(response.json['library_updated']);self.assertFalse(response.json['more']);self.assertIsNone(response.json['next_cursor'])

    def test_post_queries_match_get_without_private_conditions_in_url(self):
        self.seed();rule={'version':1,'filters':{'author':['Alice'],'subtitles':True},'sort':{'field':'title','direction':'asc'}}
        expected=self.alice.get('/api/library/query',query_string={'rule':json.dumps(rule)}).json
        response=self.alice.post('/api/library/query',json={'rule':rule,'limit':30})
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(response.json['items'],expected['items']);self.assertEqual(response.json['total'],expected['total'])
        for body in [{'rule':rule,'cursor':42},{'rule':rule,'limit':True},{'rule':rule,'action':'delete'}]:
            self.assertEqual(self.alice.post('/api/library/query',json=body).status_code,400)

    def test_broad_and_sparse_subtitle_hits_keep_literal_scope_and_late_matches(self):
        self.seed()
        foreign=core.q('SELECT ref FROM jobs WHERE id=?',(self.link,),one=True)[0]
        with core.db_lock:
            core.DB.executemany("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,?,?)",[(ref,n,'COMMON_LARGE_100%_needle') for n,ref in enumerate([self.a,self.b,self.hidden,foreign]*75)])
            core.DB.execute("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,999,'COMMON_LARGE_100%_needle')",(self.c,))
            core.DB.execute("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,1000,'RARE_LITERAL_100%_needle')",(foreign,))
            core.DB.execute("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,1001,'COMMON_LARGE_100x_needle')",(self.d,));core.DB.commit()
        self.build()
        def verify():
            broad=self.get({'text':'COMMON_LARGE_100%_needle'});self.assertEqual(broad.status_code,200,broad.json)
            self.assertEqual({item['id'] for item in broad.json['items']},{self.a,self.b,self.c,self.link})
            sparse=self.get({'text':'RARE_LITERAL_100%_needle'});self.assertEqual(sparse.status_code,200,sparse.json)
            self.assertEqual([item['id'] for item in sparse.json['items']],[self.link])
            self.assertNotIn('HIDDEN_SECRET',broad.text);self.assertNotIn('FOREIGN_SECRET',broad.text)
        verify()
        from shiguang import search_index
        for name in search_index.TABLES:
            for _ in range(30):
                status=search_index.status()[name]
                if not status['supported'] or status['ready']:break
                search_index.build_batch(core.DB,name,limit=256)
        verify()

    def test_medium_density_subtitles_keep_late_literal_matches_and_scoped_pages(self):
        self.seed()
        foreign=core.q('SELECT ref FROM jobs WHERE id=?',(self.link,),one=True)[0]
        unlinked=self.sample('UNLINKED_SECRET',700,owner='user:bob')
        rows=[]
        for n in range(300):
            rows.append((self.a,n*8,'MIDDLE_100%_needle'))
            rows.extend((self.b,n*8+k,'Unrelated filler') for k in range(1,8))
        rows.extend((ref,3000,'MIDDLE_100%_needle') for ref in (self.c,foreign,self.hidden,unlinked))
        rows.append((self.d,3001,'MIDDLE_100x_needle'))
        with core.db_lock:
            core.DB.executemany("INSERT INTO seg(kind,ref,part,t,text) VALUES('job',?,0,?,?)",rows);core.DB.commit()
        self.build()
        def verify():
            response=self.get({'text':'MIDDLE_100%_needle'},limit=1)
            self.assertEqual(response.status_code,200,response.json)
            first=response.json;actual=[item['id'] for item in first['items']];cursor=first['next_cursor']
            self.assertEqual(first['total'],3)
            while cursor:
                response=self.get({'text':'MIDDLE_100%_needle'},limit=1,cursor=cursor)
                self.assertEqual(response.status_code,200,response.json)
                self.assertEqual(response.json['total'],3)
                actual.extend(item['id'] for item in response.json['items']);cursor=response.json['next_cursor']
            self.assertEqual(actual,[self.link,self.c,self.a])
        verify()
        from shiguang import search_index
        for name in search_index.TABLES:
            for _ in range(100):
                state=search_index.status()[name]
                if not state['supported'] or state['ready']:break
                search_index.build_batch(core.DB,name,limit=256)
        verify()

    def test_cached_query_reuses_rows_but_rechecks_revoked_device(self):
        self.seed();original=core.q;calls=[]
        def track(sql,args=(),one=False):
            if sql.startswith('WITH visible AS'):calls.append(sql)
            return original(sql,args,one)
        with patch.object(query_cache,'library',query_cache.QueryCache(ttl=60)),patch.object(core,'q',side_effect=track):
            first=self.get();second=self.get()
            self.assertEqual(first.json['items'],second.json['items']);self.assertEqual(len(calls),1)
            core.q("UPDATE devices SET user=NULL WHERE user='alice'")
            denied=self.alice.get('/api/library/query',headers={'X-Storage-Owner':'user:alice'})
            self.assertEqual(denied.status_code,403);self.assertNotIn('中文',denied.text)
            self.assertEqual(len(calls),1)
            anonymous=self.get();self.assertEqual(anonymous.status_code,200,anonymous.json)
            self.assertEqual(anonymous.json['items'],[]);self.assertEqual(anonymous.json['total'],0)

    def test_private_cached_rows_cannot_cross_lock_or_account_boundaries(self):
        from shiguang import web
        self.seed();tokens={'cached-unlock':{'owner':'user:alice','expires':time.time()+60,'reveal':True}}
        with patch.object(query_cache,'library',query_cache.QueryCache(ttl=60)),patch.object(web,'privacy_tokens',tokens):
            private=self.alice.get('/api/library/query',headers={'X-Privacy-Token':'cached-unlock'}).json
            self.assertEqual([row['id'] for row in private['items']],[self.hidden])
            public=self.get();self.assertEqual(public.json['total'],5);self.assertNotIn('HIDDEN_SECRET',public.text)
            other=self.bob.get('/api/library/query');self.assertNotIn('HIDDEN_SECRET',other.text)
            self.assertNotIn(self.a,{row['id'] for row in other.json['items']})
            tokens.clear()
            denied=self.alice.get('/api/library/query',headers={'X-Privacy-Token':'cached-unlock'})
            self.assertEqual(denied.status_code,403);self.assertNotIn('HIDDEN_SECRET',denied.text)
            self.assertNotIn('HIDDEN_SECRET',self.get().text)

    def test_cached_query_invalidates_after_watch_and_text_membership_changes(self):
        self.seed()
        with patch.object(query_cache,'library',query_cache.QueryCache(ttl=60)):
            first=self.get({'watch':['unwatched']}).json
            self.assertIn(self.a,{row['id'] for row in first['items']})
            core.q("INSERT INTO watch(owner,job_id,pos,done) VALUES('user:alice',?,1,1)",(self.a,))
            changed=self.get({'watch':['unwatched']}).json
            self.assertNotIn(self.a,{row['id'] for row in changed['items']})
            first=self.get({'text':'Synthetic'}).json;self.assertIn(self.a,{row['id'] for row in first['items']})
            core.q("UPDATE seg SET text='Changed words' WHERE ref=?",(self.a,))
            self.assertNotIn(self.a,{row['id'] for row in self.get({'text':'Synthetic'}).json['items']})

    def test_permission_revoked_after_cache_hit_still_discards_response(self):
        self.seed();cache=query_cache.QueryCache(ttl=60)
        with patch.object(query_cache,'library',cache):
            self.assertEqual(self.get().status_code,200);original=cache.read
            def revoke(*args,**kwargs):
                rows=original(*args,**kwargs)
                with read_connection.live():core.q("UPDATE devices SET user=NULL WHERE user='alice'")
                return rows
            with patch.object(cache,'read',side_effect=revoke):denied=self.get()
        self.assertEqual(denied.status_code,403);self.assertNotIn('中文',denied.text)

    def test_first_backfill_still_reports_preparing_until_complete(self):
        ident=self.sample('First indexed record',100)
        response=self.get();self.assertEqual(response.status_code,503,response.json)
        self.assertTrue(response.json['indexing']);self.assertNotIn('items',response.json)
        self.build();response=self.get();self.assertEqual(response.status_code,200,response.json)
        self.assertFalse(response.json['indexing']);self.assertEqual([item['id'] for item in response.json['items']],[ident])
        self.assertTrue(library_facts.state()['initialized'])

    def test_download_claim_does_not_block_existing_filter_results(self):
        self.seed();queued=self.job('user:alice','Queued transfer')
        core.q("UPDATE jobs SET status='queued' WHERE id=?",(queued,));self.build()
        expected=[row['id'] for row in self.get().json['items']]
        core.q("UPDATE jobs SET status='downloading' WHERE id=?",(queued,))
        response=self.get();self.assertEqual(response.status_code,200,response.json)
        self.assertTrue(response.json['indexing']);self.assertEqual([row['id'] for row in response.json['items']],expected)
        self.assertFalse(response.json['more']);self.assertIsNone(response.json['snapshot'])
        before=response.json['revision'];self.build();after=self.get()
        self.assertFalse(after.json['indexing']);self.assertGreater(after.json['revision'],before)
        self.assertIsInstance(after.json['snapshot'],str)

    def test_incremental_publication_advances_revision_without_issuing_partial_cursor(self):
        self.seed()
        for n in range(5):self.sample('Pending result '+str(n),1000+n)
        pending=self.get(limit=1);self.assertEqual(pending.status_code,200,pending.json)
        before=pending.json['revision'];self.assertTrue(pending.json['indexing']);self.assertIsNone(pending.json['next_cursor'])
        library_facts.build_batch(limit=1)
        middle=self.get(limit=1);self.assertEqual(middle.status_code,200,middle.json)
        self.assertTrue(middle.json['indexing']);self.assertGreater(middle.json['revision'],before);self.assertIsNone(middle.json['snapshot'])
        self.build();ready=self.get(limit=1)
        self.assertFalse(ready.json['indexing']);self.assertGreater(ready.json['revision'],middle.json['revision']);self.assertTrue(ready.json['next_cursor'])

    def test_readiness_schema_upgrade_is_serialized_and_retains_completed_backfill(self):
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor
        self.seed()
        with core.db_lock:
            core.DB.execute('ALTER TABLE library_fact_state DROP COLUMN initialized');core.DB.commit()
        def upgrade(_):
            db=sqlite3.connect(core.DB_PATH,timeout=5)
            try:library_facts.install(db)
            finally:db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(upgrade,range(2)))
        self.assertTrue(library_facts.state()['initialized']);self.assertTrue(library_facts.state()['ready'])
        self.assertEqual(self.get().status_code,200)



if __name__=='__main__':unittest.main()

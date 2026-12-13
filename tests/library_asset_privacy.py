"""Thumbnail privacy gate using disposable accounts/files, never production state."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('asset_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,web,library,thumbnail_access
observations=[]


class AssetPrivacyTests(unittest.TestCase):
    setUp=fixtures.HomeSearchTests.setUp
    client=fixtures.HomeSearchTests.client
    collection=fixtures.HomeSearchTests.collection
    job=fixtures.HomeSearchTests.job

    def asset(self,private=False):
        ident=self.job('user:alice','Synthetic cover record')
        path=self.path/'synthetic-cover.jpg';path.write_bytes(b'only a disposable test thumbnail')
        core.q('UPDATE jobs SET thumb=? WHERE id=?',(str(path),ident))
        if private:core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([ident]),))
        return ident

    def observed(self,label,response):
        observations.append({'case':label,'status':response.status_code,'cache_control':response.headers.get('Cache-Control')})
        return response

    def test_public_cover_requires_current_ownership(self):
        ident=self.asset()
        self.assertEqual(self.observed('public_owner',self.alice.get('/thumb/'+str(ident))).status_code,200)
        self.assertEqual(self.observed('foreign_owner',self.bob.get('/thumb/'+str(ident))).status_code,404)

    def test_locked_private_cover_cannot_be_read_directly(self):
        ident=self.asset(private=True)
        listed=self.alice.get('/api/jobs',query_string={'only':'1','ids':str(ident)})
        self.assertEqual(listed.status_code,200)
        self.assertFalse(listed.json['jobs'],'library already conceals this record')
        response=self.observed('locked_private_owner',self.alice.get('/thumb/'+str(ident)))
        self.assertEqual(response.status_code,404,'a locked hidden cover must not bypass library privacy')

    def test_unlocked_private_cover_is_not_stored_in_http_cache(self):
        ident=self.asset(private=True)
        with patch.dict(web.privacy_tokens,{'synthetic-unlock':{'owner':'user:alice','expires':time.time()+60,'reveal':True}},clear=True):
            response=self.observed('unlocked_private_owner',self.alice.get('/thumb/'+str(ident),headers={'X-Privacy-Token':'synthetic-unlock'}))
        self.assertEqual(response.status_code,200)
        self.assertIn('no-store',response.headers.get('Cache-Control',''))

    def reveal(self):
        token='synthetic-unlock'
        web.privacy_tokens[token]={'owner':'user:alice','expires':time.time()+60,'reveal':True}
        return {'X-Privacy-Token':token}

    def test_old_signed_private_cover_is_not_an_unlock(self):
        ident=self.asset(True);token=library.media_token(ident,0)
        self.assertEqual(self.bob.get(f'/thumb/{ident}?t={token}').status_code,404)
        self.assertEqual(self.alice.get(f'/thumb/{ident}?t={token}').status_code,404)

    def test_public_signed_cover_remains_available_without_owner_cookie(self):
        ident=self.asset();token=library.media_token(ident,0)
        response=core.app.test_client().get(f'/thumb/{ident}?t={token}')
        self.assertEqual(response.status_code,200)
        self.assertIn('no-store',response.headers['Cache-Control'])

    def test_private_share_is_bound_to_recipient_and_live_revocation(self):
        ident=self.asset(True);token=library.media_token(ident,0)
        core.q("INSERT INTO shares(code,job_id,owner,created,device) VALUES('qa-share',?,'user:alice',? ,?)",(ident,time.time(),'b'*32))
        self.assertEqual(self.bob.get(f'/thumb/{ident}?t={token}').status_code,200)
        self.assertEqual(core.app.test_client().get(f'/thumb/{ident}?t={token}').status_code,404)
        core.q("UPDATE shares SET revoked=1 WHERE code='qa-share'")
        self.assertEqual(self.bob.get(f'/thumb/{ident}?t={token}').status_code,404)

    def test_cover_permission_is_rechecked_after_file_open(self):
        ident=self.asset();original=web.send_file
        def revoke(*args,**kwargs):
            response=original(*args,**kwargs)
            core.q('UPDATE jobs SET owner=? WHERE id=?',('user:bob',ident))
            return response
        with patch.object(web,'send_file',revoke):
            response=self.alice.get('/thumb/'+str(ident))
        self.assertEqual(response.status_code,404)
        self.assertEqual(response.data,b'')

    def test_private_cast_artwork_is_revoked_by_lock(self):
        ident=self.asset(True);headers=self.reveal();captured=[]
        original=web.send_file
        def create(*args,**kwargs):
            captured.append(thumbnail_access.cast_url(ident,'http://localhost'))
            return original(*args,**kwargs)
        with patch.object(web,'send_file',create):
            self.assertEqual(self.alice.get('/thumb/'+str(ident),headers=headers).status_code,200)
        from urllib.parse import urlsplit
        uri=urlsplit(captured[0]);path=uri.path+'?'+uri.query
        anonymous=core.app.test_client()
        self.assertIn('?a=',path)
        self.assertNotIn(headers['X-Privacy-Token'],path)
        self.assertEqual(anonymous.get(path).status_code,200)
        self.assertEqual(self.alice.post('/api/privacy/lock',headers=headers).status_code,204)
        self.assertEqual(anonymous.get(path).status_code,404)
        self.assertEqual(self.alice.get('/thumb/'+str(ident),headers=headers).status_code,404)

    def test_expired_and_menu_only_tokens_do_not_reveal(self):
        ident=self.asset(True);headers=self.reveal()
        web.privacy_tokens['synthetic-unlock']['reveal']=False
        self.assertEqual(self.alice.get('/thumb/'+str(ident),headers=headers).status_code,404)
        web.privacy_tokens['synthetic-unlock'].update(reveal=True,expires=time.time()-1)
        self.assertEqual(self.alice.get('/thumb/'+str(ident),headers=headers).status_code,404)

    def test_hidden_frame_does_not_start_media_probe_or_ffmpeg(self):
        ident=self.asset(True)
        with patch.object(library,'job_media') as probe,patch.object(web.subprocess,'run') as process:
            response=self.alice.get(f'/frame/{ident}/0?t=20')
        self.assertEqual(response.status_code,404)
        probe.assert_not_called();process.assert_not_called()

    def test_tag_alias_privacy_matches_list_policy(self):
        ident=self.asset()
        core.q('UPDATE jobs SET analysis=? WHERE id=?',(json.dumps({'tags':['Secret Alias']}),ident))
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice',?,'[]')",(json.dumps(['secret']),))
        core.q("INSERT INTO kv(k,v) VALUES('tag_aliases',?)",(json.dumps({'Secret Alias':'secret'}),))
        self.assertEqual(self.alice.get('/thumb/'+str(ident)).status_code,404)
        self.assertEqual(self.alice.get('/thumb/'+str(ident),headers=self.reveal()).status_code,200)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(AssetPrivacyTests))
    report={'scope':'disposable thumbnail authorization/cache regression; no production requests',
            'source_sha256':{name:hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in ('shiguang/web.py','shiguang/library.py','shiguang/thumbnail_access.py','shiguang/share.py')},
            'test_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'observations':observations,
            'tests':result.testsRun,'failures':[(str(test),text) for test,text in result.failures],
            'errors':[(str(test),text) for test,text in result.errors],'passed':result.wasSuccessful()}
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,indent=2)+'\n')
    sys.exit(0 if report['passed'] else 1)

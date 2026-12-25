"""Revocable media grants, source binding, Range, subtitles and live streams."""
import importlib.util,json,os,sqlite3,time,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('stream_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,web,library,media_access as access

class MediaAccessTests(unittest.TestCase):
    client=fixtures.HomeSearchTests.client
    collection=fixtures.HomeSearchTests.collection
    job=fixtures.HomeSearchTests.job
    def setUp(self):
        fixtures.HomeSearchTests.setUp(self)
        self.media=self.path/'media';self.media.mkdir()
        p=patch.object(core,'MEDIA',self.media);p.start();self.addCleanup(p.stop)
        self.file=self.media/'片段.mp4';self.content=bytes(range(256))*1024;self.file.write_bytes(self.content)
        self.jid=self.job('user:alice','Private stream QA')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.file)]),self.jid))
    def detail(self,headers=None):
        response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid},headers=headers)
        self.assertEqual(response.status_code,200,response.json)
        return response.json['jobs'][0]['media'][0]
    def reveal(self):
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?) ON CONFLICT(owner) DO UPDATE SET ids=excluded.ids",(json.dumps([self.jid]),))
        web.privacy_tokens['unit-unlock']={'owner':'user:alice','reveal':True,'expires':time.time()+60}
        return {'X-Privacy-Token':'unit-unlock'}
    def test_cookie_less_capability_plays_and_reuses_existing_grant(self):
        item=self.detail();self.assertIn('?t=m2.',item['src'])
        self.assertEqual(self.detail()['src'],item['src'])
        self.assertEqual(core.q('SELECT COUNT(*) FROM media_stream_grants',one=True)[0],1)
        response=core.app.test_client().get(item['src']);self.assertEqual(response.status_code,200)
        self.assertEqual(response.data,self.content);self.assertIn('no-store',response.headers['Cache-Control']);response.close()
    def test_private_lock_invalidates_old_capability_without_owner_cookie(self):
        headers=self.reveal();item=self.detail(headers);guest=core.app.test_client()
        response=guest.get(item['src']);self.assertEqual(response.status_code,200);response.close()
        self.assertEqual(self.alice.post('/api/privacy/lock',headers=headers).status_code,204)
        self.assertEqual(guest.get(item['src']).status_code,404)
        self.assertEqual(guest.head(item['src']+'&listen=1').status_code,404)
        self.assertEqual(self.alice.get(item['src']).status_code,404)
    def test_old_legacy_signature_is_not_an_unlock(self):
        self.reveal();old=library.media_token(self.jid,0)
        self.assertEqual(core.app.test_client().get(f'/play/{self.jid}/0?t={old}').status_code,404)
        self.assertEqual(self.alice.get(f'/play/{self.jid}/0?t={old}').status_code,404)
    def test_signed_stream_cannot_override_different_logged_in_account(self):
        item=self.detail()
        for url in [item['src'],item['original_src'],*item.get('subsrc',[])]:
            self.assertEqual(self.bob.get(url).status_code,404)
        with core.app.test_client().get(item['src']) as response:
            self.assertEqual(response.status_code,200)

    def test_public_session_without_capability_still_works(self):
        response=self.alice.get(f'/play/{self.jid}/0');self.assertEqual(response.status_code,200);response.close()
        self.assertEqual(self.bob.get(f'/play/{self.jid}/0').status_code,404)
    def test_device_unbind_then_same_device_relogin_never_revives_old_capability(self):
        src=self.detail()['src'];core.q("UPDATE devices SET user=NULL WHERE id=?",('a'*32,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q("UPDATE devices SET user='alice' WHERE id=?",('a'*32,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        self.assertNotEqual(self.detail()['src'],src)
    def test_delete_reinsert_device_never_revives_old_capability(self):
        src=self.detail()['src'];core.q('DELETE FROM devices WHERE id=?',('a'*32,))
        core.q("INSERT INTO devices(id,user,ip,seen) VALUES(?,'alice','127.0.0.1',0)",('a'*32,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_password_change_and_restore_never_revives_old_capability(self):
        src=self.detail()['src'];core.q("UPDATE users SET pw='changed' WHERE name='alice'");core.q("UPDATE users SET pw='' WHERE name='alice'")
        self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_account_switch_and_admin_role_restore_do_not_revive_old_capability(self):
        src=self.detail()['src'];core.q("UPDATE devices SET user='bob' WHERE id=?",('a'*32,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q("UPDATE devices SET user='alice' WHERE id=?",('a'*32,))
        core.q("UPDATE users SET admin=1 WHERE name='alice'");core.q("UPDATE users SET admin=0 WHERE name='alice'")
        self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_private_expiry_and_public_to_hidden_change_revoke(self):
        public=self.detail()['src'];headers=self.reveal()
        self.assertEqual(core.app.test_client().get(public).status_code,404)
        private=self.detail(headers)['src'];web.privacy_tokens['unit-unlock']['expires']=0
        self.assertEqual(core.app.test_client().get(private).status_code,404)
    def test_record_owner_delete_and_source_version_changes_revoke(self):
        src=self.detail()['src'];before=self.file.stat();self.file.write_bytes(b'x'*len(self.content));os.utime(self.file,ns=(before.st_atime_ns,before.st_mtime_ns))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        src=self.detail()['src'];core.q("UPDATE jobs SET owner='user:bob' WHERE id=?",(self.jid,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q('DELETE FROM jobs WHERE id=?',(self.jid,));self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_tampered_capability_job_or_part_is_denied_without_cookie_fallback(self):
        src=self.detail()['src']
        for bad in [src[:-1]+('0' if src[-1]!='0' else '1'),src.replace(f'/{self.jid}/0',f'/{self.jid}/1'),src.replace(f'/{self.jid}/0',f'/{self.jid+1}/0')]:
            self.assertEqual(self.alice.get(bad).status_code,404)
    def test_expired_or_deleted_grant_is_denied(self):
        src=self.detail()['src'];core.q('UPDATE media_stream_grants SET expires=0')
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        src=self.detail()['src'];core.q('DELETE FROM media_stream_grants');self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_all_normal_range_forms_and_unsatisfiable_range(self):
        src=self.detail()['src'];guest=core.app.test_client()
        for header,expected,start,end in [('bytes=10-19',self.content[10:20],10,19),('bytes=-10',self.content[-10:],len(self.content)-10,len(self.content)-1),('bytes=262140-',self.content[-4:],262140,len(self.content)-1)]:
            response=guest.get(src,headers={'Range':header});self.assertEqual(response.status_code,206)
            self.assertEqual(response.data,expected);self.assertEqual(response.headers['Content-Range'],f'bytes {start}-{end}/{len(self.content)}');response.close()
        response=guest.get(src,headers={'Range':'bytes=999999-'});self.assertEqual(response.status_code,416);self.assertEqual(response.headers['Content-Range'],f'bytes */{len(self.content)}');response.close()
    def test_head_if_range_and_conditional_requests_still_require_live_grant(self):
        src=self.detail()['src'];guest=core.app.test_client();head=guest.head(src)
        self.assertEqual(head.status_code,200);self.assertEqual(head.data,b'');self.assertEqual(head.content_length,len(self.content));etag=head.headers['ETag'];head.close()
        response=guest.get(src,headers={'Range':'bytes=0-2','If-Range':etag});self.assertEqual(response.status_code,206);self.assertEqual(response.data,self.content[:3]);response.close()
        response=guest.get(src,headers={'If-None-Match':etag});self.assertEqual(response.status_code,304);response.close()
        core.q("UPDATE devices SET user=NULL WHERE id=?",('a'*32,));self.assertEqual(guest.get(src,headers={'If-None-Match':etag}).status_code,404)
    def test_original_download_preserves_bytes_filename_and_range(self):
        item=self.detail();response=core.app.test_client().get(item['original_src'],headers={'Range':'bytes=0-31'})
        self.assertEqual(response.status_code,206);self.assertEqual(response.data,self.content[:32]);self.assertIn('attachment',response.headers['Content-Disposition']);self.assertIn('filename*=',response.headers['Content-Disposition']);response.close()
    def test_subtitles_and_bilingual_are_guarded_by_same_capability(self):
        for lang,text in [('en','Hello'),('zh','你好')]:self.file.with_suffix('.'+lang+'.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\n'+text+'\n')
        library._listings.clear();headers=self.reveal();item=self.detail(headers);guest=core.app.test_client()
        for url in item['subsrc']+[item['bilingual']]:
            response=guest.get(url);self.assertEqual(response.status_code,200);self.assertTrue(response.data.startswith(b'WEBVTT'));response.close()
        web.privacy_tokens.clear()
        for url in item['subsrc']+[item['bilingual']]:self.assertEqual(guest.get(url).status_code,404)
    def test_subtitle_internal_symlink_cannot_read_another_managed_file(self):
        target=self.media/'secret.srt';target.write_text('secret subtitle')
        self.file.with_suffix('.en.srt').symlink_to(target);library._listings.clear()
        item=self.detail();self.assertEqual(core.app.test_client().get(item['subsrc'][0]).status_code,404)
    def test_explicit_private_share_survives_sender_lock_but_not_revoke_or_reset(self):
        self.reveal();now=time.time();core.q("INSERT INTO shares(code,job_id,owner,created,device,claimed) VALUES('stream-share',?,'user:alice',?,?,?)",(self.jid,now,'b'*32,now))
        opened=self.bob.post('/api/s/stream-share');self.assertEqual(opened.status_code,200,opened.json);src=opened.json['media'][0]['src']
        web.privacy_tokens.clear();response=core.app.test_client().get(src);self.assertEqual(response.status_code,200);response.close()
        core.q("UPDATE shares SET device=NULL,claimed=NULL WHERE code='stream-share'");self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q("UPDATE shares SET device=?,claimed=? WHERE code='stream-share'",('b'*32,now+1));self.assertEqual(core.app.test_client().get(src).status_code,404)
        opened=self.bob.post('/api/s/stream-share');new=opened.json['media'][0]['src'];core.q("UPDATE shares SET revoked=1 WHERE code='stream-share'");self.assertEqual(core.app.test_client().get(new).status_code,404)
    def test_share_recipient_device_unbind_and_sender_deletion_revoke(self):
        now=time.time();core.q("INSERT INTO shares(code,job_id,owner,created,device,claimed) VALUES('stream-share',?,'user:alice',?,?,?)",(self.jid,now,'b'*32,now))
        src=self.bob.post('/api/s/stream-share').json['media'][0]['src'];core.q("UPDATE devices SET user=NULL WHERE id=?",('b'*32,));self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q("UPDATE devices SET user='bob' WHERE id=?",('b'*32,));src=self.bob.post('/api/s/stream-share').json['media'][0]['src'];core.q("DELETE FROM users WHERE name='alice'");self.assertEqual(core.app.test_client().get(src).status_code,404)
    def test_reordering_other_parts_does_not_serve_a_different_file(self):
        other=self.media/'other.mp4';other.write_bytes(b'other content')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.file),str(other)]),self.jid));src=self.detail()['src']
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(other),str(self.file)]),self.jid))
        response=core.app.test_client().get(src);self.assertEqual(response.status_code,200);self.assertEqual(response.data,self.content);response.close()
    def test_active_stream_rechecks_and_closes_after_revocation(self):
        src=self.detail()['src'];guest=core.app.test_client()
        with patch.object(access,'CHECK_INTERVAL',0):
            response=guest.get(src,buffered=False)
            try:
                first=next(response.response);self.assertEqual(first,self.content[:65536])
                core.q("UPDATE devices SET user=NULL WHERE id=?",('a'*32,))
                with self.assertRaises(PermissionError):list(response.response)
            finally:response.close()
        self.assertEqual(guest.get(src).status_code,404)
    def test_active_private_stream_stops_after_lock(self):
        headers=self.reveal();src=self.detail(headers)['src']
        with patch.object(access,'CHECK_INTERVAL',0):
            response=core.app.test_client().get(src,buffered=False)
            try:
                next(response.response);web.privacy_tokens.clear()
                with self.assertRaises(PermissionError):list(response.response)
            finally:response.close()
    def test_permission_changed_after_file_open_is_denied_before_response(self):
        src=self.detail()['src'];original=access.check
        def revoke(entry):
            core.q("UPDATE devices SET user=NULL WHERE id=?",('a'*32,));return original(entry)
        with patch.object(access,'check',side_effect=revoke):response=core.app.test_client().get(src)
        self.assertEqual(response.status_code,404);self.assertEqual(response.data,b'')
    def test_private_restart_loses_unlock_while_public_grant_survives_connection_reopen(self):
        public=self.detail()['src'];headers=self.reveal();private=self.detail(headers)['src'];web.privacy_tokens.clear()
        core.DB.close();core.DB=sqlite3.connect(core.DB_PATH,check_same_thread=False);core.DB.row_factory=sqlite3.Row;self.addCleanup(core.DB.close)
        self.assertEqual(core.app.test_client().get(private).status_code,404)
        core.q("UPDATE privacy SET ids='[]' WHERE owner='user:alice'")
        response=core.app.test_client().get(public);self.assertEqual(response.status_code,200);response.close()
    def test_grant_capacity_does_not_evict_a_valid_playing_grant(self):
        src=self.detail()['src'];other=self.media/'next.mp4';other.write_bytes(b'next')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.file),str(other)]),self.jid))
        with patch.object(access,'MAX_GRANTS',1):response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.status_code,503)
        response=core.app.test_client().get(src);self.assertEqual(response.status_code,200);response.close()
    def test_grant_storage_contains_no_signature_or_plain_unlock_secret(self):
        headers=self.reveal();src=self.detail(headers)['src'];raw=core.q('SELECT data FROM media_stream_grants',one=True)[0]
        self.assertNotIn('unit-unlock',raw);self.assertNotIn(src.split('?t=')[1],raw)

    def test_cookie_less_ranges_do_not_create_device_or_epoch_rows(self):
        src=self.detail()['src'];before=core.q('SELECT COUNT(*) FROM devices',one=True)[0];epochs=core.q('SELECT COUNT(*) FROM media_actor_epochs',one=True)[0]
        for _ in range(5):
            response=core.app.test_client().get(src,headers={'Range':'bytes=0-1'})
            self.assertEqual(response.status_code,206);self.assertNotIn('Set-Cookie',response.headers);response.close()
        self.assertEqual(core.q('SELECT COUNT(*) FROM devices',one=True)[0],before)
        self.assertEqual(core.q('SELECT COUNT(*) FROM media_actor_epochs',one=True)[0],epochs)

    def test_completed_reference_can_play_and_retained_copy_survives_source_record_removal(self):
        from shiguang import pipeline
        source=self.job('user:bob','Shared source')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.file)]),source))
        core.q("UPDATE jobs SET status='linked',ref=?,files='[]' WHERE id=?",(source,self.jid))
        item=self.detail();response=core.app.test_client().get(item['src']);self.assertEqual(response.status_code,200);self.assertEqual(response.data,self.content);response.close()
        pipeline.finish_links(source);src=self.detail()['src'];core.q('DELETE FROM jobs WHERE id=?',(source,))
        response=core.app.test_client().get(src);self.assertEqual(response.status_code,200);self.assertEqual(response.data,self.content);response.close()

    def hls(self):
        from shiguang import playback_cache
        key=playback_cache.signature(self.file);root=playback_cache.cache_root()/key;root.mkdir(parents=True)
        (root/'media.mp4').write_bytes(self.content)
        (root/'index.m3u8').write_text('#EXTM3U\n#EXT-X-MAP:URI="media.mp4",BYTERANGE="16@0"\n#EXTINF:1,\n#EXT-X-BYTERANGE:32@16\nmedia.mp4\n#EXT-X-ENDLIST\n')
        (root/'source.json').write_text(json.dumps({'signature':key}))
        return key,root

    def test_hls_playlist_preserves_capability_and_media_range_then_lock_revokes_both(self):
        with patch.object(library,'PLAY_CACHE',self.media/'.cache'/'play'):
            headers=self.reveal();key,_=self.hls();item=self.detail(headers)
            self.assertIn('hls_src',item);guest=core.app.test_client();playlist=guest.get(item['hls_src'])
            self.assertEqual(playlist.status_code,200);body=playlist.get_data(as_text=True);playlist.close()
            token=item['src'].split('?t=')[1];self.assertIn('?t='+token,body)
            uri=f'/hls/{self.jid}/0/{key}/media.mp4?t={token}'
            part=guest.get(uri,headers={'Range':'bytes=16-47'});self.assertEqual(part.status_code,206);self.assertEqual(part.data,self.content[16:48]);part.close()
            web.privacy_tokens.clear();self.assertEqual(guest.get(item['hls_src']).status_code,404);self.assertEqual(guest.get(uri).status_code,404)

    def test_hls_rejects_foreign_uris_and_same_mtime_source_rewrite_changes_key(self):
        from shiguang import playback_cache
        with patch.object(library,'PLAY_CACHE',self.media/'.cache'/'play'):
            key,root=self.hls();item=self.detail()
            (root/'index.m3u8').write_text('#EXTM3U\n#EXT-X-MAP:URI = "https://example.test/private"\nmedia.mp4\n')
            self.assertEqual(core.app.test_client().get(item['hls_src']).status_code,404)
            before=self.file.stat();self.file.write_bytes(self.file.read_bytes());os.utime(self.file,ns=(before.st_atime_ns,before.st_mtime_ns))
            self.assertNotEqual(playback_cache.signature(self.file),key)

    def test_external_cookie_less_original_stream_and_hls_are_authorized_by_capability(self):
        __import__('shiguang.playback_cache')
        with patch.object(library,'PLAY_CACHE',self.media/'.cache'/'play'):
            key,_=self.hls();item=self.detail();guest=core.app.test_client()
            for url in [item['src'],item['original_src'],item['hls_src']]:
                response=guest.get(url,environ_overrides={'SERVER_PORT':str(core.EXTERNAL_PORT)})
                self.assertEqual(response.status_code,200,url);response.close()

    def test_ownership_transfer_and_cancel_restore_do_not_revive_old_capability(self):
        src=self.detail()['src'];core.q("UPDATE jobs SET owner='user:bob' WHERE id=?",(self.jid,));core.q("UPDATE jobs SET owner='user:alice' WHERE id=?",(self.jid,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        src=self.detail()['src'];core.q("UPDATE jobs SET status='cancelled' WHERE id=?",(self.jid,));core.q("UPDATE jobs SET status='done' WHERE id=?",(self.jid,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)

    def test_tag_alias_and_source_privacy_changes_are_checked_live(self):
        src=self.detail()['src'];core.q('UPDATE jobs SET analysis=? WHERE id=?',(json.dumps({'tags':['alias-secret']}),self.jid))
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[\"hidden\"]','[]')")
        core.q("INSERT INTO kv(k,v) VALUES('tag_aliases',?)",(json.dumps({'alias-secret':'hidden'}),))
        self.assertEqual(core.app.test_client().get(src).status_code,404)
        core.q("UPDATE privacy SET tags='[]' WHERE owner='user:alice'")
        src=self.detail()['src'];cid=self.collection('user:alice','source-secret',classification='general')
        core.q('UPDATE jobs SET source=? WHERE id=?',(f'crawl:{cid}',self.jid))
        core.q("UPDATE crawls SET source_classification='hidden' WHERE id=?",(cid,))
        self.assertEqual(core.app.test_client().get(src).status_code,404)

    def test_guest_share_code_survives_owner_sign_in_but_old_stream_does_not(self):
        from werkzeug.security import generate_password_hash
        guest=core.app.test_client();guest.get('/api/account');device=guest.get_cookie(web.DEVICE_COOKIE).value
        jid=self.job(device,'Guest-owned share');core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.file)]),jid));now=time.time()
        core.q("INSERT INTO shares(code,job_id,owner,created,device,claimed) VALUES('guest-share',?,?,?,?,?)",(jid,device,now,'b'*32,now))
        old=self.bob.post('/api/s/guest-share').json['media'][0]['src']
        core.q("UPDATE users SET pw=? WHERE name='alice'",(generate_password_hash('qa-migration-password'),))
        login=guest.post('/api/login',json={'name':'alice','password':'qa-migration-password'});self.assertEqual(login.status_code,200,login.json)
        self.assertEqual(core.app.test_client().get(old).status_code,404)
        opened=self.bob.post('/api/s/guest-share');self.assertEqual(opened.status_code,200,opened.json)
        response=core.app.test_client().get(opened.json['media'][0]['src']);self.assertEqual(response.status_code,200);response.close()

    def test_malformed_privacy_metadata_fails_closed_for_existing_capability(self):
        src=self.detail()['src'];core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]','[]')")
        for value in ['not json','null','[]','{"tags":{"bad":"hidden"}}']:
            core.q('UPDATE jobs SET analysis=? WHERE id=?',(value,self.jid))
            self.assertEqual(core.app.test_client().get(src).status_code,404)

if __name__=='__main__':unittest.main(verbosity=2)

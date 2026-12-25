"""Real ingestion, restart cursors, bounded retries and stale/cancelled publication."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('probe_job_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,media_metadata as metadata,media_probe_jobs as jobs,library,web


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires real ffmpeg and ffprobe')
class ProbeJobTests(unittest.TestCase):
    client=fixtures.HomeSearchTests.client
    collection=fixtures.HomeSearchTests.collection
    job=fixtures.HomeSearchTests.job

    @classmethod
    def setUpClass(cls):
        cls.seed=tempfile.TemporaryDirectory(prefix='probe-job-video-');cls.addClassCleanup(cls.seed.cleanup)
        cls.video=Path(cls.seed.name)/'tiny.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','1','-c:v','libx264','-threads','1',
                        '-pix_fmt','yuv420p','-c:a','aac',str(cls.video)],check=True,capture_output=True,timeout=30)

    def setUp(self):
        fixtures.HomeSearchTests.setUp(self)
        self.media=self.path/'media';self.media.mkdir()
        patched=patch.object(core,'MEDIA',self.media);patched.start();self.addCleanup(patched.stop)
        self.source=self.media/'sample.mp4';shutil.copy2(self.video,self.source)
        self.jid=self.job('user:alice','Synthetic video')
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.source)]),self.jid))
        self.db=sqlite3.connect(core.DB_PATH,timeout=.2,check_same_thread=False);self.db.row_factory=sqlite3.Row;self.addCleanup(self.db.close)

    def state(self):return dict(self.db.execute('SELECT * FROM media_probe_jobs WHERE job_id=?',(self.jid,)).fetchone())

    def test_done_record_is_automatically_queued_and_real_probe_fills_both_caches(self):
        before=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertFalse(self.state()['finished']);self.assertTrue(jobs.work_one(self.db))
        rich=metadata.cached(self.db,self.source);self.assertEqual(rich['video'][0]['codec'],'h264')
        self.assertEqual(rich['audio'][0]['codec'],'aac');self.assertAlmostEqual(rich['duration'],1,delta=.15)
        legacy=self.db.execute('SELECT duration,vcodec FROM probes WHERE path=?',(str(self.source),)).fetchone()
        self.assertEqual(legacy['vcodec'],'h264');self.assertAlmostEqual(legacy['duration'],1,delta=.15)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),before)
        self.assertTrue(jobs.work_one(self.db));self.assertTrue(self.state()['finished'])

    def test_rescan_during_library_backfill_refreshes_an_already_pending_job(self):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO library_fact_paths(job_id,path) VALUES(?,?)",(self.jid,str(self.source)))
            self.db.execute("INSERT OR REPLACE INTO library_fact_pending(job_id,version) VALUES(?,0)",(self.jid,))
            self.db.execute("INSERT OR REPLACE INTO probes VALUES(?,0,0,'old')",(str(self.source),))
        self.assertTrue(jobs.work_one(self.db))
        self.assertEqual(self.state()['cursor'],1)
        self.assertEqual(self.db.execute("SELECT vcodec FROM probes WHERE path=?",(str(self.source),)).fetchone()[0],'h264')
        self.assertEqual(self.db.execute("SELECT count(*) FROM library_fact_pending WHERE job_id=?",(self.jid,)).fetchone()[0],1)

    def test_each_work_unit_probes_only_one_file(self):
        other=self.media/'second.mp4';shutil.copy2(self.video,other)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.source),str(other)]),self.jid))
        jobs.work_one(self.db);self.assertEqual(self.state()['cursor'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],1)
        jobs.work_one(self.db);self.assertEqual(self.state()['cursor'],2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],2)

    def test_restartable_backfill_does_not_reset_already_queued_generation(self):
        core.q('DELETE FROM media_probe_jobs')
        self.assertEqual(jobs.backfill(self.db,limit=1),1);generation=self.state()['generation']
        with sqlite3.connect(core.DB_PATH) as restarted:
            restarted.row_factory=sqlite3.Row
            self.assertEqual(jobs.backfill(restarted,limit=1),0)
            self.assertTrue(restarted.execute('SELECT ready FROM media_probe_state').fetchone()[0])
        self.assertEqual(self.state()['generation'],generation)

    def test_changed_record_during_probe_discards_old_publication(self):
        original=metadata.inspect_file
        def change(*args,**kwargs):
            result=original(*args,**kwargs)
            core.q('UPDATE jobs SET files=? WHERE id=?',('[]',self.jid));return result
        with patch.object(metadata,'inspect_file',side_effect=change):jobs.work_one(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM probes').fetchone()[0],0)
        self.assertEqual(self.state()['cursor'],0)

    def test_cancelled_probe_leaves_cursor_and_attempts_for_restart(self):
        stop=threading.Event();original=metadata.inspect_file
        def cancel(*args,**kwargs):
            result=original(*args,**kwargs);stop.set();return result
        with patch.object(metadata,'inspect_file',side_effect=cancel):self.assertFalse(jobs.work_one(self.db,stop))
        self.assertEqual((self.state()['cursor'],self.state()['attempts']),(0,0))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],0)
        self.assertFalse(jobs.work_one(self.db,stop));stop.clear()
        self.assertTrue(jobs.work_one(self.db,stop))

    def test_failures_retry_at_most_three_times_then_record_and_advance(self):
        with patch.object(metadata,'inspect_file',side_effect=metadata.MediaMetadataError('probe_failed')) as probe:
            for attempt in range(3):
                self.assertTrue(jobs.work_one(self.db))
                core.q('UPDATE media_probe_jobs SET retry_at=0 WHERE job_id=?',(self.jid,))
            self.assertEqual(probe.call_count,3)
            self.assertEqual((self.state()['cursor'],self.state()['error_count']),(1,1))
            self.assertTrue(jobs.work_one(self.db));self.assertFalse(jobs.work_one(self.db))
            self.assertEqual(probe.call_count,3)
        failure=self.db.execute('SELECT * FROM media_probe_failures').fetchone()
        self.assertEqual(failure['error'],'probe_failed');self.assertTrue(failure['version'])

    def test_cache_hit_does_not_probe_or_invalidate_library_facts_again(self):
        jobs.work_one(self.db)
        core.q('UPDATE media_probe_jobs SET generation=generation+1,cursor=0,finished=0 WHERE job_id=?',(self.jid,))
        revision=self.db.execute('SELECT revision FROM library_fact_state').fetchone()[0]
        with patch.object(metadata,'inspect_file',side_effect=AssertionError('duplicate probe')):jobs.work_one(self.db)
        self.assertEqual(self.db.execute('SELECT revision FROM library_fact_state').fetchone()[0],revision)

    def test_probe_does_not_hold_writer_transaction_or_shared_database_lock(self):
        started=threading.Event();release=threading.Event();original=metadata.inspect_file
        def blocked(*args,**kwargs):started.set();release.wait(3);return original(*args,**kwargs)
        with patch.object(metadata,'inspect_file',side_effect=blocked),ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(jobs.work_one,self.db)
            try:
                self.assertTrue(started.wait(2));core.q('UPDATE jobs SET progress=42 WHERE id=?',(self.jid,))
            finally:release.set()
            self.assertTrue(future.result())
        self.assertEqual(core.q('SELECT progress FROM jobs WHERE id=?',(self.jid,),one=True)[0],42)

    def test_background_waits_for_existing_process_lease_then_takes_over(self):
        stop=threading.Event();observed=threading.Event()
        def once(*_):observed.set();stop.set();return True
        with open(core.STATE/'media-probe.lock','a') as lease:
            fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch.object(jobs,'backfill',return_value=0),patch.object(jobs,'work_one',side_effect=once),patch('shiguang.resource_budget.defer_nonurgent',return_value=False):
                thread=threading.Thread(target=jobs._run,args=(stop,));thread.start()
                try:
                    self.assertFalse(observed.wait(.05));fcntl.flock(lease,fcntl.LOCK_UN)
                    self.assertTrue(observed.wait(3))
                finally:stop.set();thread.join(5)
                self.assertFalse(thread.is_alive())

    def test_invalid_path_does_not_kill_worker_or_start_probe(self):
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps(['bad\x00.mp4']),self.jid))
        with patch.object(metadata,'inspect_file',side_effect=AssertionError('invalid path probe')):
            self.assertTrue(jobs.work_one(self.db));self.assertEqual(self.state()['attempts'],1)

    def test_detail_reads_pending_then_rich_metadata_without_foreground_probe(self):
        with patch.object(metadata,'inspect_file',side_effect=AssertionError('foreground ffprobe')),patch.object(library,'ffprobe',side_effect=AssertionError('legacy foreground ffprobe')):
            result=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
            self.assertEqual(result.status_code,200,result.json)
            media=result.json['jobs'][0]['media'][0]
            self.assertEqual(media['metadata_state'],'pending');self.assertIsNone(media['duration'])
        jobs.work_one(self.db)
        with patch.object(metadata,'inspect_file',side_effect=AssertionError('foreground ffprobe')),patch.object(library,'ffprobe',side_effect=AssertionError('legacy foreground ffprobe')):
            result=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(result.status_code,200,result.json);media=result.json['jobs'][0]['media'][0]
        self.assertEqual(media['metadata_state'],'ready');self.assertEqual(media['metadata']['audio'][0]['codec'],'aac')
        self.assertNotIn('path',media['metadata']);self.assertTrue(media['metadata']['file_version'])
        self.assertEqual(self.bob.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'],[])

    def test_replacement_during_metadata_miss_cannot_mix_grant_and_file_versions(self):
        with metadata.source_file(self.source) as source:
            original_version=source['version']
        def replace_after_grant(path):
            replacement=self.source.with_suffix('.new')
            replacement.write_bytes(b'replacement')
            replacement.replace(self.source)
            return None
        with patch.object(metadata,'read_cached',side_effect=replace_after_grant):
            response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.status_code,200)
        media=response.json['jobs'][0]['media'][0]
        self.assertEqual(media['file_version'],original_version)
        self.assertIsNone(media['metadata'])
        self.assertIn(self.alice.get(media['original_src']).status_code,(403,404,409,410))
        refreshed=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertNotEqual(refreshed.json['jobs'][0]['media'][0]['file_version'],original_version)

    def test_read_after_external_file_change_requeues_without_reusing_old_metadata(self):
        jobs.work_one(self.db);jobs.work_one(self.db)
        before=metadata.read_cached(self.source)['file_version']
        contents=self.source.read_bytes();self.source.write_bytes(contents)
        self.assertIsNone(metadata.read_cached(self.source))
        response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.json['jobs'][0]['media'][0]['metadata_state'],'pending')
        self.assertEqual(self.state()['cursor'],0);self.assertFalse(self.state()['finished'])
        jobs.work_one(self.db)
        self.assertNotEqual(metadata.read_cached(self.source)['file_version'],before)

    def test_repeated_failed_version_reads_do_not_restart_retries(self):
        with patch.object(metadata,'inspect_file',side_effect=metadata.MediaMetadataError('probe_failed')):
            for _ in range(3):
                jobs.work_one(self.db);core.q('UPDATE media_probe_jobs SET retry_at=0 WHERE job_id=?',(self.jid,))
        jobs.work_one(self.db);generation=self.state()['generation']
        for _ in range(3):
            response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
            self.assertEqual(response.json['jobs'][0]['media'][0]['metadata_state'],'failed')
        self.assertEqual(self.state()['generation'],generation);self.assertTrue(self.state()['finished'])
        self.source.write_bytes(self.source.read_bytes())
        response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.json['jobs'][0]['media'][0]['metadata_state'],'pending')
        self.assertGreater(self.state()['generation'],generation)

    def test_revocation_during_metadata_read_discards_whole_detail_response(self):
        jobs.work_one(self.db);original=metadata.read_cached
        def revoked(*args):
            data=original(*args);core.q("UPDATE devices SET user=NULL WHERE user='alice'");return data
        with patch.object(metadata,'read_cached',side_effect=revoked):response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.status_code,403);self.assertNotIn('audio',response.text)

    def test_cancel_after_cache_write_rolls_back_cache_legacy_and_cursor(self):
        stop=threading.Event();original=metadata.store
        def cancel(*args,**kwargs):
            result=original(*args,**kwargs);stop.set();return result
        with patch.object(metadata,'store',side_effect=cancel):self.assertFalse(jobs.work_one(self.db,stop))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM probes').fetchone()[0],0)
        self.assertEqual(self.state()['cursor'],0)

    def test_file_changed_after_preparation_does_not_publish_legacy_or_cache(self):
        original=metadata.prepare
        def change(*args,**kwargs):
            result=original(*args,**kwargs);self.source.write_bytes(self.source.read_bytes());return result
        with patch.object(metadata,'prepare',side_effect=change):self.assertTrue(jobs.work_one(self.db))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM probes').fetchone()[0],0)
        self.assertEqual((self.state()['cursor'],self.state()['attempts']),(0,1))

    def test_other_file_change_does_not_restart_failed_version_or_grow_old_paths(self):
        good=self.media/'other.mp4';shutil.copy2(self.video,good)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.source),str(good)]),self.jid))
        original=metadata.inspect_file;bad_calls=[]
        def inspect(path,**kwargs):
            if str(path)==str(self.source):bad_calls.append(1);raise metadata.MediaMetadataError('probe_failed')
            return original(path,**kwargs)
        with patch.object(metadata,'inspect_file',side_effect=inspect):
            for _ in range(3):
                jobs.work_one(self.db);core.q('UPDATE media_probe_jobs SET retry_at=0 WHERE job_id=?',(self.jid,))
            jobs.work_one(self.db);jobs.work_one(self.db)
            good.write_bytes(good.read_bytes())
            response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
            self.assertEqual([item['metadata_state'] for item in response.json['jobs'][0]['media']],['failed','pending'])
            jobs.work_one(self.db);jobs.work_one(self.db);jobs.work_one(self.db)
            self.assertEqual(len(bad_calls),3)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_probe_failures').fetchone()[0],1)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(good)]),self.jid));jobs.work_one(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_probe_failures').fetchone()[0],0)

    def test_filesystem_validation_stays_outside_writer_transaction(self):
        original=metadata.source_file;calls=[]
        @contextmanager
        def checked(*args,**kwargs):
            self.assertFalse(self.db.in_transaction);calls.append(1)
            with original(*args,**kwargs) as source:yield source
        with patch.object(metadata,'source_file',side_effect=checked):self.assertTrue(jobs.work_one(self.db))
        self.assertTrue(calls)

    def test_file_changed_after_store_cannot_be_read_as_current_even_with_same_mtime(self):
        original=metadata.store;before=self.source.stat()
        def change(*args,**kwargs):
            result=original(*args,**kwargs);self.source.write_bytes(self.source.read_bytes())
            os.utime(self.source,ns=(before.st_atime_ns,before.st_mtime_ns));return result
        with patch.object(metadata,'store',side_effect=change):jobs.work_one(self.db)
        self.assertIsNone(metadata.read_cached(self.source))
        response=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid})
        self.assertEqual(response.json['jobs'][0]['media'][0]['metadata_state'],'pending')
        self.assertIsNone(response.json['jobs'][0]['media'][0]['metadata'])

    def retry_body(self):
        with metadata.source_file(self.source) as source:return {'n':0,'file_version':source['version']}

    def test_explicit_retry_is_version_bound_and_duplicate_request_does_not_reset_work(self):
        with patch.object(metadata,'inspect_file',side_effect=metadata.MediaMetadataError('probe_failed')):
            for _ in range(3):
                jobs.work_one(self.db);core.q('UPDATE media_probe_jobs SET retry_at=0 WHERE job_id=?',(self.jid,))
        jobs.work_one(self.db)
        url=f'/api/jobs/{self.jid}/media-metadata/retry';body=self.retry_body()
        response=self.alice.post(url,json=body);self.assertEqual(response.status_code,200,response.json);self.assertTrue(response.json['queued'])
        generation=self.state()['generation']
        again=self.alice.post(url,json=body);self.assertEqual(again.status_code,200,again.json);self.assertFalse(again.json['queued'])
        self.assertEqual(self.state()['generation'],generation)
        jobs.work_one(self.db);self.assertIsNotNone(metadata.read_cached(self.source))

    def test_retry_requires_current_owner_and_private_view_not_an_old_signed_url(self):
        body=self.retry_body();url=f'/api/jobs/{self.jid}/media-metadata/retry'
        signed=url+'?t='+library.media_token(self.jid,0)
        self.assertEqual(self.bob.post(signed,json=body).status_code,404)
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([self.jid]),))
        self.assertEqual(self.alice.post(signed,json=body).status_code,404)
        tokens={'view':{'owner':'user:alice','reveal':True,'expires':time.time()+60}}
        with patch.object(web,'privacy_tokens',tokens):
            self.assertEqual(self.alice.post(url,json=body,headers={'X-Privacy-Token':'view'}).status_code,200)
            tokens.clear()
            self.assertEqual(self.alice.post(url,json=body,headers={'X-Privacy-Token':'view'}).status_code,404)

    def test_retry_rejects_stale_file_version_and_invalid_request_without_resetting_generation(self):
        url=f'/api/jobs/{self.jid}/media-metadata/retry';body=self.retry_body();generation=self.state()['generation']
        self.source.write_bytes(self.source.read_bytes())
        self.assertEqual(self.alice.post(url,json=body).status_code,409)
        for bad in [dict(body,n=True),dict(body,n=-1),dict(body,file_version='bad'),dict(body,path='/private/file')]:
            self.assertEqual(self.alice.post(url,json=bad).status_code,400)
        self.assertEqual(self.state()['generation'],generation)

    def test_private_view_revoked_during_retry_validation_cannot_queue_work(self):
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([self.jid]),))
        body=self.retry_body();tokens={'view':{'owner':'user:alice','reveal':True,'expires':time.time()+60}}
        generation=self.state()['generation'];original=metadata.ensure_unchanged
        def revoke(*args,**kwargs):original(*args,**kwargs);tokens.clear()
        with patch.object(web,'privacy_tokens',tokens),patch.object(metadata,'ensure_unchanged',side_effect=revoke):
            response=self.alice.post(f'/api/jobs/{self.jid}/media-metadata/retry',json=body,headers={'X-Privacy-Token':'view'})
        self.assertEqual(response.status_code,404);self.assertEqual(self.state()['generation'],generation)

    def test_new_ingestion_and_requested_metadata_take_priority_over_backfill(self):
        core.q('UPDATE media_probe_jobs SET priority=0 WHERE job_id=?',(self.jid,))
        other=self.job('user:alice','Newer video');new_path=self.media/'new.mp4';shutil.copy2(self.video,new_path)
        core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(new_path)]),other))
        jobs.work_one(self.db)
        self.assertEqual(self.state()['cursor'],0);self.assertIsNotNone(metadata.read_cached(new_path))
        before=self.state()
        with metadata.source_file(self.source) as source:version=source['version']
        self.assertEqual(jobs.request_refresh(self.jid,str(self.source),version),'pending')
        self.assertEqual(self.state()['priority'],100)
        self.assertEqual((self.state()['generation'],self.state()['attempts']),(before['generation'],before['attempts']))

    def test_metadata_only_records_are_not_queued_and_finished_backfill_does_not_take_writer(self):
        empty=self.job('user:alice','No media files')
        self.assertIsNone(self.db.execute('SELECT * FROM media_probe_jobs WHERE job_id=?',(empty,)).fetchone())
        while jobs.backfill(self.db,limit=1):pass
        statements=[];self.db.set_trace_callback(statements.append)
        self.assertEqual(jobs.backfill(self.db),0)
        self.db.set_trace_callback(None)
        self.assertFalse(any('BEGIN' in statement.upper() for statement in statements))


if __name__=='__main__':unittest.main(verbosity=2)

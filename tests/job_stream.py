"""Progress-only deltas, journal gaps, owner changes and privacy resets."""
import importlib.util
from pathlib import Path
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

spec=importlib.util.spec_from_file_location('stream_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import core,job_stream


class JobStreamTests(fixtures.HomeSearchTests):
    def request(self,client=None,cursor='',known=()):
        return (client or self.alice).get('/api/jobs/changes?'+urlencode({'cursor':cursor,'known':','.join(map(str,known))}))

    def test_progress_only_returns_changed_rows_and_no_layout_refresh(self):
        jid=self.job('user:alice','A lesson')
        core.q("UPDATE jobs SET status='downloading' WHERE id=?",(jid,))
        initial=self.request(known=[jid]).json
        self.assertTrue(initial['reset'])
        core.q('UPDATE jobs SET progress=42,speed=?,stage=? WHERE id=?',('1 MB/s','downloading video',jid))
        response=self.request(cursor=initial['cursor'],known=[jid])
        self.assertEqual(response.status_code,200)
        result=response.json
        self.assertFalse(result['reset'])
        self.assertFalse(result['structural'])
        self.assertEqual([row['id'] for row in result['changes']],[jid])
        self.assertEqual(result['changes'][0]['progress'],42)
        self.assertEqual(result['version'],initial['version']+1)
        self.assertEqual(len(result['cursor']),48)
        self.assertNotIn('seq',result)
        self.assertNotIn('url',result['changes'][0])
        self.assertNotIn('error',result['changes'][0])
        unchanged=self.request(cursor=result['cursor'],known=[jid]).json
        self.assertEqual(unchanged['changes'],[])

    def test_other_owners_do_not_leak_and_ownership_revocation_removes_known(self):
        alice=self.job('user:alice','Alice title')
        bob=self.job('user:bob','BOB_PRIVATE_TITLE')
        first=self.request(known=[alice,bob]).json
        self.assertEqual(first['removed'],[bob])
        self.assertNotIn('BOB_PRIVATE_TITLE',json.dumps(first))
        core.q('UPDATE jobs SET progress=20 WHERE id=?',(bob,))
        second=self.request(cursor=first['cursor'],known=[alice]).json
        self.assertEqual(second['changes'],[])
        self.assertFalse(second['structural'])
        core.q('UPDATE jobs SET owner=? WHERE id=?',('user:bob',alice))
        revoked=self.request(cursor=second['cursor'],known=[alice]).json
        self.assertTrue(revoked['reset'])
        self.assertEqual(revoked['removed'],[alice])
        self.assertEqual(revoked['changes'],[])

    def test_hidden_known_ids_removed_and_counts_filtered(self):
        public=self.job('user:alice','Public')
        private=self.job('user:alice','Hidden')
        core.q("UPDATE jobs SET status='downloading'")
        first=self.request(known=[public,private]).json
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([private]),))
        second=self.request(cursor=first['cursor'],known=[public,private]).json
        self.assertTrue(second['reset'])
        self.assertEqual(second['removed'],[private])
        self.assertEqual(second['task_counts']['active'],1)
        self.assertNotIn(private,[row['id'] for row in second['changes']])

    def test_deleted_and_cancelled_records_do_not_reappear(self):
        jid=self.job('user:alice','A lesson')
        first=self.request(known=[jid]).json
        core.q("UPDATE jobs SET status='cancelled',cancel=1 WHERE id=?",(jid,))
        second=self.request(cursor=first['cursor'],known=[jid]).json
        self.assertEqual(second['removed'],[jid])
        self.assertEqual(second['changes'],[])
        core.q('DELETE FROM jobs WHERE id=?',(jid,))
        third=self.request(cursor=second['cursor'],known=[jid]).json
        self.assertEqual(third['removed'],[jid])
        self.assertEqual(third['changes'],[])

    def test_expired_checkpoint_and_pruned_journal_reset_snapshot(self):
        jid=self.job('user:alice','A lesson')
        first=self.request(known=[jid]).json
        with job_stream._checkpoint_lock:
            job_stream._checkpoints.clear()
        second=self.request(cursor=first['cursor'],known=[jid]).json
        self.assertTrue(second['reset'])
        for progress in range(20):
            core.q('UPDATE jobs SET progress=? WHERE id=?',(progress,jid))
        core.q('DELETE FROM job_changes WHERE seq<(SELECT MAX(seq)-1 FROM job_changes)')
        third=self.request(cursor=second['cursor'],known=[jid]).json
        self.assertTrue(third['reset'])
        self.assertEqual(third['changes'][0]['progress'],19)

    def test_bad_and_oversized_known_ids_are_rejected(self):
        for text in ('-1','abc','1,' ,','.join(['1']*1001)):
            self.assertEqual(self.alice.get('/api/jobs/changes?'+urlencode({'known':text})).status_code,400)

    def test_unchanged_updated_timestamp_is_not_an_event(self):
        jid=self.job('user:alice','A lesson')
        before=core.q('SELECT MAX(seq) n FROM job_changes',one=True)['n']
        core.q('UPDATE jobs SET updated=999 WHERE id=?',(jid,))
        self.assertEqual(core.q('SELECT MAX(seq) n FROM job_changes',one=True)['n'],before)

    def test_root_bootstrap_captures_changes_after_initial_snapshot(self):
        jid=self.job('user:alice','A lesson')
        first=self.alice.get('/api/jobs?compact=1&defer_metadata=1&grouped=1').json
        self.assertEqual(first['task_counts']['done'],1)
        core.q('UPDATE jobs SET progress=37 WHERE id=?',(jid,))
        delta=self.request(cursor=first['job_stream']['cursor'],known=[jid]).json
        self.assertFalse(delta['reset'])
        self.assertFalse(delta['structural'])
        self.assertEqual(delta['changes'][0]['progress'],37)

    def test_initial_active_rows_bounded_but_counts_complete(self):
        for index in range(220):
            self.job('user:alice','Item '+str(index))
        core.q("UPDATE jobs SET status='queued'")
        first=self.alice.get('/api/jobs?compact=1&defer_metadata=1&grouped=1').json
        self.assertEqual(first['task_counts']['active'],220)
        self.assertLessEqual(len(first['jobs']),200)

    def test_final_scope_guard_rejects_revoked_snapshot(self):
        jid=self.job('user:alice','A lesson')
        original=job_stream.read_changes
        def revoked(*args):
            result=original(*args)
            from shiguang import read_connection
            with read_connection.live():
                core.q('UPDATE jobs SET owner=? WHERE id=?',('user:bob',jid))
            return result
        with patch.object(job_stream,'read_changes',side_effect=revoked):
            response=self.request(known=[jid])
        self.assertEqual(response.status_code,409)
        self.assertNotIn('changes',response.json)


if __name__=='__main__':
    unittest.main()

"""Transfer pages, visibility, stale versions and durable per-item batch receipts."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('transfer_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,pipeline,transfers,read_connection
__import__('shiguang.web')

class TransferTests(fixtures.HomeSearchTests):
    def batch(self,ids,action='retry',request_id='request-identifier-12345',client=None):
        items=[{'id':jid,'version':core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated']} for jid in ids]
        return (client or self.alice).post('/api/transfers/action',json={'action':action,'items':items,'request_id':request_id})

    def test_pages_do_not_overlap_and_counts_respect_scope(self):
        ids=[self.job('user:alice','Transfer '+str(i)) for i in range(7)]
        self.job('user:bob','PRIVATE_OTHER_TITLE')
        first=self.alice.get('/api/transfers?state=done&limit=3').json
        self.assertEqual(first['counts']['all'],7)
        second=self.alice.get('/api/transfers',query_string={'state':'done','limit':3,'cursor':first['next_cursor']}).json
        self.assertEqual([row['id'] for row in first['items']],list(reversed(ids))[:3])
        self.assertFalse({r['id'] for r in first['items']} & {r['id'] for r in second['items']})
        self.assertNotIn('PRIVATE_OTHER_TITLE',json.dumps(first))

    def test_hidden_content_and_expired_unlock_not_exposed(self):
        public=self.job('user:alice','Public')
        private=self.job('user:alice','SECRET_PRIVATE_TITLE')
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([private]),))
        data=self.alice.get('/api/transfers').json
        self.assertEqual([r['id'] for r in data['items']],[public])
        self.assertEqual(data['counts']['all'],1)
        response=self.alice.get('/api/transfers',headers={'X-Privacy-Token':'expired'})
        self.assertEqual(response.status_code,403)
        self.assertNotIn('SECRET_PRIVATE_TITLE',response.text)
        response=self.batch([private])
        self.assertFalse(response.json['results'][0]['ok'])

    def test_errors_and_titles_never_return_signed_links(self):
        jid=self.job('user:alice','https://media.test/a?token=SECRET_1')
        core.q("UPDATE jobs SET status='failed',error=? WHERE id=?",('HTTP 503 /a.m3u8?auth_key=SECRET_2',jid))
        data=self.alice.get('/api/transfers?state=failed').json
        self.assertNotIn('SECRET_',json.dumps(data))
        self.assertIn('503',data['items'][0]['error'])
        self.assertTrue(data['items'][0]['can_retry'])

    def test_batch_ten_items_two_failures_and_successes_are_not_reexecuted(self):
        ids=[self.job('user:alice','Transfer '+str(i)) for i in range(10)]
        for jid in ids[:8]:core.q("UPDATE jobs SET status='failed' WHERE id=?",(jid,))
        items=[{'id':jid,'version':core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated']} for jid in ids]
        body={'action':'retry','items':items,'request_id':'batch-ten-items-123456'}
        first=self.alice.post('/api/transfers/action',json=body).json
        self.assertEqual(sum(row['ok'] for row in first['results']),8)
        # Simulate the first retried task failing later: replay must not queue it again.
        core.q("UPDATE jobs SET status='failed',updated=updated+100 WHERE id=?",(ids[0],))
        replay=self.alice.post('/api/transfers/action',json=body).json
        self.assertTrue(replay['replayed']);self.assertEqual(replay['results'],first['results'])
        self.assertEqual(core.q('SELECT status FROM jobs WHERE id=?',(ids[0],),one=True)['status'],'failed')
        retry_failed=self.batch(ids[-2:],request_id='retry-failures-only-1234').json
        self.assertEqual([row['id'] for row in retry_failed['results']],ids[-2:])

    def test_stale_retry_version_and_changed_receipt_payload_rejected(self):
        jid=self.job('user:alice','Transfer')
        core.q("UPDATE jobs SET status='failed' WHERE id=?",(jid,))
        version=core.q('SELECT updated FROM jobs WHERE id=?',(jid,),one=True)['updated']
        core.q('UPDATE jobs SET updated=updated+1 WHERE id=?',(jid,))
        response=self.alice.post('/api/transfers/action',json={'action':'retry','items':[{'id':jid,'version':version}],'request_id':'stale-test-identifier'})
        self.assertEqual(response.json['results'][0]['code'],'version_changed')
        self.assertEqual(self.batch([jid],request_id='stale-test-identifier').status_code,400)

    def test_cancel_waiting_retry_cannot_be_automatically_requeued(self):
        jid=self.job('user:alice','Transfer')
        core.q("UPDATE jobs SET status='failed',retry_at=1 WHERE id=?",(jid,))
        result=self.batch([jid],action='cancel').json
        self.assertTrue(result['results'][0]['ok'])
        core.q("UPDATE jobs SET status='queued' WHERE status='failed' AND retry_at IS NOT NULL AND retry_at<=99999999")
        row=core.q('SELECT status,cancel,retry_at FROM jobs WHERE id=?',(jid,),one=True)
        self.assertEqual(tuple(row),('cancelled',1,None))

    def test_revoked_owner_cannot_read_or_control_via_old_cursor(self):
        ids=[self.job('user:alice','Transfer '+str(i)) for i in range(3)]
        first=self.alice.get('/api/transfers?limit=1').json
        core.q("UPDATE jobs SET owner='user:bob' WHERE id=?",(ids[0],))
        self.assertEqual(self.alice.get('/api/transfers',query_string={'limit':1,'cursor':first['next_cursor']}).status_code,409)
        self.assertFalse(self.batch([ids[0]],action='cancel').json['results'][0]['ok'])

    def test_changed_privacy_after_snapshot_rejects_old_titles_and_counts(self):
        jid=self.job('user:alice','REVOKED_TITLE')
        original=transfers.scope
        def changed(db):
            result=original(db)
            if db is not core.DB:
                with read_connection.live():core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([jid]),))
            return result
        with patch.object(transfers,'scope',side_effect=changed):response=self.alice.get('/api/transfers')
        self.assertEqual(response.status_code,403)
        self.assertNotIn('REVOKED_TITLE',response.text)
        self.assertNotIn('counts',response.json)

    def test_scope_helpers_keep_batch_transaction_open_and_expiry_rolls_back(self):
        jid=self.job('user:alice','Transfer')
        core.q("UPDATE jobs SET status='failed' WHERE id=?",(jid,))
        original_scope=transfers.scope
        def checked_scope(db):
            self.assertTrue(db.in_transaction)
            result=original_scope(db)
            self.assertTrue(db.in_transaction)
            return result
        original_context=transfers.context
        calls=[]
        def expired_context():
            calls.append(1)
            if len(calls)>1:raise PermissionError('expired during mutation')
            return original_context()
        with patch.object(transfers,'scope',side_effect=checked_scope),patch.object(transfers,'context',side_effect=expired_context):
            response=self.batch([jid])
        self.assertEqual(response.status_code,403)
        self.assertEqual(core.q('SELECT status FROM jobs WHERE id=?',(jid,),one=True)['status'],'failed')
        self.assertEqual(core.q('SELECT COUNT(*) n FROM transfer_requests',one=True)['n'],0)

    def test_legacy_retry_does_not_requeue_an_already_claimed_task(self):
        jid=self.job('user:alice','Transfer')
        core.q("UPDATE jobs SET status='failed' WHERE id=?",(jid,))
        self.assertIn('Retrying',pipeline.retry_job(jid))
        self.assertTrue(pipeline._claim_job(jid))
        self.assertIn("can't be retried",pipeline.retry_job(jid))
        self.assertEqual(core.q('SELECT status FROM jobs WHERE id=?',(jid,),one=True)['status'],'downloading')

    def test_exact_ids_are_scoped_and_malformed_payloads_are_rejected(self):
        public=self.job('user:alice','Transfer');foreign=self.job('user:bob','FOREIGN_MARKER')
        data=self.alice.get('/api/transfers',query_string={'ids':f'{public},{foreign}'}).json
        self.assertEqual([row['id'] for row in data['items']],[public])
        for value in ('x','-1','0',str(2**63),','.join(['1']*101)):
            self.assertEqual(self.alice.get('/api/transfers',query_string={'ids':value}).status_code,400)
        self.assertEqual(self.alice.post('/api/transfers/action',json=[1,2]).status_code,400)

    def test_batch_cancel_preserves_other_owner_waiting_reference(self):
        jid=self.job('user:alice','Transfer');linked=self.job('user:bob','Transfer ref')
        core.q("UPDATE jobs SET status='queued' WHERE id=?",(jid,))
        core.q("UPDATE jobs SET status='linked',ref=? WHERE id=?",(jid,linked))
        self.assertTrue(self.batch([jid],action='cancel').json['results'][0]['ok'])
        self.assertEqual(tuple(core.q('SELECT status,ref,owner FROM jobs WHERE id=?',(linked,),one=True)),('queued',None,'user:bob'))

if __name__=='__main__':unittest.main()

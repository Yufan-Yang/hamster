"""Exercise the two task board views against an isolated database."""
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import backend_reliability as backend
from shiguang import board, core, usage, web


class BoardPrivacy(unittest.TestCase):
    def setUp(self):
        backend.BackendReliability.setUp(self)
        for obj, key, value in (
            (usage, 'MEDIA', Path(self.temp.name)), (usage, 'health_summary', lambda: {}),
            (board, 'box_busy', lambda: False), (board, 'COMPUTE_TOKEN', 'isolated-worker'),
            (web, 'privacy_tokens', {}),
        ):
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.mine = backend.BackendReliability.job(self)
        self.other = backend.BackendReliability.job(self, 'user:other')
        self.secret = backend.BackendReliability.job(self)
        web.privacy_set(self.owner, [], [self.secret])

    def insert(self, name, state='failed', kind='transcribe', **refs):
        core.q('INSERT INTO tasks(kind,target,state,payload,error,updated) VALUES (?,?,?,?,?,?)',
               (kind, name, state, json.dumps(dict(refs, title=name)), name + '-error', time.time()))
        return core.q('SELECT last_insert_rowid()', one=True)[0]

    def view(self, path='/api/tasks', **headers):
        response = self.client.get(path, headers=headers)
        self.assertEqual(response.status_code, 200)
        if path == '/api/usage':
            self.assertTrue(response.cache_control.no_store)
        data = response.get_json()
        return data['board'] if path == '/api/usage' else data

    def test_both_views_filter_before_limit_and_do_not_leak_worker_links(self):
        mine = self.insert('allowed', job=self.mine)
        self.insert('own', 'running', job=self.mine)
        self.insert('private-one', 'running', owner=self.owner, job=self.secret)
        foreign = self.insert('foreign', 'running', job=self.other)
        core.q('INSERT INTO workers(name,seen,caps,task) VALUES (?,?,?,?)', ('unit', time.time(), '[]', foreign))
        for i in range(70):
            self.insert('foreign-' + str(i), job=self.other)
        self.insert('orphan', job=99999, owner=self.owner)
        self.insert('unowned')
        self.insert('conflicting', owner=self.owner, job=self.other)
        self.insert('mixed', kind='learning_map', owner=self.owner, sources=[[self.mine, 0], [self.secret, 0]])
        for path in ('/api/tasks', '/api/usage'):
            with self.subTest(path=path):
                data = self.view(path)
                self.assertEqual([row['id'] for row in data['failed']], [mine])
                self.assertTrue(data['failed'][0]['retryable'])
                self.assertEqual([row['title'] for row in data['running']], ['own'])
                self.assertIsNone(data['workers'][0]['task'])
                self.assertEqual(data['kinds']['transcribe']['running'], 3)
                self.assertNotIn('foreign', json.dumps(data))

    def test_source_and_tag_changes_hide_jobs_without_rewriting_payloads(self):
        first = self.insert('source', job=self.mine)
        tagged = backend.BackendReliability.job(self, analysis=json.dumps({'tags': ['fixture']}))
        second = self.insert('tagged', job=tagged)
        self.assertEqual({r['id'] for r in self.view()['failed']}, {first, second})
        core.q("INSERT INTO crawl_sources(owner,url_key,classification) VALUES(?,'fixture','adult')", (self.owner,))
        core.q("INSERT INTO crawl_source_jobs(owner,job_id,url_key) VALUES(?,?,'fixture')", (self.owner, self.mine))
        web.privacy_set(self.owner, ['fixture'], [self.secret])
        self.assertEqual(self.view('/api/usage')['failed'], [])
        for tid in (first, second):
            self.assertEqual(self.client.post(f'/api/tasks/{tid}/retry').status_code, 404)

    def test_retry_and_followup_recheck_current_visibility(self):
        public = self.insert('public', job=self.mine)
        private = self.insert('private', owner=self.owner, job=self.secret)
        child = self.insert('private-child', kind='task_followup', _completed_task=private)
        self.assertEqual([r['id'] for r in self.view()['failed']], [public])
        for tid in (private, child):
            self.assertEqual(self.client.post(f'/api/tasks/{tid}/retry').status_code, 404)
        web.privacy_tokens['ok'] = dict(owner=self.owner, expires=time.time() + 60, reveal=True)
        headers = {'X-Privacy-Token': 'ok'}
        self.assertEqual({r['id'] for r in self.view(**headers)['failed']}, {private, child})
        self.assertEqual(self.client.post(f'/api/tasks/{public}/retry', headers=headers).status_code, 404)
        self.assertEqual(self.client.post(f'/api/tasks/{private}/retry', headers=headers).status_code, 200)
        web.privacy_tokens['ok']['expires'] = 0
        self.assertEqual(self.client.post(f'/api/tasks/{child}/retry', headers=headers).status_code, 404)
        core.q('UPDATE jobs SET owner=? WHERE id=?', ('user:other', self.mine))
        self.assertEqual(self.view()['failed'], [])
        self.assertEqual(self.client.post(f'/api/tasks/{public}/retry').status_code, 404)

    def test_book_note_and_unattributed_incidents(self):
        core.q('INSERT INTO notes(id,owner) VALUES(1,?)', ('user:other',))
        core.q('INSERT INTO books(id,owner) VALUES(1,?)', (self.owner,))
        self.insert('personal', kind='book_import', book=1)
        self.insert('foreign-note', kind='note_ai', note=1)
        for name, payload in (('foreign-note', {'note': 1}), ('unowned', {}), ('private', {'job': self.secret})):
            context = {'task': {'payload': json.dumps(payload)}}
            core.q('INSERT INTO incidents(kind,label,title,error,context,state,last) VALUES(?,?,?,?,?,?,?)',
                   ('note_ai', 'test', name, name, json.dumps(context), 'new', time.time()))
        data = self.view()
        self.assertEqual([row['title'] for row in data['failed']], ['personal'])
        for marker in ('foreign-note', 'unowned', 'private'):
            self.assertNotIn(marker, json.dumps(data))

    def test_only_explicit_admin_and_compute_access_keep_global_details(self):
        tid = self.insert('foreign', job=self.other)
        self.assertFalse(self.view(**{'X-Compute-Token': 'invalid'})['failed'])
        worker = {'X-Compute-Token': 'isolated-worker'}
        self.assertFalse(self.view('/api/usage', **worker)['failed'])
        self.assertEqual(self.view(**worker)['failed'][0]['id'], tid)
        core.q("INSERT INTO users(name,admin) VALUES ('admin',1)")
        core.q("UPDATE devices SET user='admin' WHERE id=?", (self.owner,))
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        self.assertTrue(self.view('/api/usage')['failed'][0]['retryable'])
        self.assertEqual(self.client.post(f'/api/tasks/{tid}/retry').status_code, 200)


if __name__ == '__main__':
    unittest.main()

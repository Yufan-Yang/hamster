"""Read snapshots, writer isolation, live authorization and bounded execution."""
import importlib.util
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('reader_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import core, read_connection, web


class ReaderTests(fixtures.HomeSearchTests):
    def test_media_batch_reuses_handles_not_permission_snapshots(self):
        jid = self.job('user:alice', 'initial')
        opened = []
        @read_connection.media_batch
        def exercise():
            with read_connection.media_handle() as first:
                opened.append(first)
                self.assertIs(read_connection.connection(), first)
                self.assertEqual(core.q('SELECT title FROM jobs WHERE id=?', (jid,), one=True)['title'], 'initial')
                with self.assertRaises(sqlite3.OperationalError):
                    first.execute('DELETE FROM jobs')
            core.q('UPDATE jobs SET title=? WHERE id=?', ('edited', jid))
            with read_connection.media_handle() as second:
                self.assertIs(first, second)
                self.assertEqual(core.q('SELECT title FROM jobs WHERE id=?', (jid,), one=True)['title'], 'edited')
            with read_connection.media_handle(writer=True) as writer:
                opened.append(writer)
                writer.execute('BEGIN IMMEDIATE')
                writer.execute('DELETE FROM jobs')
                raise RuntimeError('interrupt batch')
        with core.app.test_request_context('/api/jobs'):
            with self.assertRaisesRegex(RuntimeError, 'interrupt batch'):
                exercise()
        self.assertIsNone(read_connection.connection())
        self.assertEqual(core.q('SELECT title FROM jobs WHERE id=?', (jid,), one=True)['title'], 'edited')
        for db in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')

    def test_authorization_reader_is_live_read_only_and_restores_outer_snapshot(self):
        jid = self.job('user:alice', 'original')
        def title():
            return core.q('SELECT title FROM jobs WHERE id=?', (jid,), one=True)['title']
        with read_connection.snapshot() as outer:
            self.assertEqual(title(), 'original')
            with read_connection.authorization_reader() as reader:
                self.assertIsNot(reader, outer)
                self.assertFalse(reader.in_transaction)
                self.assertEqual(title(), 'original')
                with read_connection.live():
                    core.q('UPDATE jobs SET title=? WHERE id=?', ('changed', jid))
                self.assertEqual(title(), 'changed')
                with self.assertRaises(sqlite3.OperationalError):
                    core.q('DELETE FROM jobs WHERE id=?', (jid,))
            self.assertIs(read_connection.connection(), outer)
            self.assertEqual(title(), 'original')
        with self.assertRaises(sqlite3.ProgrammingError):
            reader.execute('SELECT 1')
        with read_connection.authorization_reader():
            self.assertIsNone(read_connection.connection())

    def test_authenticated_reads_during_writer_contention(self):
        for path in ('/', '/api/jobs?compact=1&defer_metadata=1', '/api/jobs/changes'):
            with self.subTest(path=path),patch.dict(web._seen_cache,clear=True):
                acquired=threading.Event()
                release=threading.Event()
                def hold():
                    with core.db_lock:
                        acquired.set()
                        release.wait(.8)
                thread=threading.Thread(target=hold)
                thread.start()
                try:
                    self.assertTrue(acquired.wait(2))
                    started=time.monotonic()
                    response=self.alice.get(path)
                    elapsed=time.monotonic()-started
                    print(path,round(elapsed*1000,1),'ms')
                    self.assertEqual(response.status_code,200)
                    self.assertLess(elapsed,.3)
                    self.assertFalse(web._seen_cache)
                finally:
                    release.set()
                    thread.join()
                self.assertEqual(self.alice.get(path).status_code,200)
                self.assertTrue(web._seen_cache)

    def test_device_update_defers_when_another_connection_holds_write_lease(self):
        with patch.dict(web._seen_cache,clear=True):
            db=sqlite3.connect(core.DB_PATH,check_same_thread=False)
            self.addCleanup(db.close)
            db.execute('BEGIN IMMEDIATE')
            timer=threading.Timer(.8,db.rollback)
            timer.start()
            try:
                start=time.monotonic()
                response=self.alice.get('/')
                elapsed=time.monotonic()-start
                print('external writer',round(elapsed*1000,1),'ms')
                self.assertEqual(response.status_code,200)
                self.assertLess(elapsed,.3)
                self.assertFalse(web._seen_cache)
            finally:
                timer.cancel()
                timer.join()
                db.rollback()
            self.assertEqual(self.alice.get('/').status_code,200)
            self.assertTrue(web._seen_cache)

    def test_identity_busy_fails_closed_without_logging_out(self):
        with patch.object(read_connection,'snapshot',side_effect=sqlite3.OperationalError('database is locked')):
            response=self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code,503)
        self.assertNotIn('jobs',response.json)
        self.assertEqual(self.alice.get('/api/jobs').json['user'],'alice')

    def test_unbound_device_loses_identity_with_and_without_reader(self):
        for enabled in (True,False):
            with self.subTest(enabled=enabled),patch.dict(core.app.config,LIBRARY_DEFERRED_READS=enabled):
                with self.alice.session_transaction() as session:
                    session['user']='alice'
                core.q("UPDATE devices SET user='bob' WHERE id=?",('a'*32,))
                response=self.alice.get('/api/jobs?compact=1&defer_metadata=1')
                self.assertEqual(response.status_code,200)
                self.assertIsNone(response.json['user'])
                with self.alice.session_transaction() as session:
                    self.assertNotIn('user',session)

    def test_snapshot_avoids_writer_lock_and_rejects_writes(self):
        acquired = threading.Event()
        release = threading.Event()
        def hold():
            with core.db_lock:
                acquired.set()
                release.wait(2)
        thread = threading.Thread(target=hold)
        thread.start()
        acquired.wait(1)
        try:
            with read_connection.snapshot():
                started = time.monotonic()
                self.assertEqual(core.q('SELECT 1 n', one=True)['n'], 1)
                self.assertLess(time.monotonic()-started, .3)
                with self.assertRaises(sqlite3.OperationalError):
                    core.q("UPDATE users SET admin=1")
        finally:
            release.set()
            thread.join()
        self.assertIsNone(read_connection.connection())

    def test_snapshot_stable_live_guard_observes_new_write(self):
        with read_connection.snapshot():
            self.assertEqual(core.q("SELECT admin FROM users WHERE name='alice'", one=True)['admin'], 0)
            with read_connection.live():
                core.q("UPDATE users SET admin=1 WHERE name='alice'")
            self.assertEqual(core.q("SELECT admin FROM users WHERE name='alice'", one=True)['admin'], 0)
            with read_connection.live():
                self.assertEqual(core.q("SELECT admin FROM users WHERE name='alice'", one=True)['admin'], 1)

    def test_revocation_during_query_never_returns_cards(self):
        self.job('user:alice', 'Private account content')
        original = web.library.card_media
        def revoke(jobs):
            with read_connection.live():
                core.q("UPDATE devices SET user=NULL WHERE user='alice'")
            return original(jobs)
        with patch.object(web.library, 'card_media', side_effect=revoke):
            response = self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Private account content', response.get_data(as_text=True))

    def test_privacy_change_during_snapshot_discards_response(self):
        jid = self.job('user:alice', 'Sensitive race')
        original = web.library.card_media
        def hide(jobs):
            with read_connection.live():
                core.q("INSERT OR REPLACE INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)", ('['+str(jid)+']',))
            return original(jobs)
        with patch.object(web.library, 'card_media', side_effect=hide):
            response = self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Sensitive race', response.get_data(as_text=True))

    def test_budget_error_returns_retryable_status_and_closes(self):
        self.job('user:alice', 'Lesson')
        with patch.object(web.library, 'card_media', side_effect=sqlite3.OperationalError('interrupted')):
            response = self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(read_connection.connection())
        self.assertEqual(self.alice.get('/api/jobs?compact=1&defer_metadata=1').status_code, 200)

    def test_query_budget_interrupts_and_closes_reader(self):
        with self.assertRaises(sqlite3.OperationalError):
            with read_connection.snapshot(seconds=.001):
                core.q('WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<10000000) SELECT sum(x) FROM n')
        self.assertIsNone(read_connection.connection())
        self.assertEqual(core.q('SELECT 1 n', one=True)['n'], 1)


if __name__ == '__main__':
    unittest.main()

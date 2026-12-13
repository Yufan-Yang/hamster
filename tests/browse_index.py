"""Durable grouping projection and concurrent update/restart correctness."""
import importlib.util
from pathlib import Path
import json
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('browse_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import browse_index, core, native_series


class BrowseIndexTests(fixtures.HomeSearchTests):
    def build(self):
        for _ in range(100):
            browse_index.build_batch(limit=2)
            if browse_index.state()['ready']:
                return
        self.fail('index did not become ready')

    def test_grouping_is_owner_scoped_and_rebuildable(self):
        ids = [self.job(owner, title) for owner, title in [('user:alice','Course EP1'), ('user:alice','Course EP2'), ('user:bob','Course EP1')]]
        self.build()
        rows = core.q('SELECT * FROM browse_items ORDER BY job_id')
        self.assertEqual(rows[0]['unit_key'], rows[1]['unit_key'])
        self.assertNotEqual(rows[0]['unit_key'], rows[2]['unit_key'])
        self.assertEqual([r['job_id'] for r in rows], ids)
        core.q('DELETE FROM browse_items')
        core.q('UPDATE browse_state SET ready=0,cursor=0')
        self.build()
        self.assertEqual(core.q('SELECT count(*) n FROM browse_items', one=True)['n'], 3)

    def test_progress_does_not_invalidate_but_metadata_and_deletion_do(self):
        jid = self.job('user:alice','Course EP1')
        self.build()
        before = browse_index.state()['revision']
        core.q('UPDATE jobs SET progress=42,stage=? WHERE id=?', ('downloading',jid))
        self.assertEqual(browse_index.state()['revision'], before)
        self.assertTrue(browse_index.state()['ready'])
        core.q('UPDATE jobs SET title=?,analysis=? WHERE id=?', ('Changed','{}',jid))
        self.assertFalse(browse_index.state()['ready'])
        self.build()
        self.assertEqual(core.q('SELECT title FROM browse_items WHERE job_id=?',(jid,),one=True)['title'],'Changed')
        core.q('DELETE FROM jobs WHERE id=?',(jid,))
        self.assertFalse(core.q('SELECT * FROM browse_items WHERE job_id=?',(jid,)))
        self.build()

    def test_change_during_compilation_remains_pending(self):
        jid = self.job('user:alice','Before EP1')
        original = native_series.attach
        def change(jobs):
            from shiguang import read_connection
            with read_connection.live():
                core.q('UPDATE jobs SET title=?,analysis=? WHERE id=?',('After','{}',jid))
            return original(jobs)
        with patch.object(native_series,'attach',side_effect=change):
            browse_index.build_batch()
        self.assertFalse(browse_index.state()['ready'])
        self.assertTrue(core.q('SELECT * FROM browse_pending WHERE job_id=?',(jid,)))
        self.build()
        self.assertEqual(core.q('SELECT title FROM browse_items WHERE job_id=?',(jid,),one=True)['title'],'After')

    def test_source_generation_change_during_compile_is_not_published(self):
        self.job('user:alice','Before EP1')
        original = native_series.attach
        def change(jobs):
            from shiguang import read_connection
            with read_connection.live():
                core.kv_set('native-series:v1:fixture', {'groups': {'changed': {}}})
            return original(jobs)
        with patch.object(native_series,'attach',side_effect=change):
            self.assertEqual(browse_index.build_batch(),0)
        self.assertFalse(browse_index.state()['ready'])
        self.assertFalse(core.q('SELECT * FROM browse_items'))
        self.build()
        self.assertTrue(browse_index.state()['ready'])

    def test_cursor_pages_have_no_overlap_in_four_orders(self):
        for i in range(36):
            letters = chr(65+i//26)+chr(65+i%26)
            jid = self.job('user:alice','Standalone '+letters)
            analysis = {'library':'Videos','title':'Standalone '+letters,'creator': None if i%6==0 else '' if i%7==0 else 'Author '+str(i%4)}
            if i%5:
                analysis['published'] = '2026-01-'+str(i%28+1).zfill(2)
            core.q('UPDATE jobs SET analysis=? WHERE id=?',(json.dumps(analysis),jid))
        self.build()
        for order in ('added','title','author','published'):
            cursor, found = '', []
            while True:
                result = browse_index.page(owner='user:alice',admin=False,hidden=set(),reveal=False,access=None,
                                           sort=order,cursor=cursor,limit=7)
                found.extend(item['job_id'] for item in result['items'])
                if not result['more']:
                    break
                cursor = result['cursor']
            self.assertEqual(len(found),36,order)
            self.assertEqual(len(set(found)),36,order)
            sql_order = {'added':'created DESC,id DESC','title':"json_extract(analysis,'$.title') COLLATE NOCASE,id DESC",
                         'author':"(COALESCE(json_extract(analysis,'$.creator'),'')=''),COALESCE(json_extract(analysis,'$.creator'),'') COLLATE NOCASE,json_extract(analysis,'$.title') COLLATE NOCASE,id DESC",
                         'published':"json_extract(analysis,'$.published') DESC,id DESC"}[order]
            expected = [r['id'] for r in core.q("SELECT id FROM jobs WHERE owner='user:alice' ORDER BY "+sql_order)]
            self.assertEqual(found,expected,order)

    def test_visibility_before_group_counts_and_cursor_binding(self):
        ids = [self.job('user:alice', 'Course EP'+str(i)) for i in range(1,4)]
        self.job('user:bob','Other')
        self.job('user:alice','Zebra')
        self.build()
        options = dict(owner='user:alice',admin=False,hidden={ids[0]},reveal=False,access=None,limit=1)
        result = browse_index.page(**options)
        self.assertTrue(result['more'])
        cursor = result['cursor']
        with self.assertRaises(browse_index.CursorError) as error:
            browse_index.page(**{**options,'owner':'user:bob'},cursor=cursor)
        self.assertEqual(error.exception.status,403)
        with self.assertRaises(browse_index.CursorError):
            browse_index.page(**{**options,'hidden':set()},cursor=cursor)
        other = browse_index.page(**options,cursor=cursor)
        course = next(item for item in result['items']+other['items'] if item['series'])
        self.assertEqual(course['unit_count'],2)
        self.job('user:alice','New')
        with self.assertRaises(browse_index.CursorError):
            browse_index.page(**options,cursor=cursor)

    def test_owner_revocation_changes_scope_even_after_rebuild(self):
        ids = [self.job('user:alice','Clip '+letter) for letter in ('A','B','C')]
        self.build()
        options = dict(owner='user:alice',admin=False,hidden=set(),reveal=False,access=None,limit=1)
        before = browse_index.page(**options)
        core.q('UPDATE jobs SET owner=? WHERE id=?',('user:bob',ids[0]))
        self.build()
        after = browse_index.page(**options)
        self.assertNotEqual(before['scope'],after['scope'])
        with self.assertRaises(browse_index.CursorError) as error:
            browse_index.page(**options,cursor=before['cursor'])
        self.assertEqual(error.exception.status,403)

    def test_native_snapshot_change_invalidates_generation(self):
        self.job('user:alice','Lesson')
        self.build()
        before = browse_index.state()['generation']
        core.kv_set('native-series:v1:fixture', {'groups': {}})
        self.assertGreater(browse_index.state()['generation'],before)
        self.assertFalse(browse_index.state()['ready'])
        self.build()


if __name__ == '__main__':
    unittest.main()

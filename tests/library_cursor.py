"""Real endpoints return bounded summaries and next pages with current permissions."""
import importlib.util
from pathlib import Path
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

spec = importlib.util.spec_from_file_location('cursor_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import browse_index, core, web, read_connection


class CursorAPITests(fixtures.HomeSearchTests):
    def build(self):
        for _ in range(100):
            browse_index.build_batch()
            if browse_index.state()['ready']:
                return
        self.fail('index did not finish')

    def listing(self, **options):
        return self.alice.get('/api/jobs?'+urlencode({'compact':1,'defer_metadata':1,'browse':1,'grouped':1,'limit':7,**options}))

    def test_large_series_is_one_bounded_summary_and_paged_children(self):
        ids = [self.job('user:alice','Course EP'+str(i)) for i in range(1,301)]
        self.build()
        response = self.listing()
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['pagination_mode'],'cursor')
        self.assertEqual(len(response.json['jobs']),1)
        representative = response.json['jobs'][0]
        self.assertEqual(representative['series_summary']['count'],300)
        self.assertLess(len(response.data),100*1024)
        cursor, seen = '', []
        while True:
            page = self.alice.get(f"/api/library/series/{representative['id']}?"+urlencode({'limit':30,'cursor':cursor})).json
            self.assertEqual(page['total'],300)
            self.assertLessEqual(len(page['items']),30)
            seen.extend(item['id'] for item in page['items'])
            if not page['more']:
                break
            cursor = page['next_cursor']
        self.assertEqual(seen,list(reversed(ids)))

    def test_next_page_contains_new_units_only_and_scope_changes_reject_cursor(self):
        ids = [self.job('user:alice','Clip '+chr(65+i)) for i in range(20)]
        self.build()
        first = self.listing().json
        second = self.listing(cursor=first['next_cursor']).json
        self.assertEqual(len(first['jobs']),7)
        self.assertEqual(len(second['jobs']),7)
        self.assertFalse({r['id'] for r in first['jobs']} & {r['id'] for r in second['jobs']})
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([ids[0]]),))
        response = self.listing(cursor=first['next_cursor'])
        self.assertEqual(response.status_code,403)
        self.assertNotIn('jobs',response.json)

    def test_child_visibility_and_live_revision_guard(self):
        visible = self.job('user:alice','Course EP1')
        private = self.job('user:alice','Course EP2')
        self.job('user:bob','Course EP3')
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES('user:alice','[]',?)",(json.dumps([private]),))
        self.build()
        response = self.alice.get(f'/api/library/series/{visible}')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['total'],1)
        self.assertEqual([r['id'] for r in response.json['items']],[visible])
        self.assertEqual(self.bob.get(f'/api/library/series/{visible}').status_code,404)
        self.assertEqual(self.alice.get(f'/api/library/series/{private}').status_code,404)

    def test_first_snapshot_survives_new_admission_but_cannot_append(self):
        ids=[self.job('user:alice','Clip '+chr(65+i)) for i in range(12)]
        self.build();original=web.library.card_media
        def admit(jobs):
            with read_connection.live():core.q("UPDATE jobs SET status='downloading' WHERE id=?",(ids[-1],))
            return original(jobs)
        with patch.object(web.library,'card_media',side_effect=admit):response=self.listing()
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.json['library_updated'])
        self.assertIsNone(response.json['next_cursor']);self.assertFalse(response.json['more'])
        self.assertLessEqual(len(response.json['jobs']),7)
        # Existing cursor pages must still reject a changed snapshot.
        self.build();first=self.listing().json
        def another(jobs):
            with read_connection.live():core.q("UPDATE jobs SET title='Changed semantic title' WHERE id=?",(ids[0],))
            return original(jobs)
        with patch.object(web.library,'card_media',side_effect=another):response=self.listing(cursor=first['next_cursor'])
        self.assertEqual(response.status_code,409)
        self.assertNotIn('jobs',response.json)

    def test_admin_snapshot_still_discards_deleted_foreign_content(self):
        jid=self.job('user:bob','REVOKED_FOREIGN_TITLE');self.build();original=web.library.card_media
        def revoke(jobs):
            with read_connection.live():core.q('DELETE FROM jobs WHERE id=?',(jid,))
            return original(jobs)
        with patch.object(web.library,'card_media',side_effect=revoke):
            response=self.admin.get('/api/jobs?compact=1&defer_metadata=1&browse=1&grouped=1')
        self.assertEqual(response.status_code,403);self.assertNotIn('REVOKED_FOREIGN_TITLE',response.text)

    def test_server_preserves_requested_title_order(self):
        for title in ('Zulu','Bravo','Alpha'):
            self.job('user:alice',title)
        self.build()
        response = self.listing(sort='title')
        self.assertEqual([item['title'] for item in response.json['jobs']],['Alpha','Bravo','Zulu'])
        self.assertTrue(all(item['page_item'] for item in response.json['jobs']))

    def test_category_page_respects_requested_limit(self):
        for i in range(20):
            self.job('user:alice','Clip '+chr(65+i))
        self.build()
        response = self.listing(cat='Talks')
        self.assertEqual(response.status_code,200)
        self.assertEqual(len(response.json['jobs']),7)


if __name__ == '__main__':
    unittest.main()

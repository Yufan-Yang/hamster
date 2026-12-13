"""Deferred metadata keeps first cards independent and preserves owner/privacy scope."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('metadata_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import web


class MetadataTests(fixtures.HomeSearchTests):
    def test_first_cards_do_not_wait_for_statistics(self):
        jid = self.job('user:alice', 'Public first card')
        self.job('user:bob', 'Other account')
        with patch.object(web, 'subs_list', side_effect=AssertionError('blocking stats')), \
             patch.object(web, 'category_counts', side_effect=AssertionError('blocking stats')), \
             patch.object(web, 'reading_now', side_effect=AssertionError('blocking stats')), \
             patch.object(web.shutil, 'disk_usage', side_effect=AssertionError('blocking disk')):
            response = self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['metadata_pending'])
        self.assertEqual([r['id'] for r in response.json['jobs']], [jid])
        self.assertEqual(response.json['cats'], {})
        self.assertIsNone(response.json['disk']['free'])

    def test_first_cards_only_select_short_analysis_fields(self):
        from shiguang import core
        import json
        jid = self.job('user:alice', 'A lesson')
        core.q('UPDATE jobs SET analysis=? WHERE id=?', (json.dumps({
            'library': 'Videos', 'tags': ['test'], 'creator': 'Author',
            'summary': 'long' * 10000, 'raw': 'private raw payload', 'future_blob': 'large' * 10000}), jid))
        response = self.alice.get('/api/jobs?compact=1&defer_metadata=1')
        self.assertEqual(response.status_code, 200)
        analysis = response.json['jobs'][0]['analysis']
        self.assertEqual(analysis['tags'], ['test'])
        self.assertEqual(analysis['creator'], 'Author')
        self.assertNotIn('summary', analysis)
        self.assertNotIn('raw', analysis)
        self.assertNotIn('future_blob', analysis)

    def test_metadata_returns_no_cards_and_keeps_account_scope(self):
        self.job('user:alice', 'Alice')
        self.job('user:bob', 'Bob')
        response = self.alice.get('/api/library/metadata')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['jobs'], [])
        self.assertEqual(response.json['storage_owner'], 'user:alice')
        self.assertEqual(sum(response.json['cats'].values()), 1)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertFalse(response.json['metadata_pending'])

    def test_counts_group_visible_rows_once_and_restrict_admin_search(self):
        from shiguang import core
        self.job('user:alice', 'Lesson one')
        self.job('user:alice', 'Lesson two')
        self.job('user:admin', 'Lesson three')
        linked = self.job('user:bob', 'Lesson linked')
        hidden = self.job('user:bob', 'Lesson private')
        failed = self.job('user:alice', 'Lesson failed')
        core.q("UPDATE jobs SET status='failed' WHERE id=?", (failed,))
        core.q("UPDATE jobs SET status='linked',analysis='{}' WHERE id=?", (linked,))
        with patch.object(web, 'hidden_ids', return_value={hidden}):
            self.assertEqual(self.admin.get('/api/jobs?compact=1').json['cats'], {'Talks': 3, 'Other': 1})
            self.assertEqual(self.alice.get('/api/jobs?compact=1').json['cats'], {'Talks': 2})
            with patch.object(web, 'q', wraps=web.q) as queries:
                response = self.admin.get('/api/jobs?mode=exact&q=Lesson&compact=1')
                self.assertEqual(response.json['cats'], {'Talks': 1})
                counts = [c for c in queries.call_args_list if web.CATEGORY_SQL in c.args[0]]
                self.assertEqual(len(counts), 1)
                self.assertIn('GROUP BY', counts[0].args[0])

    def test_player_detail_omits_global_stats_but_enforces_scope(self):
        jid = self.job('user:alice', 'Lesson')
        url = f'/api/jobs?only=1&ids={jid}'
        ordinary = self.alice.get(url).json
        self.assertIn('cats', ordinary)
        with patch.object(web, 'category_counts', side_effect=AssertionError('unneeded category scan')), \
             patch.object(web, 'subs_list', side_effect=AssertionError('unneeded subscription scan')), \
             patch.object(web, 'reading_now', side_effect=AssertionError('unneeded reading scan')), \
             patch.object(web.shutil, 'disk_usage', side_effect=AssertionError('unneeded disk check')):
            response = self.alice.get(url + '&detail=1')
            self.assertEqual(set(response.json), {'jobs', 'storage_owner'})
            self.assertEqual(response.json['jobs'], ordinary['jobs'])
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertEqual(self.bob.get(url + '&detail=1').json['jobs'], [])
            self.assertEqual(self.admin.get(url + '&detail=1&mode=exact').json['jobs'], [])

    def test_legacy_response_still_includes_statistics(self):
        self.job('user:alice', 'Alice')
        response = self.alice.get('/api/jobs?compact=1')
        self.assertEqual(sum(response.json['cats'].values()), 1)
        self.assertGreater(response.json['disk']['total'], 0)


if __name__ == '__main__':
    unittest.main()

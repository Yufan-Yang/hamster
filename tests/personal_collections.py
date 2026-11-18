"""HTTP regression coverage for personal lists, archived identity and privacy."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

spec = importlib.util.spec_from_file_location('collection_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import collections, core, pipeline, trash, web  # noqa: E402


class CollectionsTests(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def lists(self, client=None, **options):
        response = (client or self.alice).get('/api/collections', **options)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response.json['items']

    def create(self, name, client=None, **options):
        response = (client or self.alice).post('/api/collections', json={'name': name}, **options)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json['item']['id']

    def edit(self, ident, action, ids, client=None, headers=None, **payload):
        return (client or self.alice).post(f'/api/collections/{ident}/items', headers=headers,
                                          json={'action': action, 'job_ids': ids, **payload})

    def ids(self, ident, client=None, **options):
        response = (client or self.alice).get(f'/api/collections/{ident}', **options)
        self.assertEqual(response.status_code, 200, response.json)
        return [row['id'] for row in response.json['items']]

    def test_orders_batches_idempotency_and_independent_watch_state(self):
        later = self.lists()[0]['id']
        first, second, third = [self.job('user:alice', name) for name in ('One', 'Two', 'Three')]
        core.q("UPDATE jobs SET files=? WHERE id=?", (json.dumps(['/test/one.mp4']), first))
        core.q('INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES(?,?,0,100,100,1,?)',
               ('user:alice', first, time.time()))
        named = self.create('周末')
        self.assertEqual(self.create('周末'), named)
        for _ in range(2):
            self.assertEqual(self.edit('later', 'add', [first, second, first, third]).status_code, 200)
        self.assertEqual(self.ids(later), [first, second, third])
        self.assertEqual(self.edit(later, 'reorder', [third, first], before_id=second).status_code, 200)
        self.assertEqual(self.ids(later), [third, first, second])
        self.assertEqual(self.edit(later, 'reorder', [third], before_id=None).status_code, 200)
        self.assertEqual(self.ids(later), [first, second, third])
        for _ in range(2):
            self.assertEqual(self.edit(later, 'move', [second, first], target_id=named).status_code, 200)
        self.assertEqual(self.ids(later), [third])
        page = self.alice.get(f'/api/collections/{named}?offset=1&limit=1').json
        self.assertEqual((page['total'], page['more']), (2, False))
        self.assertEqual(page['items'], [{'id': first, 'title': 'One', 'playable': True, 'watched': True}])
        self.assertEqual(self.edit(named, 'remove', [first, second]).status_code, 200)
        self.assertEqual(self.ids(named), [])
        self.assertEqual(core.q('SELECT done FROM watch WHERE job_id=?', (first,), one=True)[0], 1)

    def test_owner_isolation_partial_failure_and_fixed_watch_later(self):
        later = self.lists()[0]['id']
        named = self.create('片单')
        own = self.job('user:alice', 'mine')
        foreign = self.job('user:bob', 'other')
        for client in (self.admin, self.bob):
            self.assertEqual(self.lists(client)[0]['count'], 0)
            self.assertEqual(client.get(f'/api/collections/{named}').status_code, 404)
            self.assertEqual(self.edit(named, 'add', [foreign], client).status_code, 404)
        self.assertEqual(self.edit(later, 'add', [own, foreign]).status_code, 404)
        self.assertEqual(self.ids(later), [])
        self.assertEqual(self.edit(later, 'add', [own], headers={'X-Storage-Owner':'user:bob'}).status_code, 409)
        self.assertEqual(self.edit(later, 'add', [True]).status_code, 400)
        self.assertEqual(self.alice.post(f'/api/collections/{later}/rename', json={'name':'new'}).status_code, 400)
        self.assertEqual(self.alice.post(f'/api/collections/{later}/delete', json={}).status_code, 400)
        self.assertEqual(self.alice.post(f'/api/collections/{named}/rename', json={'name': '电影'}).json['item']['name'], '电影')
        self.edit(named, 'add', [own])
        self.assertEqual(self.alice.post(f'/api/collections/{named}/delete', json={}).status_code, 200)
        self.assertEqual(len(core.q('SELECT id FROM jobs WHERE id=?', (own,))), 1)

    def test_hidden_names_items_filtered_before_counts_and_pages_and_sort_preserves_hidden_slots(self):
        later = self.lists()[0]['id']
        first, secret, second = [self.job('user:alice', name) for name in ('first', 'secret', 'second')]
        self.edit(later, 'add', [first, secret, second])
        web.privacy_set('user:alice', [], [secret])
        web.privacy_tokens['private'] = {'owner':'user:alice', 'expires':time.time()+60, 'reveal':True}
        private = {'X-Privacy-Token':'private', 'X-Expected-Private':'1'}
        named = self.create('隐藏名称', headers=private)
        self.assertEqual(self.edit(named, 'add', [secret], headers=private).status_code, 200)
        self.assertEqual(self.lists(), [{'id':later, 'count':2, 'name':'稍后看', 'private':False, 'watch_later':True}])
        self.assertEqual(self.edit(later, 'add', [secret, first]).status_code, 404)
        self.assertEqual(self.ids(later, query_string={'offset':1,'limit':1}), [second])
        self.assertEqual(self.ids(later, headers=private), [secret])
        self.assertEqual(self.edit(later, 'reorder', [second], before_id=first).status_code, 200)
        self.assertEqual(self.ids(later), [second, first])
        self.assertEqual([r[0] for r in core.q('SELECT job_id FROM personal_collection_items WHERE collection_id=? ORDER BY position', (later,))], [second, secret, first])
        self.assertEqual(self.alice.get(f'/api/collections/{named}').status_code, 404)
        self.assertEqual(self.alice.post('/api/collections', json={'name':'stale'}, headers={'X-Expected-Private':'1'}).status_code, 403)
        web.privacy_tokens['private']['expires'] = time.time()-1
        self.assertEqual(self.alice.get('/api/collections', headers=private).status_code, 403)

    def test_inbox_duplicate_download_and_completion_keep_one_personal_reference(self):
        url = 'https://example.test/lesson/video.mp4'
        jid, how = pipeline.add_job_ex(url, owner='user:alice')
        self.assertEqual(how, 'new')
        later = self.lists()[0]['id']
        self.assertEqual(self.edit('later', 'add', [jid]).status_code, 200)
        duplicate, how = pipeline.add_job_ex(url, owner='user:alice')
        self.assertEqual((duplicate, how), (jid, 'duplicate'))
        self.assertEqual(self.edit('later', 'add', [duplicate]).status_code, 200)
        core.update(jid, status='done', files=['/test/video.mp4'])
        detail = self.alice.get(f'/api/collections/{later}').json
        self.assertEqual(detail['total'], 1)
        self.assertTrue(detail['items'][0]['playable'])
        self.assertFalse(detail['items'][0]['watched'])

    def test_classified_source_and_hidden_tag_aliases_match_library_scope(self):
        later = self.lists()[0]['id']
        ordinary = self.job('user:alice', 'visible')
        hidden = self.job('user:alice', 'tagged', tags=['alias'])
        inherited = self.job('user:alice', 'unknown source')
        self.edit(later, 'add', [ordinary, hidden, inherited])
        core.kv_set('tag_aliases', {'alias': 'hidden'})
        web.privacy_set('user:alice', ['hidden'], [])
        core.q("UPDATE jobs SET source='crawl:9000000' WHERE id=?", (inherited,))
        self.assertEqual(self.ids(later), [ordinary])
        web.privacy_tokens['p'] = {'owner':'user:alice', 'expires':time.time()+60, 'reveal':True}
        self.assertEqual(self.ids(later, headers={'X-Privacy-Token':'p'}), [hidden, inherited])

    def test_revoked_token_rolls_back_edits(self):
        web.privacy_tokens['p'] = {'owner':'user:alice', 'expires':time.time()+60, 'reveal':True}
        original = collections._scope
        def revoke(*args):
            result = original(*args)
            web.privacy_tokens.pop('p')
            return result
        with patch.object(collections, '_scope', side_effect=revoke):
            response = self.alice.post('/api/collections', json={'name':'private name'}, headers={'X-Privacy-Token':'p'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(core.q('SELECT id FROM personal_collections WHERE name=?', ('private name',)))

    def test_archived_entries_follow_restore_and_survive_reused_job_id(self):
        later = self.lists()[0]['id']
        original = self.job('user:alice', 'old')
        self.edit(later, 'add', [original])
        trash.trash_job(original)
        archived = core.q('SELECT id FROM job_trash WHERE job_id=?', (original,), one=True)[0]
        self.assertEqual(self.lists()[0]['count'], 0)
        core.q("INSERT INTO jobs(id,owner,url,title,status) VALUES(?,'user:alice','https://example.test/replacement','replacement','done')", (original,))
        self.assertEqual(self.ids(later), [])
        restored = trash.restore(archived, 'user:alice')
        self.assertNotEqual(restored, original)
        self.assertEqual(self.ids(later), [restored])
        trash.trash_job(restored)
        archived = core.q('SELECT id FROM job_trash WHERE job_id=?', (restored,), one=True)[0]
        trash.purge(archived, 'user:alice')
        self.assertEqual(self.ids(later), [])
        self.assertFalse(core.q('SELECT 1 FROM personal_collection_items'))

    def test_login_combines_matching_names_and_default_lists_in_order(self):
        account_later = self.lists()[0]['id']
        account_named = self.create('周末')
        mine = self.job('user:alice', 'account')
        self.edit(account_later, 'add', [mine])
        self.edit(account_named, 'add', [mine])
        device = 'e'*32
        anon = core.app.test_client()
        anon.set_cookie(web.DEVICE_COOKIE, device)
        theirs = self.job(device, 'device')
        self.edit('later', 'add', [theirs], anon)
        self.edit(self.create('周末', anon), 'add', [theirs], anon)
        archive_only = self.create('归档', anon)
        self.edit(archive_only, 'add', [theirs], anon)
        trash.trash_job(theirs)
        archived = core.q('SELECT id FROM job_trash WHERE job_id=?', (theirs,), one=True)[0]
        core.q('UPDATE users SET pw=? WHERE name=?', (generate_password_hash('password'), 'alice'))
        self.assertEqual(anon.post('/api/login', json={'name':'alice','password':'password'}).status_code, 200)
        restored = trash.restore(archived, 'user:alice')
        for ident in (account_later, account_named):
            self.assertEqual(self.ids(ident, anon), [mine, restored])
        self.assertEqual(self.ids(archive_only, anon), [restored])
        self.assertFalse(core.q('SELECT 1 FROM personal_collections WHERE owner=?', (device,)))

    def test_concurrent_add_dedup_and_database_restart(self):
        later = self.lists()[0]['id']
        own = self.job('user:alice', 'lesson')
        def add(_):
            c = core.app.test_client()
            c.set_cookie(web.DEVICE_COOKIE, 'a'*32)
            with c.session_transaction() as session:
                session['user'] = 'alice'
            return self.edit('later','add',[own],c).status_code
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(add, range(4))), [200]*4)
        self.assertEqual(self.ids(later), [own])
        core.DB.close()
        core.init_db()
        self.addCleanup(core.DB.close)
        self.assertEqual(self.ids(later), [own])


if __name__ == '__main__':
    unittest.main()

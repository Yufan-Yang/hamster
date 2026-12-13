"""Original platform membership is owned metadata, independent of downloads."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import MagicMock, patch
from flask import g

spec = importlib.util.spec_from_file_location('native_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import channels, core, heal, native_series as native, pipeline, series, web  # noqa: E402


class NativeSeriesTests(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def test_collection_share_queues_all_members_in_order_and_deduplicates(self):
        vids = [f'BV{n:010d}' for n in range(180)]
        season = {'id': 2511211, 'mid': 349111916, 'title': '星露谷合集',
                  'ep_count': len(vids), 'sections': [{'episodes': [{'bvid': vid} for vid in vids]}]}
        short = MagicMock()
        short.__enter__.return_value.is_redirect = True
        short.__enter__.return_value.headers = {
            'Location': f'https://m.bilibili.com/video/{vids[24]}?share_from=season'
        }
        form = {'text': 'https://b23.tv/kSZ0bnd'}
        with patch.object(web, 'internal_link', return_value=None), \
                patch.object(native.requests, 'head', return_value=short) as head, \
                patch.object(pipeline, 'bili_view', return_value={'ugc_season': season}) as view:
            first = self.alice.post('/api/add', data=form)
            second = self.alice.post('/api/add', data=form)
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertFalse(head.call_args.kwargs['allow_redirects'])
        view.assert_called_with(vids[24], tries=1)
        self.assertEqual(first.json['collection_count'], 180)
        self.assertEqual(first.json['duplicates'], [])
        self.assertEqual(second.json['duplicates'], first.json['ids'])
        rows = core.q('SELECT key,owner FROM jobs ORDER BY id')
        self.assertEqual([(row['key'], row['owner']) for row in rows],
                         [(f'bilibili:{vid}:p1', 'user:alice') for vid in vids])
        core.q("UPDATE jobs SET status='done' WHERE id=?", (first.json['ids'][0],))
        listing = self.alice.get('/api/jobs?grouped=1&compact=1').get_json()['jobs']
        self.assertEqual(len(listing), 180)
        self.assertEqual({(job['series'], job['series_key']) for job in listing},
                         {('星露谷合集', native._native_identity(
                             'user:alice', 'bilibili:349111916', 'season:2511211'))})
        series_url = f"/api/series/{first.json['ids'][0]}"
        self.assertEqual(self.alice.get(series_url).get_json()['total'], 180)
        self.assertEqual(self.bob.get(series_url).status_code, 404)

    def test_import_and_follow_use_the_same_creator_collection(self):
        sub = self.subscription(key='bilibili:349111916')
        imported = self.job(sub['owner'], 'Earlier download')
        episode = self.member(sub, 'bilibili:BV9876543210:p1')
        collection = native.BiliDownload('bili-collection:349111916:season:2511211', 'Old title', [])
        with core.DB:
            collection.record(core.DB, imported)
        self.snapshot(sub, title='Current creator title', members=('bilibili:BV9876543210:p',),
                      ident='season:2511211')
        combined = native.attach([{'id': imported}, episode])
        self.assertEqual({job['series'] for job in combined}, {'Current creator title'})
        self.assertEqual(len({job['series_key'] for job in combined}), 1)
        self.assertEqual(self.alice.get(f'/api/series/{imported}').get_json()['total'], 2)

    def test_multipart_course_restores_all_31_differently_named_parts(self):
        vid = 'BV1ZLpM6CExX'
        for owner, count in [('user:alice', 31), ('user:bob', 2)]:
            for n in range(1, count+1):
                jid = self.job(owner, f'{n}. 课程中的不同主题')
                core.q('UPDATE jobs SET key=? WHERE id=?', (f'bilibili:{vid}:p{n}', jid))
                if owner == 'user:alice' and n == 1:
                    first = jid
        standalone = self.job('user:alice', '另外一门课程')
        core.q('UPDATE jobs SET key=? WHERE id=?', ('bilibili:BV0000000001:p1', standalone))
        native.restore_multipart()
        self.assertEqual(self.alice.get(f'/api/series/{first}').json['total'], 31)
        native.remember_multipart(vid, {'pages': [{}, {}], 'title': '李宏毅课程'})
        response = self.alice.get(f'/api/series/{first}').json
        self.assertEqual((response['series'], response['total']), ('李宏毅课程', 31))
        self.assertNotIn('series_key', native.attach([{'id': standalone}])[0])

    def test_regular_episode_link_does_not_trigger_collection_lookup(self):
        with patch.object(pipeline, 'bili_view') as view:
            result = native.bili_collection_download(
                'https://www.bilibili.com/video/BV1234567890/')
        self.assertIsNone(result)
        view.assert_not_called()

    def test_collection_later_page_failure_does_not_queue_first_page(self):
        first_page = {'archives': [{'bvid': f'BV{n:010d}'} for n in range(30)], 'page': {'total': 31}}
        with patch.object(web, 'internal_link', return_value=None), \
                patch.object(native, '_bili_get', side_effect=[first_page, ValueError('page failed')]):
            response = self.alice.post('/api/add', json={
                'text': 'https://space.bilibili.com/123/lists/4?type=season',
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn('第 2 页', response.json['error'])
        self.assertFalse(core.q('SELECT id FROM jobs'))

    def test_collection_short_link_failure_does_not_add_regular_video(self):
        with patch.object(web, 'internal_link', return_value=None), \
                patch.object(native.requests, 'head', side_effect=native.requests.Timeout), \
                patch.object(pipeline, 'bili_parts') as parts:
            response = self.alice.post('/api/add', json={'text': 'https://b23.tv/kSZ0bnd'})
        self.assertIn('短链展开失败', response.json['error'])
        parts.assert_not_called()

    def test_collection_directory_checks_unique_members_against_reported_total(self):
        page = {'archives': [{'bvid': 'BV1234567890'}] * 2, 'page': {'total': 2}}
        with patch.object(native, '_bili_get', return_value=page):
            with self.assertRaisesRegex(ValueError, '分集不完整'):
                native.bili_collection_download('https://space.bilibili.com/123/lists/4?type=season')

    def test_interrupted_batch_returns_counts_and_resubmission_fills_remaining(self):
        collection = native.BiliDownload('bili-collection:123:season:4', 'Example', [
            'https://www.bilibili.com/video/BV1234567890', 'https://www.bilibili.com/video/BV9876543210',
        ])
        add_job = pipeline.add_job_ex

        def interrupt_second(link, **options):
            if link == collection.links[1]:
                raise sqlite3.OperationalError('database is locked')
            return add_job(link, **options)

        payload = {'text': 'https://space.bilibili.com/123/lists/4?type=season'}
        with patch.object(heal, 'HEAL', True), patch.object(web, 'internal_link', return_value=None), \
                patch.object(native, 'bili_collection_download', return_value=collection):
            with patch.object(pipeline, 'add_job_ex', side_effect=interrupt_second):
                partial = self.alice.post('/api/add', json=payload).json
                self.assertIsNone(core.q("SELECT id FROM tasks WHERE kind='repair_agent'", one=True))
                self.alice.post('/api/add', json=payload)
                self.assertEqual(core.q("SELECT COUNT(*) AS n FROM tasks WHERE kind='repair_agent'", one=True)['n'], 1)
            retry = self.alice.post('/api/add', json=payload).json
        self.assertEqual(partial['collection_receipts'], [{'expected': 2, 'processed': 1, 'remaining': 1}])
        self.assertIn('重新提交', partial['collection_errors'][0])
        self.assertEqual(retry['collection_receipts'], [{'expected': 2, 'processed': 2, 'remaining': 0}])
        self.assertEqual(retry['duplicates'], partial['ids'])
        self.assertEqual(len(core.q('SELECT id FROM jobs')), 2)

    def test_recovered_stall_cancels_diagnosis_and_keeps_download_complete(self):
        jid = self.job('user:alice', 'Example')
        with patch.object(heal, 'HEAL', True):
            heal.download_stall(jid, ('merging', 0))
            incident = core.q('SELECT id,state FROM incidents', one=True)
            task = core.q("SELECT * FROM tasks WHERE kind='repair_agent'", one=True)
            self.assertEqual(incident['state'], 'healing')
            self.assertGreater(task['not_before'], time.time())
            core.q("UPDATE jobs SET status='done' WHERE id=?", (jid,))
            heal.download_stall(jid, ('done', 100), recovered=True)
            heal.repair_agent_done(task, {'state': 'diagnosed', 'diagnosis': 'old result'})
        self.assertEqual(core.q('SELECT state FROM incidents', one=True)['state'], 'resolved')
        self.assertEqual(core.q("SELECT state FROM tasks WHERE id=?", (task['id'],), one=True)['state'], 'done')
        self.assertEqual(core.q('SELECT status FROM jobs WHERE id=?', (jid,), one=True)['status'], 'done')

    def test_release_failure_receipt_is_consumed_once(self):
        revision = 'a' * 40
        receipt = self.path / f'{revision}.fixture'
        receipt.write_text(f'{revision} health_checks\n')
        with patch.object(heal, 'HEAL', True):
            heal.collect_release_failures(self.path)
            heal.collect_release_failures(self.path)
        self.assertFalse(receipt.exists())
        incident = core.q('SELECT count,context FROM incidents', one=True)
        self.assertEqual(incident['count'], 1)
        self.assertEqual(json.loads(incident['context'])['revision'], revision)
        self.assertEqual(core.q("SELECT COUNT(*) AS n FROM tasks WHERE kind='repair_agent'", one=True)['n'], 1)

    def subscription(self, owner='user:alice', key='bilibili:123'):
        platform, ident = key.split(':', 1)
        url = f'https://space.bilibili.com/{ident}/upload/video' if platform == 'bilibili' else f'https://www.youtube.com/{ident}/videos'
        core.q('INSERT INTO subs(owner,platform,key,url,name,created,seen) VALUES(?,?,?,?,?,?,?)',
               (owner, platform, key, url, 'Creator', time.time(), '[]'))
        return dict(core.q('SELECT * FROM subs WHERE owner=? AND key=?', (owner, key), one=True))

    def member(self, sub, key='bilibili:BV1234567890:p1'):
        jid = self.job(sub['owner'], 'A title without numbered-series hints')
        core.q('UPDATE jobs SET source=?,key=? WHERE id=?', (f"sub:{sub['id']}", key, jid))
        return {'id': jid}

    def snapshot(self, sub, title='Original playlist', members=('bilibili:BV1234567890:p',), ident='season:4'):
        data = {'owner': sub['owner'], 'sub_key': sub['key'], 'catalogue': [{'id': ident, 'title': title}],
                'groups': {ident: {'title': title, 'members': list(members), 'updated': time.time()}}, 'catalog_due': time.time() + 86400}
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        return data

    def tick(self):
        with patch.object(native.time, 'sleep', side_effect=StopIteration), self.assertRaises(StopIteration):
            native.loop()

    def test_episode_not_added_to_platform_playlist_joins_unique_numbered_family(self):
        sub = self.subscription()
        previous, latest = self.member(sub), self.member(sub, 'bilibili:BV9876543210:p1')
        title = '新三国up锐评神探狄仁杰23：这也有小妈文学可看？'
        core.q('UPDATE jobs SET title=? WHERE id=?', (title, latest['id']))
        entry = {'id': 'season:4', 'title': '合集·神探狄仁杰', 'members': [], 'complete': False}
        archives = {'archives': [{'bvid': 'BV1234567890', 'title': '新三国up锐评神探狄仁杰22：大人真乃神人也！'}],
                    'page': {'total': 1}}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)), \
                patch.object(native, '_bili_get', return_value=archives):
            native.sync_sub(sub)
        data = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertNotIn('bilibili:BV9876543210:p', data['groups']['season:4']['members'])
        with patch.object(native.requests.Session, 'get', side_effect=AssertionError('request handler went online')):
            native.attach([previous, latest])
            self.assertEqual(latest['series_key'], previous['series_key'])
            player = self.alice.get(f"/api/series/{latest['id']}")
            self.assertEqual(player.status_code, 200, player.json)
            self.assertEqual(player.json['total'], 2)
            page = self.alice.get('/api/jobs?grouped=1&limit=1').json
        self.assertEqual({job['id'] for job in page['jobs']}, {previous['id'], latest['id']})
        self.assertFalse(page['more'])
        # Hidden siblings remain hidden after family matching, including counts.
        core.q('INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)', ('user:alice', '[]', json.dumps([previous['id']])))
        self.assertEqual(self.alice.get(f"/api/series/{latest['id']}").json['total'], 1)
        self.assertEqual(self.bob.get(f"/api/series/{latest['id']}").status_code, 404)

    def test_numbered_family_is_scoped_and_ambiguous_matches_do_not_merge(self):
        sub = self.subscription()
        latest = self.member(sub, 'bilibili:BV9876543210:p1')
        core.q('UPDATE jobs SET title=? WHERE id=?', ('原作者系列23：内容', latest['id']))
        family = series.series_key(series.numbered_name('原作者系列22：内容'))
        data = self.snapshot(sub)
        data['groups']['season:4']['families'] = [family]
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        foreign = []
        for other in (self.subscription('user:bob'), self.subscription(key='bilibili:456')):
            job = self.member(other, 'bilibili:BV9876543210:p1')
            core.q('UPDATE jobs SET title=? WHERE id=?', ('原作者系列23：内容', job['id']))
            foreign.append(job)
        native.attach([latest, *foreign])
        self.assertIn('series_key', latest)
        self.assertTrue(all('series_key' not in job for job in foreign))
        data['catalogue'].append({'id': 'season:5', 'title': 'Second collection'})
        data['groups']['season:5'] = {'title': 'Second collection', 'members': [], 'families': [family]}
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        self.assertNotIn('series_key', native.attach([{'id': latest['id']}])[0])
        data['groups']['season:5']['members'] = ['bilibili:BV9876543210:p']
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        self.assertEqual(native.attach([{'id': latest['id']}])[0]['series'], 'Second collection')

    def test_complete_bilibili_catalogue_preserves_numbered_family_evidence(self):
        sub = self.subscription()
        title = '原作者系列22：内容'
        data = {'items_lists': {'seasons_list': [{'meta': {'season_id': 4, 'name': 'Original playlist', 'total': 1},
                                                'archives': [{'bvid': 'BV1234567890', 'title': title}]}], 'page': {'total': 1}}}
        with patch.object(native, '_bili_get', return_value=data), patch.object(native, '_bili_members') as members:
            native.sync_sub(sub)
        members.assert_not_called()
        snapshot = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertEqual(snapshot['groups']['season:4']['families'], [series.series_key(series.numbered_name(title))])

    def test_youtube_playlist_titles_support_new_numbered_episode(self):
        sub = self.subscription(key='youtube:@lessons')
        latest = self.member(sub, 'youtube:abcdefghijk')
        core.q('UPDATE jobs SET title=? WHERE id=?', ('Original lessons EP23: content', latest['id']))
        entry = {'id': 'PLabcdefghijkl', 'title': 'Original playlist', 'members': [], 'complete': False}
        with patch.object(native, '_youtube_catalogue', return_value=([entry], False)), \
                patch.object(native, '_youtube', return_value=([{'id': 'abcdefghij0', 'title': 'Original lessons EP22: content'}], False)):
            native.sync_sub(sub)
        self.assertEqual(native.attach([latest])[0]['series'], 'Original playlist')

    def test_new_automatic_episode_refreshes_fresh_snapshot_and_joins_original_collection(self):
        sub = self.subscription()
        previous = self.member(sub)
        latest = self.member(sub, 'bilibili:BV9876543210:p1')
        core.q('UPDATE jobs SET title=?,analysis=? WHERE id=?',
               ('新三国up锐评神探狄仁杰23：这也有小妈文学可看？',
                json.dumps({'library': 'Videos', 'title': '新三国up锐评神探狄仁杰23：这也有小妈文学可看？'}), latest['id']))
        checked = time.time()
        core.q('UPDATE subs SET checked=? WHERE id=?', (checked, sub['id']))
        data = self.snapshot(sub, title='神探狄仁杰锐评')
        data.update(subscription_checked=checked - 3600, next=checked + 3600)
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        entry = {'id': 'season:4', 'title': '神探狄仁杰锐评',
                 'members': ['bilibili:BV1234567890:p', 'bilibili:BV9876543210:p'], 'complete': True}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)) as catalogue:
            self.tick()
        catalogue.assert_called_once()
        native.attach([previous, latest])
        self.assertEqual(previous['series_key'], latest['series_key'])
        self.assertEqual(latest['series'], '神探狄仁杰锐评')
        self.assertEqual(self.alice.get(f"/api/series/{latest['id']}").json['total'], 2)
        page = self.alice.get('/api/jobs?grouped=1&limit=1').json
        self.assertEqual({job['id'] for job in page['jobs']}, {previous['id'], latest['id']})
        self.assertFalse(page['more'])
        with patch.object(native, '_bili_catalogue') as catalogue:
            self.tick()
        catalogue.assert_not_called()

    def test_existing_snapshot_catches_up_to_last_automatic_check_after_upgrade(self):
        sub = self.subscription()
        self.member(sub)
        core.q('UPDATE subs SET checked=? WHERE id=?', (time.time(), sub['id']))
        data = self.snapshot(sub)
        data['next'] = time.time() + 3600
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        entry = {'id': 'season:4', 'title': 'Original playlist', 'members': data['groups']['season:4']['members'], 'complete': True}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)) as catalogue:
            self.tick()
        catalogue.assert_called_once()

    def test_automatic_refresh_failure_keeps_membership_and_respects_retry_delay(self):
        sub = self.subscription()
        job = self.member(sub)
        checked = time.time()
        core.q('UPDATE subs SET checked=? WHERE id=?', (checked, sub['id']))
        data = self.snapshot(sub)
        data.update(subscription_checked=checked - 3600, next=checked + 3600)
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        with patch.object(native, '_bili_catalogue', side_effect=TimeoutError) as catalogue:
            self.tick()
        catalogue.assert_called_once()
        native.attach([job])
        self.assertEqual(job['series'], 'Original playlist')
        # Another uploader check must not bypass a platform failure's backoff.
        core.q('UPDATE subs SET checked=? WHERE id=?', (checked + 1, sub['id']))
        with patch.object(native, '_bili_catalogue') as catalogue:
            self.tick()
        catalogue.assert_not_called()

    def test_new_automatic_check_restarts_incomplete_pages_without_dropping_old_members(self):
        sub = self.subscription()
        checked = time.time()
        core.q('UPDATE subs SET checked=? WHERE id=?', (checked, sub['id']))
        data = self.snapshot(sub)
        data.update(subscription_checked=checked - 3600, next=checked + 3600, catalog_page=2,
                    catalog_work=[{'id': 'season:4', 'title': 'Old title'}])
        data['groups']['season:4']['pending'] = {'page': 3, 'members': ['bilibili:partial:p']}
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        entry = {'id': 'season:4', 'title': 'Original playlist', 'members': [], 'complete': False}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)) as catalogue, \
                patch.object(native, '_bili_members', side_effect=[(['bilibili:first:p'], True, []), (['bilibili:second:p'], True, [])]) as members:
            self.tick()
        self.assertEqual(catalogue.call_args.args[1], 1)
        self.assertEqual([call.args[2] for call in members.call_args_list], [1, 2])
        updated = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertIn('bilibili:BV1234567890:p', updated['groups']['season:4']['members'])
        self.assertEqual(updated['groups']['season:4']['pending']['page'], 3)

    def test_new_automatic_youtube_check_refreshes_playlist_members(self):
        sub = self.subscription(key='youtube:@lessons')
        job = self.member(sub, 'youtube:abcdefghijk')
        checked = time.time()
        core.q('UPDATE subs SET checked=? WHERE id=?', (checked, sub['id']))
        data = self.snapshot(sub, members=(), ident='PLabcdefghijkl')
        data.update(subscription_checked=checked - 3600, next=checked + 3600)
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        entry = {'id': 'PLabcdefghijkl', 'title': 'Original playlist', 'members': [], 'complete': False}
        with patch.object(native, '_youtube_catalogue', return_value=([entry], False)), \
                patch.object(native, '_youtube_members', return_value=(['youtube:abcdefghijk'], False, [])) as members:
            self.tick()
        members.assert_called_once()
        native.attach([job])
        self.assertEqual(job['series'], 'Original playlist')

    def test_original_group_and_part_identity_without_network_or_analysis_changes(self):
        sub = self.subscription()
        first, second = self.member(sub), self.member(sub, 'bilibili:BV1234567890:p3')
        self.snapshot(sub)
        original = core.q('SELECT analysis FROM jobs WHERE id=?', (first['id'],), one=True)['analysis']
        with patch.object(native.requests.Session, 'get', side_effect=AssertionError('request handler went online')):
            native.attach([first, second])
        self.assertEqual((first['series'], second['series']), ('Original playlist', 'Original playlist'))
        self.assertEqual(first['series_key'], second['series_key'])
        self.assertEqual(core.q('SELECT analysis FROM jobs WHERE id=?', (first['id'],), one=True)['analysis'], original)

    def test_sign_in_keeps_native_membership_when_both_owners_follow_the_creator(self):
        old = 'd' * 32
        anonymous = self.subscription(old)
        account = self.subscription()
        job = self.member(anonymous)
        self.snapshot(anonymous)
        with core.app.test_request_context('/'):
            g.device = old
            web.sign_in('alice')
        saved = core.q('SELECT owner,source FROM jobs WHERE id=?', (job['id'],), one=True)
        self.assertEqual((saved['owner'], saved['source']), ('user:alice', f"sub:{account['id']}"))
        native.attach([job])
        self.assertEqual(job['series'], 'Original playlist')

    def test_same_name_from_other_owners_and_creators_never_merges(self):
        alice, bob = self.subscription(), self.subscription('user:bob')
        other = self.subscription(key='bilibili:456')
        self.snapshot(alice); self.snapshot(other)
        a, b, o = self.member(alice), self.member(bob), self.member(other)
        native.attach([a, b, o])
        self.assertNotIn('series', b)
        self.assertNotEqual(a['series_key'], o['series_key'])
        self.snapshot(bob)
        native.attach([b])
        self.assertNotEqual(a['series_key'], b['series_key'])
        core.q('DELETE FROM subs WHERE id=?', (alice['id'],))
        self.assertNotIn('series', native.attach([{'id': a['id']}])[0])

    def test_foreign_subscription_source_is_not_membership(self):
        sub = self.subscription('user:bob')
        self.snapshot(sub)
        job = self.member(sub)
        core.q('UPDATE jobs SET owner=? WHERE id=?', ('user:alice', job['id']))
        self.assertNotIn('series', native.attach([job])[0])

    def test_legacy_subscription_with_missing_or_invalid_key_is_skipped(self):
        sub = self.subscription()
        job = self.member(sub)
        for key in (None, '', 'legacy', 'bilibili:'):
            core.q('UPDATE subs SET key=? WHERE id=?', (key, sub['id']))
            self.assertNotIn('series', native.attach([dict(job)])[0])
            with patch.object(native, '_bili_catalogue') as request:
                native.sync_sub({**sub, 'key': key})
                request.assert_not_called()
        native.move_owner('user:alice', 'user:bob')

    def test_catalogue_seeds_complete_groups_without_per_video_requests(self):
        sub = self.subscription()
        entry = {'id': 'season:4', 'title': 'Original title', 'members': ['bilibili:BV1234567890:p'], 'complete': True}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)), patch.object(native, '_bili_members') as fetch:
            native.sync_sub(sub)
        fetch.assert_not_called()
        data = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertEqual(data['groups']['season:4']['members'], entry['members'])
        self.assertGreater(data['next'], time.time())

    def test_large_playlist_continues_then_atomically_removes_stale_members(self):
        sub = self.subscription()
        data = self.snapshot(sub, members=['bilibili:stale:p'])
        data['groups']['season:4']['updated'] = 0
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        with patch.object(native, '_bili_members', side_effect=[(['bilibili:new1:p'], True, ['first']), (['bilibili:new2:p'], True, ['second'])]) as fetch:
            native.sync_sub(sub)
        self.assertEqual(fetch.call_args_list[0].args[2], 1)
        data = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertEqual(data['groups']['season:4']['pending']['page'], 3)
        self.assertEqual(data['groups']['season:4']['families'], ['first', 'second'])
        self.assertIn('bilibili:stale:p', data['groups']['season:4']['members'])
        with patch.object(native, '_bili_members', return_value=(['bilibili:new3:p'], False, ['third'])) as fetch:
            native.sync_sub(sub)
        self.assertEqual(fetch.call_args.args[2], 3)
        data = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertEqual(data['groups']['season:4']['members'], ['bilibili:new1:p', 'bilibili:new2:p', 'bilibili:new3:p'])
        self.assertEqual(data['groups']['season:4']['families'], ['first', 'second', 'third'])
        self.assertNotIn('pending', data['groups']['season:4'])

    def test_platform_failure_keeps_last_known_members_and_does_not_block_other_playlists(self):
        sub = self.subscription()
        data = self.snapshot(sub)
        data['groups']['season:4']['updated'] = 0
        data['catalogue'].append({'id': 'season:5', 'title': 'Another playlist'})
        data['groups']['season:5'] = {'title': 'Another playlist', 'members': []}
        core.kv_set(native.cache_key(sub['owner'], sub['key']), data)
        with patch.object(native, '_bili_members', side_effect=[TimeoutError('secret'), (['bilibili:BV5555555555:p'], False, [])]):
            native.sync_sub(sub)
        result = core.kv_get(native.cache_key(sub['owner'], sub['key']))
        self.assertEqual(result['groups']['season:4']['members'], ['bilibili:BV1234567890:p'])
        self.assertEqual(result['groups']['season:4']['error'], 'TimeoutError')
        self.assertEqual(result['groups']['season:5']['members'], ['bilibili:BV5555555555:p'])
        self.assertNotIn('secret', str(result))

    def test_paused_channel_keeps_known_series_and_other_channels_still_refresh(self):
        paused = self.subscription()
        job = self.member(paused)
        key = native.cache_key(paused['owner'], paused['key'])
        data = self.snapshot(paused)
        data.update(catalog_due=0)
        core.kv_set(key, data)
        self.subscription(key='youtube:@lessons')
        channels.set_paused(paused['id'], True)
        with patch.object(native, '_bili_catalogue') as catalogue, patch.object(native, '_bili_members') as members, \
                patch.object(native, '_youtube_catalogue', return_value=([], False)) as active:
            self.tick()
            native.sync_sub(paused)
        catalogue.assert_not_called()
        members.assert_not_called()
        active.assert_called_once()
        self.assertEqual(core.kv_get(key), data)
        self.assertEqual(native.attach([job])[0]['series'], 'Original playlist')
        channels.set_paused(paused['id'], False)
        entry = {'id': 'season:4', 'title': 'Updated catalogue', 'members': data['groups']['season:4']['members'],
                 'complete': True}
        with patch.object(native, '_bili_catalogue', return_value=([entry], False)) as catalogue:
            native.sync_sub(paused)  # stale scheduler row from before the pause
            catalogue.assert_not_called()
            legacy = {key: paused[key] for key in ('id', 'owner', 'key', 'url', 'platform')}
            native.sync_sub(legacy)
            catalogue.assert_called_once()
        self.assertEqual(native.attach([job])[0]['series'], 'Updated catalogue')

    def test_late_member_page_after_pause_resume_cannot_schedule_more_or_replace_new_cache(self):
        sub = self.subscription(key='youtube:@lessons')
        key = native.cache_key(sub['owner'], sub['key'])
        data = self.snapshot(sub, ident='PLabcdefghijkl')
        data['groups']['PLabcdefghijkl']['updated'] = 0
        core.kv_set(key, data)
        def pause_resume(*args):
            channels.set_paused(sub['id'], True)
            channels.set_paused(sub['id'], False)
            self.snapshot(sub, ident='PLabcdefghijkl', title='New generation')
            return ['youtube:abcdefghijk'], True, []
        with patch.object(native, '_youtube_members', side_effect=pause_resume) as members:
            self.tick()
        members.assert_called_once()
        self.assertEqual(core.kv_get(key)['groups']['PLabcdefghijkl']['title'], 'New generation')

    def test_late_catalogue_result_or_failure_does_not_overwrite_snapshot_after_resume(self):
        sub = self.subscription()
        data = self.snapshot(sub)
        data.update(catalog_due=0)
        key = native.cache_key(sub['owner'], sub['key'])
        core.kv_set(key, data)
        for failed in (False, True):
            with self.subTest(failed=failed):
                def change(*args):
                    channels.set_paused(sub['id'], True)
                    channels.set_paused(sub['id'], False)
                    if failed:
                        raise TimeoutError('late catalogue timeout')
                    return [], False
                with patch.object(native, '_bili_catalogue', side_effect=change) as catalogue:
                    self.tick()
                catalogue.assert_called_once()
                self.assertEqual(core.kv_get(key), data)

    def test_deleted_or_replaced_subscription_cannot_receive_late_snapshot(self):
        sub = self.subscription()
        def changed(*args):
            core.q('UPDATE subs SET owner=? WHERE id=?', ('user:bob', sub['id']))
            return [], False
        with patch.object(native, '_bili_catalogue', side_effect=changed):
            native.sync_sub(sub)
        self.assertIsNone(core.kv_get(native.cache_key(sub['owner'], sub['key'])))

    def test_account_migration_and_url_normalization(self):
        sub = self.subscription()
        self.snapshot(sub)
        job = self.member(sub)
        native.attach([job])
        previous_identity = job['series_key']
        native.move_owner('user:alice', 'user:bob')
        core.q('UPDATE subs SET owner=? WHERE id=?', ('user:bob', sub['id']))
        core.q('UPDATE jobs SET owner=? WHERE id=?', ('user:bob', job['id']))
        native.attach([job])
        self.assertEqual(job['series'], 'Original playlist')
        self.assertNotEqual(job['series_key'], previous_identity)
        self.assertIsNone(core.kv_get(native.cache_key('user:alice', sub['key'])))
        self.assertEqual(native.video_key('https://www.bilibili.com/video/BV1234567890?p=4'), 'bilibili:BV1234567890:p')
        self.assertEqual(native.video_key('https://youtu.be/abcdefghijk?si=tracking'), 'youtube:abcdefghijk')
        self.assertEqual(native.video_key('https://foreign.test/video/BV1234567890'), '')

    def test_account_merge_retains_newer_snapshots_for_same_followed_creator(self):
        old, new = self.subscription(), self.subscription('user:bob')
        self.snapshot(old, title='Newer original collection')
        data = self.snapshot(new, title='Older cached collection')
        data['groups']['season:4']['updated'] = 0
        core.kv_set(native.cache_key('user:bob', new['key']), data)
        native.move_owner('user:alice', 'user:bob')
        job = self.member(new)
        native.attach([job])
        self.assertEqual(job['series'], 'Newer original collection')


if __name__ == '__main__':
    unittest.main()

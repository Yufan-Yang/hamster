"""Local-only provider fixtures and authenticated playback/repair contracts."""
import json
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
import player_series as fixtures
from shiguang import core, pipeline, steward


class PartsAndNext(TestCase):
    setUp = fixtures.PlayerSeriesTests.setUp
    client = fixtures.PlayerSeriesTests.client
    collection = fixtures.PlayerSeriesTests.collection
    job = fixtures.PlayerSeriesTests.job
    episode = fixtures.PlayerSeriesTests.episode
    video = 'BV1abcdefghj'

    def part(self, n, owner='user:alice', status='done', video=None):
        jid = self.episode(n, owner=owner)
        url = pipeline.part_link(video or self.video, n)
        core.q('UPDATE jobs SET key=?,url=?,status=? WHERE id=?', (core.link_key(url), url, status, jid))
        return jid

    def test_manual_preview_then_confirm_only_gaps(self):
        jid = self.part(1)
        directory = Path(self.temp.name)
        file = directory / 'P1.mp4'
        file.write_bytes(b'fixture')
        root = patch.object(core, 'MEDIA', directory)
        root.start()
        self.addCleanup(root.stop)
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(file)]),jid))
        self.part(3, status='queued')
        self.part(4, owner='user:bob')
        listing = {'pages':[{'page':n, 'part':f'Episode {n}'} for n in range(1,5)]}
        path = f'/api/steward/parts/{jid}'
        with patch.object(pipeline, 'bili_view', return_value=listing) as api:
            inventory = self.alice.get('/api/steward/parts')
            self.assertEqual(inventory.json['items'][0]['local'], 2)
            api.assert_not_called()
            data = self.alice.post(path, json={'action':'inspect'}).json
            self.assertEqual((data['present'], data['pending'], data['total']), (1,1,4))
            self.assertEqual([m['page'] for m in data['missing']], [2,4])
            command = dict(action='queue',preview=data['preview'],pages=[2])
            self.assertEqual(self.alice.post(path,json=dict(command,pages=[1])).status_code,409)
            self.assertEqual(self.bob.post(path,json=command).status_code,404)
            self.assertEqual(self.alice.post(path,json=command).json['added'],1)
            self.assertEqual(self.alice.post(path,json=command).json['added'],0)
            self.assertEqual(len(core.q("SELECT id FROM jobs WHERE owner='user:alice'")),3)
            listing['pages'][1]['part']='Changed'
            self.assertEqual(self.alice.post(path,json=dict(command,pages=[4])).status_code,409)

    def test_fifteen_parts_only_selected_missing_confirmed_on_current_directory(self):
        first = self.part(1, status='queued')
        self.part(3, status='queued')
        directory = {'pages':[{'page':n,'part':f'P{n}','cid':100+n} for n in range(1,16)],'videos':15}
        path = f'/api/steward/parts/{first}'
        with patch.object(pipeline,'bili_view',return_value=directory):
            inventory = self.alice.get('/api/steward/parts',query_string={'job_id':first}).json
            self.assertEqual([r['id'] for r in inventory['items']], [first])
            report = self.alice.post(path,json={'action':'inspect'}).json
            self.assertEqual(len(report['missing']),13)
            confirm = dict(action='queue',pages=[2,15],preview=report['preview'])
            directory['pages'][1]['cid'] = 999
            self.assertEqual(self.alice.post(path,json=confirm).status_code,409)
            directory['pages'][1]['cid'] = 102
            self.part(2, status='queued')
            reply = self.alice.post(path,json=confirm).json
            self.assertEqual((reply['added'], reply['skipped']), (1,1))
            self.assertEqual(len(core.q("SELECT id FROM jobs WHERE owner='user:alice'")),4)

    def test_authorization_changes_during_provider_request(self):
        first = self.part(1, status='queued')
        path = f'/api/steward/parts/{first}'
        listing = {'pages':[{'page':n,'part':f'P{n}'} for n in range(1,3)]}
        with patch.object(pipeline,'bili_view',return_value=listing):
            report = self.alice.post(path,json={'action':'inspect'}).json
        def revoke(*args,**kwargs):
            core.q("INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)",('user:alice','[]',json.dumps([first])))
            return listing
        with patch.object(pipeline,'bili_view',side_effect=revoke), patch.object(pipeline,'add_job_ex') as submit:
            result = self.alice.post(path,json=dict(action='queue',pages=[2],preview=report['preview']))
            self.assertEqual(result.status_code,409)
            submit.assert_not_called()

    def test_offline_file_is_flagged_without_requesting_a_second_download(self):
        jid = self.part(1)
        with patch.object(pipeline,'bili_view',return_value={'pages':[{'page':1},{'page':2}]}):
            data = self.alice.post(f'/api/steward/parts/{jid}',json={'action':'inspect'}).json
            self.assertEqual(data['offline'],[1])
            self.assertEqual([m['page'] for m in data['missing']],[2])
            self.assertEqual(data['present'],0)

    def test_unconfirmed_and_hidden(self):
        jid = self.part(1)
        path = f'/api/steward/parts/{jid}'
        for result in (None, {}, {'pages':[{'page':1},{'page':3}]}, {'pages':[{'page':1}],'videos':15}):
            with patch.object(pipeline,'bili_view',return_value=result):
                self.assertEqual(self.alice.post(path,json={'action':'inspect'}).json['status'],'unknown')
        private = self.part(2)
        core.q("INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)", ('user:alice','[]',json.dumps([private])))
        with patch.object(pipeline,'bili_view') as api:
            self.assertEqual(self.alice.get('/api/steward/parts').json['items'],[])
            self.assertEqual(self.alice.post(path,json={'action':'inspect'}).status_code,404)
            api.assert_not_called()

    def test_next_never_uses_sort_position_or_skips_a_gap(self):
        first, third = self.episode(1), self.episode(3)
        self.episode(2, owner='user:bob')
        path = f'/api/series/{first}?next=1'
        result = self.alice.get(path)
        self.assertIsNone(result.json['item'])
        self.assertIn('缺少',result.json['reason'])
        second = self.episode(2)
        self.assertEqual(self.alice.get(path).json['item']['id'],second)
        core.q("UPDATE jobs SET status='queued' WHERE id=?", (second,))
        self.assertIsNone(self.alice.get(path).json['item'])
        core.q("UPDATE jobs SET status='done' WHERE id=?", (second,))
        self.episode(2)
        self.assertIsNone(self.alice.get(path).json['item'])
        self.assertIsNone(self.alice.get(f'/api/series/{third}?next=1').json['item'])

    def test_p_order_never_crosses_uploads(self):
        first = self.part(1)
        self.part(2, video='BV1otherfile')
        self.part(3)
        path = f'/api/series/{first}?next=1'
        self.assertIsNone(self.alice.get(path).json['item'])
        second = self.part(2)
        self.assertEqual(self.alice.get(path).json['item']['id'], second)


if __name__ == '__main__':
    main()

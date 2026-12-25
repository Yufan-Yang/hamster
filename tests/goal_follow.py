"""Saved follow/compare goals with a temporary DB and synthetic provider metadata."""
import json
import unittest
from unittest.mock import patch

import parts_and_next as fixtures
from flask import g
from shiguang import core, goal_follow, pipeline


class FollowCompareTests(unittest.TestCase):
    setUp = fixtures.PartsAndNext.setUp
    client = fixtures.PartsAndNext.client
    collection = fixtures.PartsAndNext.collection
    job = fixtures.PartsAndNext.job
    episode = fixtures.PartsAndNext.episode
    part = fixtures.PartsAndNext.part
    video = fixtures.PartsAndNext.video

    def run_goal(self, kind, items, config=None, memory=None):
        with core.app.test_request_context():
            g.admin, g.owner = False, 'user:alice'
            return goal_follow.run(kind, '只追正篇，跳过花絮', config or {}, memory or {}, items)

    def test_new_pages_require_confirmation_and_shrink_keeps_history(self):
        jid = self.part(1)
        path = self.path / 'source.mp4'
        path.write_bytes(b'nonempty')
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(path)]), jid))
        scope = [{'id': jid}]
        directory = [{'page': n, 'part': f'正篇 {n}'} for n in range(1, 16)]
        views = {self.video: {'ugc_season': {'sections': [{'episodes': [
            {'bvid': self.video}, {'bvid': 'BVabcdefgh12', 'title': '花絮'}]}]}}}
        with patch.object(core, 'MEDIA', self.path), patch.object(pipeline, '_views', views), \
                patch.object(pipeline, 'bili_view') as api, patch.object(pipeline, 'add_job_ex') as submit:
            api.return_value = {'pages': directory[:1]}
            one = self.run_goal('follow', scope)
            api.return_value = {'pages': directory}
            result = self.run_goal('follow', scope, memory=one['memory'])
            self.assertIn('1/15', result['summary'])
            self.assertTrue(result['rows'][0]['inspect_parts'])
            self.assertEqual([r['label'].split(' · ')[0] for r in result['rows'][1:-1]],
                             [f'P{n}' for n in range(2, 16)])
            self.assertIn('跳过', result['rows'][-1]['detail'])
            self.assertEqual(self.run_goal('follow', scope, memory=result['memory']), result)
            api.return_value = {'pages': directory[:2]}
            smaller = self.run_goal('follow', scope, memory=result['memory'])
            self.assertIn('待核实', smaller['summary'])
            self.assertEqual(smaller['memory'], result['memory'])
            api.return_value = {}
            self.assertIn('待核实', self.run_goal('follow', scope)['summary'])
            submit.assert_not_called()

    def test_hidden_sibling_prevents_inventory(self):
        first, second = self.part(1), self.part(2)
        core.q('INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)', ('user:alice', '[]', json.dumps([second])))
        with patch.object(pipeline, 'bili_view') as api:
            self.assertFalse(self.run_goal('follow', [{'id': first}])['rows'])
            api.assert_not_called()

    def test_reorder_and_pending_do_not_become_missing(self):
        first = self.part(1)
        self.part(2, status='queued')
        directory = [{'page': n, 'cid': n * 100} for n in range(1, 3)]
        with patch.object(pipeline, 'bili_view', return_value={'pages': directory}):
            result = self.run_goal('follow', [{'id': first}])
            self.assertFalse(any(row.get('inspect_parts') for row in result['rows']))
            directory[0]['cid'] = 300
            changed = self.run_goal('follow', [{'id': first}], memory=result['memory'])
            self.assertIn('待核实', changed['summary'])
            self.assertFalse(changed['rows'])

    def pair(self, a, b, shared, offset=0):
        items = []
        for index, duration in enumerate([a, b]):
            jid = self.episode(index + 1)
            items.append(dict(id=jid, part=0, duration=duration, title='相同标题'))
            for t in range(0, shared, 5):
                core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,?,'字幕',?)",
                       (jid, t + index * offset, f'Unique common synthetic line {t}'))
        return items

    def test_clip_offsets_percentages_feedback_and_changed_evidence(self):
        items = self.pair(75, 100, 75, offset=15)
        result = self.run_goal('compare', items)
        self.assertIn('100%', result['summary'])
        self.assertIn('75%', result['summary'])
        self.assertEqual([r['start'] for r in result['rows']], [0, 15])
        first = result['rows'][0]
        cfg = {'feedback': {first['key']: first['choices'][0]}}
        self.assertFalse(self.run_goal('compare', items, cfg)['rows'])
        core.q("DELETE FROM seg WHERE ref=? AND t>=65", (items[0]['id'],))
        self.assertTrue(self.run_goal('compare', items, cfg)['rows'])

    def test_identical_header_only_insufficient_and_cross_owner(self):
        items = self.pair(100, 100, 100)
        self.assertIn('高度重合', self.run_goal('compare', items)['summary'])
        core.q('DELETE FROM seg WHERE t>=25')
        self.assertIn('公共片头', self.run_goal('compare', items)['summary'])
        core.q('DELETE FROM seg')
        self.assertIn('证据不足', self.run_goal('compare', items)['summary'])
        items[1]['id'] = self.episode(4, owner='user:bob')
        self.assertIn('不可用', self.run_goal('compare', items)['summary'])

    def test_frames_match_in_sequence_not_by_title_or_static_background(self):
        import numpy as np
        items = self.pair(40, 40, 0)
        for item in items:
            for i, vec in enumerate(np.eye(8, dtype=np.float32)):
                core.q("INSERT INTO vec(kind,ref,part,t,src,v,model) VALUES('job',?,0,?,'画面',?,'fixture')",
                       (item['id'], i * 5, vec.tobytes()))
        self.assertIn('画面时间估算', self.run_goal('compare', items)['summary'])
        core.q('UPDATE vec SET v=?', (np.eye(8, dtype=np.float32)[0].tobytes(),))
        self.assertIn('证据不足', self.run_goal('compare', items)['summary'])


if __name__ == '__main__':
    unittest.main()

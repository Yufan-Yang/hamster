"""Goal creation must not erase another goal's history when its scope disappears."""
import json
import unittest
from unittest.mock import patch

import goals as fixtures
from shiguang import core, goals, llm, web


class Retention(unittest.TestCase):
    setUp = fixtures.Goals.setUp
    client = fixtures.Goals.client
    job = fixtures.Goals.job
    collection = fixtures.Goals.collection
    add = fixtures.Goals.add
    get = fixtures.Goals.get
    action = fixtures.Goals.action
    work = fixtures.Goals.work

    def record(self, key):
        row = core.q('SELECT * FROM agent_goals WHERE id=?', (key,), one=True)
        self.assertIsNotNone(row)
        return dict(row)

    def test_one_transferred_source_hides_whole_goal_and_preserves_feedback(self):
        first, moved = self.media
        key = self.add('proof', before='拾光', after='拾光课堂')
        match = self.work(key)['rows'][0]
        self.assertEqual(self.action(key, 'feedback', key=match['key'], choice='采用').status_code, 200)
        self.work(key)
        previous = self.record(key)
        self.assertTrue(json.loads(previous['memory'])['accepted'])
        core.q("UPDATE jobs SET owner='user:bob' WHERE id=?", (moved,))
        with patch.object(goals, 'MAX_GOALS', 1):
            self.add('course', ids=[first])
        self.assertEqual(self.record(key), previous)
        for client in (self.alice, self.bob, self.admin):
            self.assertNotIn(key, [r['id'] for r in client.get('/api/goals').json['goals']])
            response = client.post('/api/goals/' + key, json={'action': 'end', 'rev': previous['rev']})
            self.assertEqual(response.status_code, 404)
        core.q("UPDATE jobs SET owner='user:alice' WHERE id=?", (moved,))
        self.assertEqual(self.get(key)['result'], json.loads(previous['result']))
        self.assertEqual(self.record(key), previous)

    def test_missing_media_and_rejected_creation_keep_history_and_model_reservation(self):
        first, lost = self.media
        key = self.add('research', ids=[lost])
        with patch.object(llm, 'llm_json', return_value={'points': []}):
            self.work(key)
        previous = self.record(key)
        self.assertEqual(previous['calls'], 1)
        core.q('DELETE FROM jobs WHERE id=?', (lost,))
        with patch.object(goals, 'MAX_GOALS', 1):
            current = self.add('course', ids=[first])
            self.assertEqual(self.action(current, 'pause').status_code, 200)
            response = self.alice.post('/api/goals', json=dict(kind='review', goal='复习', ids=[first]))
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.record(key), previous)
        self.assertEqual(core.q('SELECT owner FROM goal_calls WHERE goal_id=?', (key,), one=True)['owner'],
                         'user:alice')
        self.assertEqual([r['id'] for r in self.alice.get('/api/goals').json['goals']], [current])

    def test_owned_private_goals_still_count_and_other_accounts_are_independent(self):
        first, hidden = self.media
        with patch.object(goals, 'MAX_GOALS', 1):
            key = self.add('course', ids=[hidden])
            web.privacy_set('user:alice', [], [hidden])
            self.assertFalse(self.alice.get('/api/goals').json['goals'])
            response = self.alice.post('/api/goals', json=dict(kind='review', goal='复习', ids=[first]))
            self.assertEqual(response.status_code, 409)
            self.assertNotIn(key, response.get_data(as_text=True))
            admin = dict(kind='health', goal='诊断', ids=[])
            self.assertEqual(self.admin.post('/api/goals', json=admin).status_code, 201)
            self.assertEqual(self.admin.post('/api/goals', json=admin).status_code, 409)

    def test_source_transferred_before_insert_cannot_create_an_orphan(self):
        original = goals.settings

        def transfer(body, kind):
            core.q("UPDATE jobs SET owner='user:bob' WHERE id=?", (self.media[1],))
            return original(body, kind)

        with patch.object(goals, 'settings', side_effect=transfer):
            response = self.alice.post('/api/goals', json=dict(kind='review', goal='复习', ids=self.media))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(core.q('SELECT 1 FROM agent_goals'))
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='goal_check'"))


if __name__ == '__main__':
    unittest.main()

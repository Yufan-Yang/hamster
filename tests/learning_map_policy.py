"""Classification policy dispatch must wait for evidence, deduplicate and protect owned notes."""
import json
import unittest
from unittest.mock import patch

from learning_map import LearningMapTests
from shiguang import board, core, learning_map, llm, media_workflows, steward


class AutomaticMapPolicy(unittest.TestCase):
    setUp = LearningMapTests.setUp
    client = LearningMapTests.client
    collection = LearningMapTests.collection
    job = LearningMapTests.job
    lesson = LearningMapTests.lesson

    def prepare(self, needed=True, with_text=True):
        subtitles = [(i * 5, f'第{i}项：通过对照实验分析原因、方法和边界条件。') for i in range(35)]
        jid = self.lesson('具体机制与操作课程', subtitle=subtitles if with_text else None)
        a = {'library': 'Videos', 'folder': 'Gaming', 'summary': '解释机制并提供可复用步骤',
             'learning_map_needed': needed, 'learning_map_confidence': 'high' if needed is not None else 'low',
             'learning_map_reason': '三个相互关联的方法和实验对照'}
        core.q('UPDATE jobs SET analysis=? WHERE id=?', (json.dumps(a), jid))
        core.kv_set(learning_map.AUTO_POLICY_PREFIX + 'user:alice', {'automatic': True})
        return jid

    def test_instructional_gaming_and_essential_profile_follow_same_policy(self):
        a = {'library': 'Videos', 'folder': 'Gaming', 'learning_map_needed': True,
             'learning_map_confidence': 'high', 'learning_map_reason': '具体教学'}
        self.assertTrue(media_workflows.propose(a)['semantic'])
        self.assertTrue(media_workflows.propose(a)['learning_map']['needed'])
        self.assertFalse(media_workflows.propose(a, 'essential')['learning_map']['needed'])
        self.assertFalse(media_workflows.propose(dict(a, library='Music'))['learning_map']['needed'])
        self.assertFalse(media_workflows.propose(dict(a, learning_map_needed=False))['learning_map']['needed'])

    def test_classification_retains_map_decision_and_requests_its_transcript(self):
        answer = dict.fromkeys(llm.CLASSIFY_FIELDS) | {
            'title': '操作和机制教学', 'library': 'Videos', 'folder': 'Gaming', 'brief': '通过实验讲解游戏机制。',
            'tags': ['游戏教学', '机制', '操作'], 'needs_transcript': False,
            'learning_map_needed': True, 'learning_map_confidence': 'high', 'learning_map_reason': '可复用的步骤和对照'}
        with patch.object(llm, 'LLM_API_KEY', 'test'), patch.object(llm, 'update'), \
                patch.object(llm, 'library_tags', return_value=[]), patch.object(llm, 'llm_json', return_value=answer):
            result = llm.classify(1, 'course.mp4', {}, {})
        self.assertTrue(result['learning_map_needed'])
        self.assertTrue(result['needs_transcript'])

    def test_automatic_setting_is_owned_and_can_be_disabled(self):
        self.assertFalse(learning_map.automatic_enabled(None))
        jid = self.prepare()
        core.kv_set(learning_map.AUTO_POLICY_PREFIX + 'user:alice', {'automatic': False})
        self.assertEqual(learning_map.schedule(jid)['state'], 'disabled')
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='learning_map'", one=True))

    def test_waits_for_real_subtitles_then_queues_once(self):
        jid = self.prepare(with_text=False)
        self.assertEqual(learning_map.schedule(jid)['state'], 'waiting_subtitles')
        for i in range(35):
            core.q("INSERT INTO seg(kind,ref,part,t,text,src) VALUES('job',?,0,?,?,'字幕')",
                   (jid, i * 5, f'有证据的知识点{i}，保留机制、对照、结论和适用边界。'))
        first = learning_map.schedule(jid)
        self.assertEqual(first['tasks'], learning_map.schedule(jid)['tasks'])
        row = core.q('SELECT * FROM tasks WHERE id=?', (first['tasks'][0],), one=True)
        payload = json.loads(row['payload'])
        self.assertTrue(payload['automatic'])
        self.assertEqual(payload['owner'], 'user:alice')
        self.assertEqual(row['target'], learning_map.map_target('user:alice', False, payload['sources']))

    def test_unknown_content_is_reviewed_before_generation(self):
        jid = self.prepare(needed=None)
        first = learning_map.schedule(jid)
        self.assertEqual(first['tasks'], learning_map.schedule(jid)['tasks'])
        task = board.claim_task('map-policy-review', ['learning_map_assess'])
        answer = {'needed': True, 'confidence': 'high', 'reason': '字幕有具体操作和实验对照'}
        with patch.object(learning_map.llm, 'llm_json', return_value=answer):
            result = learning_map.assess(task, lambda _: None)
        self.assertTrue(result['needed'])
        self.assertTrue(core.q("SELECT 1 FROM tasks WHERE kind='learning_map'", one=True))

    def test_owner_change_during_review_discards_result(self):
        jid = self.prepare(needed=None)
        learning_map.schedule(jid)
        task = board.claim_task('map-policy-review', ['learning_map_assess'])
        def changed(*args, **kwargs):
            core.q("UPDATE jobs SET owner='user:bob' WHERE id=?", (jid,))
            return {'needed': True, 'confidence': 'high', 'reason': '具体方法'}
        with patch.object(learning_map.llm, 'llm_json', side_effect=changed):
            self.assertTrue(learning_map.assess(task, lambda _: None)['discarded'])
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='learning_map'", one=True))

    def test_privacy_change_during_review_discards_result(self):
        jid = self.prepare(needed=None)
        learning_map.schedule(jid)
        task = board.claim_task('map-policy-review', ['learning_map_assess'])
        def changed(*args, **kwargs):
            web = __import__('shiguang.web', fromlist=['privacy_set'])
            web.privacy_set('user:alice', [], [jid])
            return {'needed': True, 'confidence': 'high', 'reason': '具体方法'}
        with patch.object(learning_map.llm, 'llm_json', side_effect=changed):
            self.assertTrue(learning_map.assess(task, lambda _: None)['discarded'])
        self.assertFalse(core.q("SELECT 1 FROM tasks WHERE kind='learning_map'", one=True))

    def test_existing_notes_are_not_overwritten(self):
        jid = self.prepare()
        tid = learning_map.schedule(jid)['tasks'][0]
        core.q("UPDATE tasks SET state='done',result=? WHERE id=?", (json.dumps({'branches': []}), tid))
        core.kv_set(f'learning-map-note:{tid}:node', '我的笔记')
        learning_map.schedule(jid)
        row = core.q('SELECT state,result FROM tasks WHERE id=?', (tid,), one=True)
        self.assertEqual(row['state'], 'done')
        self.assertEqual(json.loads(row['result']), {'branches': []})

    def test_disabling_profile_cancels_queued_automatic_map(self):
        jid = self.prepare()
        learning_map.schedule(jid)
        task = board.claim_task('map-policy-generate', ['learning_map'])
        core.kv_set(steward.POLICY_PREFIX + 'user:alice', {'profile': 'essential'})
        with patch.object(learning_map.llm, 'llm_json') as model:
            self.assertTrue(learning_map.generate(task, lambda _: None)['discarded'])
        model.assert_not_called()

    def test_automatic_empty_model_output_cannot_become_excerpt_map(self):
        jid = self.prepare()
        learning_map.schedule(jid)
        task = board.claim_task('map-policy-generate', ['learning_map'])
        with patch.object(learning_map.library, 'duration_of', return_value=180), \
                patch.object(learning_map.llm, 'llm_json', return_value={'branches': []}), \
                self.assertRaisesRegex(ValueError, '可核验知识点'):
            learning_map.generate(task, lambda _: None)


if __name__ == '__main__':
    unittest.main()

"""Exercise real Flask routes, isolated SQLite, scheduling, feedback, references and worker leases."""
import importlib.util
import json
from pathlib import Path
import logging
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('goal_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import board, core, goal_evidence, goals, library, llm, web


class Goals(unittest.TestCase):
    client = fixtures.HomeSearchTests.client
    job = fixtures.HomeSearchTests.job
    collection = fixtures.HomeSearchTests.collection

    def setUp(self):
        fixtures.HomeSearchTests.setUp(self)
        self.media = []
        for i in (2, 1):
            jid = self.job('user:alice', f'第一门课 第{i}讲')
            filename = self.path / f'example-{jid}.mp4'
            filename.write_bytes(b'fixture')
            core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(filename)]), jid))
            self.media.append(jid)
            core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,7,'字幕',?)",
                   (jid, f'第{i}讲的拾光系统有学习功能。'))
        duration = patch.object(library, 'duration_of', return_value=600)
        duration.start()
        self.addCleanup(duration.stop)
        self.worker = 'test-goals'
        logging.getLogger("shiguang.performance").setLevel(logging.ERROR)

    def add(self, kind, **kwargs):
        body = dict(ids=self.media, goal='每周三十分钟', kind=kind)
        response = self.alice.post('/api/goals', json={**body, **kwargs})
        self.assertEqual(response.status_code, 201, response.data)
        return response.json['id']

    def get(self, key):
        return next(t for t in self.alice.get('/api/goals').json['goals'] if t['id'] == key)

    def action(self, task_id, action, **extra):
        return self.alice.post('/api/goals/'+task_id, json=dict(action=action, rev=self.get(task_id)['rev'], **extra))

    def work(self, key):
        task = board.claim_task(self.worker, ['goal_check'])
        self.assertIsNotNone(task)
        self.assertEqual(task['payload']['goal_id'], key)
        board.run_claimed(task, self.worker)
        state = core.q('SELECT state,error FROM tasks WHERE id=?', (task['id'],), one=True)
        self.assertEqual(state['state'], 'done', state['error'])
        report = self.get(key)
        self.assertFalse(report['error'])
        return report['result']

    def test_schedule_feedback_and_versions(self):
        self.assertEqual(board.pi_worker('goals')[1], ['goal_check'])
        key = self.add('course')
        self.assertEqual(self.action(key, 'feedback', key='unknown', choice='bad').status_code, 400)
        old = self.get(key)
        goals.tick()
        result = self.work(key)
        self.assertEqual(result['rows'][0]['job'], self.media[1])
        self.assertFalse(self.get(key)['pending'])
        self.assertEqual(self.alice.post('/api/goals/'+key, json={'rev':old['rev'],'action':'end'}).status_code,409)
        self.assertEqual(self.action(key, 'budget', minutes=5).status_code,200)
        self.assertEqual(self.work(key)['rows'][0]['end'],300)
        self.action(key,'pause')
        core.q("UPDATE agent_goals SET due=0")
        goals.tick()
        self.assertIsNone(board.claim_task(self.worker, ['goal_check']))
        self.action(key,'resume')
        self.work(key)
        self.assertTrue(self.action(key,'end').json['ok'])
        self.assertFalse(self.alice.get('/api/goals').json['goals'])

    def test_visibility_and_cross_account(self):
        self.assertEqual(self.bob.get('/api/goals/media').json['items'], [])
        self.assertEqual(len(self.alice.get('/api/goals/media?q=第一门').json['items']),2)
        key = self.add('review')
        self.assertFalse(self.admin.get('/api/goals').json['goals'])
        self.assertEqual(self.bob.post('/api/goals/'+key, json=dict(action='refresh',rev=1)).status_code,404)
        web.privacy_set('user:alice', [], self.media)
        self.assertFalse(self.alice.get('/api/goals').json['goals'])
        self.assertFalse(self.alice.get('/api/goals/media').json['items'])
        with patch.object(goals, '_runner', side_effect=AssertionError()):
            task = board.claim_task(self.worker, ['goal_check'])
            board.run_claimed(task,self.worker)
        self.assertFalse(core.q('SELECT * FROM agent_goals WHERE active=1'))

    def test_feedback_overlay_undo_and_end(self):
        key = self.add('proof', before='拾光', after='拾光课堂')
        target = self.work(key)['rows'][0]
        self.assertEqual(self.action(key,'feedback',key=target['key'],choice=target['choices'][0]).status_code,200)
        row = self.work(key)['rows'][0]
        text = '1\n00:00:07,000 --> 00:00:09,000\n第2讲的拾光系统有学习功能。\n\n'
        with core.app.test_request_context():
            from flask import g
            g.owner, g.admin = 'user:alice',False
            self.assertIn('拾光课堂',goal_evidence.subtitles(text, self.media[0],0))
            self.assertEqual(text,goal_evidence.subtitles(text, self.media[1],0))
            g.owner = 'user:bob'
            self.assertEqual(text,goal_evidence.subtitles(text, self.media[0],0))
        self.action(key,'feedback',key=row['key'],choice=row['choices'][0])
        self.work(key)
        self.assertFalse(json.loads(core.q('SELECT memory FROM agent_goals',one=True)['memory'])['accepted'])

    def test_research_incremental_validates_source_and_usage(self):
        def answer(system, prompt, fields, *args, **kwargs):
            src = json.loads(prompt)['sources'][0]
            return {'points': [dict(claim='根据课堂内容。', quote=src['text'], id=src['id']),
                               dict(claim='伪造的结论',quote='无效的论据',id=src['id'])]}
        key = self.add('research',goal='拾光系统的学习功能')
        with patch.object(llm,'llm_json',side_effect=answer) as provider:
            result = self.work(key)
            self.assertEqual(len(result['rows']),1)
            self.assertEqual(result['rows'][0]['start'],7)
            self.action(key,'refresh')
            self.work(key)
            self.assertEqual(provider.call_count,1)
            self.assertEqual(self.get(key)['calls'],1)
            core.q("DELETE FROM seg WHERE ref=?", (result['rows'][0]['job'],))
            self.action(key, 'refresh')
            self.assertEqual(self.work(key)['rows'], [])

    def test_pause_during_model_and_duplicate_tick(self):
        key = self.add('research')
        def pause(*args, **kwargs):
            core.q('UPDATE agent_goals SET active=0,rev=rev+1 WHERE id=?',(key,))
            return {'points': []}
        with patch.object(llm, 'llm_json',side_effect=pause):
            self.assertEqual(self.work(key),{})
        self.assertFalse(self.get(key)['active'])
        self.action(key,'resume')
        goals.tick()
        with patch.object(llm,'llm_json',return_value={'points':[]}):
            self.work(key)
        self.assertIsNone(board.claim_task(self.worker,['goal_check']))

    def test_input_limits_and_privilege(self):
        for body in (None,{'ids':[True]}, {'ids':[1,1]}, {'ids':['1']}, {'ids':[]}, {'minutes':False}):
            result = self.alice.post('/api/goals',json=({**dict(kind='queue',ids=self.media,goal='g'), **body} if body else []))
            self.assertEqual(result.status_code,400)
        self.assertEqual(self.alice.post('/api/goals',json=dict(kind='follow',ids=self.media[:1],goal='追更')).status_code,400)
        self.assertEqual(self.alice.post('/api/goals',json=dict(kind='compare',ids=self.media[:1],goal='重合')).status_code,400)
        self.assertFalse(core.q('SELECT 1 FROM agent_goals'))


    def test_budget_survives_deletion_and_duplicate_tick(self):
        with patch.object(llm, 'llm_json', return_value={'points': []}) as provider:
            for turn in range(9):
                key = self.add('research')
                goals.tick()
                task = board.claim_task(self.worker, ['goal_check'])
                board.run_claimed(task, self.worker)
                report = self.get(key)
                self.assertEqual(bool(report['error']), turn == 8)
                self.action(key, 'end')
            self.assertEqual(provider.call_count, 8)

    def test_pause_stale_revision_and_recheck(self):
        key = self.add('review')
        self.action(key, 'pause')
        with patch.object(goals, '_runner') as run:
            self.work(key)
            run.assert_not_called()
        self.assertFalse(self.get(key)['active'])
        self.action(key, 'resume')
        def revoke(*args):
            web.privacy_set('user:alice', [], self.media)
            return dict(summary='hidden', rows=[])
        with patch.object(goals, '_runner', return_value=revoke):
            task = board.claim_task(self.worker, ['goal_check'])
            board.run_claimed(task, self.worker)
        record = core.q('SELECT * FROM agent_goals WHERE id=?', (key,), one=True)
        self.assertFalse(record['active'])
        self.assertNotIn('hidden',record['result'])

    def test_queue_choices_review_and_compare(self):
        key = self.add('queue',minutes=25)
        rows = self.work(key)['rows']
        self.assertEqual(len([r for r in rows if r.get('job')]),2)
        self.action(key, 'feedback',key=rows[0]['key'],choice=rows[0]['choices'][0])
        self.assertNotIn(rows[0]['job'], [r.get('job') for r in self.work(key)['rows']])
        key = self.add('compare')
        self.assertTrue(self.work(key)['summary'])
        core.q('INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES(?,?,0,120,600,0,1)',
               ('user:alice',self.media[0]))
        key = self.add('review')
        entries = {0:dict(t=7,cues=[(7,'拾光系统支持个人的课程学习目标和复习记录。')])}
        with patch.object(llm,'llm_json',return_value={'terms':[dict(source=0,term='课程学习')]}), \
                patch.object(goals._runner('review').__globals__['learning_map'],'subtitle_samples',return_value=list(entries.values())):
            question = self.work(key)['rows'][0]
            self.assertIn('____',question['label'])
            self.action(key,'feedback',key=question['key'],choice=question['choices'][0])
            self.assertIn('课程学习',self.work(key)['rows'][0]['label'])

    def test_follow_inventory_via_board(self):
        from shiguang import steward
        jid = self.media[0]
        core.q("UPDATE jobs SET key='bilibili:BVabcdefgh12:p1' WHERE id=?", (jid,))
        key = self.add('follow', ids=[jid])
        with patch.object(steward,'_part_directory',return_value=[(1,'正片',1),(2,'下一集',2)]), \
                patch.object(steward,'_part_report',return_value=dict(missing=[dict(page=2,name='下一集')],
                    pending=0,present=1,offline=[])):
            result = self.work(key)
            self.assertTrue(result['rows'][0]['inspect_parts'])
            self.assertEqual(result['rows'][0]['job'],jid)


if __name__ == '__main__':
    unittest.main()

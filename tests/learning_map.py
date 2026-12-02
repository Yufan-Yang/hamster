"""Video map coverage for references, saved notes, screenshots and live privacy."""
import json
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch

import crawl_home_search as fixtures
from shiguang import board, core, learning_map, web


class LearningMapTests(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def lesson(self, title, *, subtitle=None, owner='user:alice'):
        jid = self.job(owner, title)
        path = self.path / f'lesson-{jid}.mp4'
        path.write_bytes(b'video fixture')
        core.q('UPDATE jobs SET files=? WHERE id=?', (json.dumps([str(path)]), jid))
        if subtitle:
            for timestamp, line in subtitle:
                core.q("INSERT INTO seg(kind,ref,part,t,text,src) VALUES('job',?,0,?,?,'字幕')",
                       (jid, timestamp, line))
        return jid

    def finish(self, jid, raw, mode='video'):
        url = f'/api/learning-map/{jid}?mode={mode}'
        before = self.alice.get(url)
        self.assertEqual(before.json['state'], 'new', before.json)
        pending = self.alice.post(url).json
        self.assertEqual(pending['state'], 'queued', pending)
        self.assertEqual(self.alice.post(url).json['map_id'], pending['map_id'])
        claimed = board.claim_task('learning-test', [learning_map.KIND])
        with patch.object(learning_map.library, 'duration_of', return_value=120), \
                patch.object(learning_map.llm, 'llm_json', return_value=raw) as call:
            result = learning_map.generate(claimed, lambda _: None)
        self.assertTrue(board.complete_task(claimed['id'], 'learning-test', result, claim_token=claimed['claim_token']))
        response = self.alice.get(url)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        return response.json, call

    def test_collection_links_only_to_owned_evidence_and_saves_notes(self):
        first = self.lesson('基础课程1：变量', subtitle=[(5, '变量用来保存数据。')])
        second = self.lesson('基础课程2：函数', subtitle=[(57, '函数可以把重复逻辑封装起来。')])
        other = self.lesson('基础课程3：模块', owner='user:bob')
        raw = {'branches': [{'label': '复用', 'points': [
            {'evidence': '2', 'title': '函数封装', 'summary': '将重复逻辑提取为函数。', 'quote': '把重复逻辑封装起来', 't': 9999, 'job': other},
            {'evidence': 1, 'title': '伪造', 'summary': '无出处', 'quote': '这里没有这句字幕'},
            {'evidence': 99, 'title': '不存在', 'summary': '无出处', 'quote': '把重复逻辑封装起来'}]}]}
        got, model = self.finish(first, raw, 'series')
        self.assertEqual((got['source_count'], got['subtitle_count']), (2, 2))
        self.assertEqual(len(got['branches'][0]['points']), 1)
        point = got['branches'][0]['points'][0]
        self.assertEqual((point['job'], point['part'], point['t']), (second, 0, 57))
        self.assertNotIn('media_stamp', point)
        self.assertNotIn('模块', model.call_args.args[1])
        url = f"/api/learning-map/{got['map_id']}/node/{point['node']}"
        self.assertEqual(self.bob.get(url).status_code, 404)
        self.assertEqual(self.admin.put(url, json={'note':'other'}).status_code, 404)
        self.assertEqual(self.alice.get(url).json, {'job': second, 'part': 0, 't': 57})
        self.assertEqual(got['source_order'], [first, second])
        with patch.object(learning_map.library, 'media_info', return_value=[{'src': f'/play/{second}/0?t=fixture', 'subs': []}]):
            self.assertEqual(self.bob.get(url+'?play=1').status_code, 404)
            playable = self.alice.get(url+'?play=1')
            self.assertEqual((playable.json['media']['src'], playable.json['t']), (f'/play/{second}/0?t=fixture', 57))
        self.assertEqual(self.alice.put(url, json={'note':'我的理解'}).json['note'], '我的理解')
        self.assertEqual(self.alice.get(f'/api/learning-map/{first}?mode=series').json['branches'][0]['points'][0]['note'], '我的理解')
        with patch.object(learning_map.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'jpeg')):
            response = self.alice.get(url+'?frame=1')
            self.assertEqual((response.status_code, response.mimetype, response.data), (200, 'image/jpeg', b'jpeg'))
        core.q('INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)', ('user:alice','[]',json.dumps([second])))
        self.assertEqual(self.alice.get(url+'?frame=1').status_code, 404)
        self.assertEqual(self.alice.get(url+'?play=1').status_code, 404)
        self.assertEqual(self.alice.put(url, json={'note':'后来的改动'}).status_code, 404)
        self.assertNotIn('函数封装', self.alice.get(f'/api/learning-map/{first}?mode=series').get_data(as_text=True))

    def test_silent_video_has_frames_without_model(self):
        jid = self.lesson('无对白实况')
        body, model = self.finish(jid, {})
        model.assert_not_called()
        self.assertEqual(body['branches'][0]['label'], '画面时间线')
        self.assertEqual(len(body['branches'][0]['points']), 4)
        self.assertTrue(all(not p.get('text') and 0 <= p['t'] < 120 for p in body['branches'][0]['points']))
        self.assertEqual(self.alice.get(f'/api/learning-map/{jid}?part=bad').status_code, 400)

    def test_quote_timestamp_comes_from_its_cue_inside_a_sample(self):
        lines = [(3, '先理解题目要求。'), (21.5, '把同类数据放在同一个列表。')]
        cues = [{'id': 1, 't': 3, 'text': ' '.join(line for _, line in lines), 'cues': lines}]
        model = {'branches': [{'label': '组织数据', 'points': [
            {'evidence': 1, 'title': '列表归类', 'summary': '把同类数据归到一个列表中。', 'quote': lines[1][1]}]}]}
        result = learning_map.organize(model, cues)
        self.assertEqual(result[0]['points'][0]['t'], 21.5)

    def test_quote_in_adjacent_window_can_be_recovered_only_in_the_same_video(self):
        lines = ['先理解题目要求。', '把同类数据放在同一个列表。']
        cues = [dict(id=i+1, job=91, part=0, t=i*90, text=line, cues=[(i*90,line)]) for i,line in enumerate(lines)]
        answer = {'branches': [{'label': '组织数据', 'points': [
            {'evidence': 1, 'title': '列表归类', 'summary': '把同类数据归到一个列表中。', 'quote': lines[1]}]}]}
        self.assertEqual(learning_map.organize(answer, cues)[0]['points'][0]['t'], 90)
        cues[1]['job'] = 92
        self.assertEqual(learning_map.organize(answer, cues), [])

    def test_single_video_reads_all_cues_and_retains_example_and_limit(self):
        lines = [(i * 7, f'第{i}句。') for i in range(16)]
        jid = self.lesson('关于验收的课程', subtitle=lines)
        result, call = self.finish(jid, {'overview': '先定义验收条件，再检查结果。', 'branches': [
            {'label': '检验', 'points': [{'title': '先把完成条件写清楚', 'takeaway': '确认结果符合条件以后才算完成。',
                                       'summary': '交付前应按条件核对。', 'example': '用测试报告检查。',
                                       'boundary': '测试之外的问题仍可能存在。', 'evidence': 1, 'quote': '第10句。'}]},
        ]})
        prompt = json.loads(call.call_args.args[1])
        self.assertEqual(prompt['coverage'], '整段字幕')
        self.assertTrue(all(any(line in block['text'] for block in prompt['windows']) for _, line in lines))
        self.assertTrue(result['full_context'])
        self.assertEqual(result['overview'], '先定义验收条件，再检查结果。')
        self.assertEqual(result['branches'][0]['points'][0]['example'], '用测试报告检查。')
        self.assertEqual(result['branches'][0]['points'][0]['boundary'], '测试之外的问题仍可能存在。')

    def test_coverage_pass_adds_only_new_verified_points(self):
        evidence = [dict(id=i, job=1, part=0, t=at, text=line, cues=[(at,line)])
                    for i, at, line in [(1, 3, '先理解题目要求。'), (2, 18, '把同类数据放在同一个列表。')]]
        original = {'label': '方法', 'points': [dict(evidence[0], title='读懂要求', summary='先弄清题意。')]}
        supplement = {'branches': [{'label':'方法','points':[
            {'evidence':1,'title':'重复节点','summary':'休息片刻再读。','quote':'先理解题目要求。'},
            {'evidence':2,'title':'按类别整理','summary':'把同类数据归到一个列表。','quote':'把同类数据放在同一个列表。'},
            {'evidence':2,'title':'无证据','summary':'用颜色归类。','quote':'标上不同的颜色。'}]}]}
        groups = [original]
        with patch.object(learning_map.llm, 'llm_json', return_value=supplement):
            learning_map.fill_coverage(groups, evidence, [], {})
        self.assertEqual([p['title'] for p in groups[0]['points']], ['读懂要求', '按类别整理'])

    def test_private_unlock_expires_and_late_worker_access_is_rechecked(self):
        jid = self.lesson('私密视频')
        url = f'/api/learning-map/{jid}'
        self.alice.post(url)
        claimed = board.claim_task('learning-test', [learning_map.KIND])
        core.q('INSERT INTO privacy(owner,tags,ids) VALUES(?,?,?)', ('user:alice','[]',json.dumps([jid])))
        self.assertEqual(learning_map.generate(claimed, lambda _: None), {'discarded':True})
        self.assertEqual(self.alice.get(url).status_code, 404)
        with patch.dict(web.privacy_tokens, {'unlocked': {'owner':'user:alice','expires':time.time()+60,'reveal':True}}):
            self.assertEqual(self.alice.get(url, headers={'X-Privacy-Token':'unlocked'}).json['state'], 'new')
            web.privacy_tokens['unlocked']['expires'] = 0
            self.assertNotEqual(self.alice.get(url, headers={'X-Privacy-Token':'unlocked'}).status_code, 200)


if __name__ == '__main__':
    unittest.main()

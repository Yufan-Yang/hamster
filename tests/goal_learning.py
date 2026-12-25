"""Plans over synthetic media and a private temporary subtitle index; no model or player I/O."""
import unittest
from unittest.mock import patch

import crawl_home_search as fixtures
from shiguang import core, goal_learning, goals


def video(jid, title, duration=900, **attrs):
    return dict(dict(id=jid, title=title, part=0, duration=duration, done=False, position=0), **attrs)


class TestPlans(unittest.TestCase):
    def test_year_selection_order_gap_and_bounded_partial_lesson(self):
        items = [video(4, '李宏毅 2024 第四讲'), video(3, '李宏毅 2024 第二讲', 5200),
                 video(2, '李宏毅 2024 第一讲', 3000), video(1, '李宏毅 2023 第一讲')]
        pick = goal_learning.run('course', '每周两小时', {}, {}, items)['rows'][0]
        self.assertEqual(pick['choices'], ['2023', '2024'])
        config = dict(feedback={pick['key']: '2024'})
        result = goal_learning.run('course', '每周两小时', config, {}, items)
        first, second, missing = result['rows']
        self.assertEqual([first['job'], second['job']], [2, 3])
        self.assertEqual(first['end'] + second['end'], 7200)
        self.assertIn('缺少第 3', missing['label'])
        items[2]['done'] = True
        items[1]['position'] = 120
        later = goal_learning.run('course', '每周两小时', config, result['memory'], items)
        self.assertEqual(later['rows'][0]['start'], 120)
        self.assertEqual(later['rows'][0]['end'], second['end'])
        self.assertEqual(goal_learning.run('course', '每周两小时', config, later['memory'], items), later)
        with patch.object(goal_learning.weekly, 'week_start', return_value=result['memory']['period'] + 604800):
            next_week = goal_learning.run('course', '每周两小时', config, later['memory'], items)
        self.assertEqual(next_week['rows'][0]['end'], 5200)
        items[1]['done'] = True
        blocked = goal_learning.run('course', '每周两小时', config, later['memory'], items)
        self.assertIn('待核实', blocked['summary'])
        self.assertFalse(any('job' in row for row in blocked['rows']))

    def test_bilibili_parts_are_ordered_by_key_and_held_at_gaps(self):
        items = [video(1, '目录', key='bilibili:BV1234567890:p3'), video(2, '导论', key='bilibili:BV1234567890:p1')]
        result = goal_learning.run('course', '每天30分钟', {}, {}, items)['rows']
        self.assertEqual(result[0]['job'], 2)
        self.assertIn('缺少第 2', result[1]['label'])

    def test_duplicate_number_is_ambiguous_and_missing_duration_is_not_free(self):
        items = [video(1, '动画第一集'), video(2, '动画第一集'), video(3, '短片', 0)]
        result = goal_learning.run('course', '每周两小时', {}, {}, items)
        self.assertIn('多个版本', result['rows'][0]['label'])
        self.assertIn('时长', result['rows'][1]['detail'])
        self.assertFalse(any('job' in row for row in result['rows']))

    def test_queue_resumes_and_never_jumps_past_skipped_episodes(self):
        items = [video(1, '动画第二集', 200), video(2, '动画第一集', 600), video(3, '看过', done=True),
                 video(4, '两小时实况', 7200, position=6720), video(5, '散步', 900)]
        result = goal_learning.run('queue', '晚饭半小时', {}, {}, items)
        self.assertEqual([r['job'] for r in result['rows'] if 'job' in r], [4, 2, 1])
        key = result['rows'][1]['key']
        feedback = {key: '本轮跳过'}
        result = goal_learning.run('queue', '晚饭半小时', dict(feedback=feedback), result['memory'], items)
        self.assertEqual([r['job'] for r in result['rows'] if 'job' in r], [4, 5])
        feedback[result['rows'][1]['key']] = '优先看'
        result = goal_learning.run('queue', '一刻钟', dict(feedback=feedback, minutes=15), result['memory'], items)
        self.assertEqual([r['job'] for r in result['rows'] if 'job' in r], [5])
        items[4]['position'] = 480
        result = goal_learning.run('queue', '一刻钟', dict(feedback=feedback, minutes=15), result['memory'], items)
        self.assertEqual(result['rows'][0]['start'], 480)
        self.assertIn('07:00', result['summary'])

    def test_queue_preferences_are_bounded_cached_and_cannot_break_order(self):
        items = [video(1, '课程第一讲', 1100), video(2, '课程第二讲', 30), video(3, '趣味动画', 840)]
        with patch.object(goals, 'model', return_value={'order': [999, 3, 2, True, 3]}) as model:
            result = goal_learning.run('queue', '晚饭看半小时轻松的', {}, {}, items)
            self.assertEqual(result['rows'][0]['job'], 3)
            self.assertEqual(result['memory']['preferences']['order'], [3, 2])
            feedback = {result['rows'][-1]['key']: '10 分钟'}
            changed = goal_learning.run('queue', '晚饭看半小时轻松的', dict(feedback=feedback), result['memory'], items)
            self.assertEqual(changed['summary'].split('，')[0], '本轮安排 0 段')
            self.assertFalse(any('job' in row for row in changed['rows']))
            model.assert_called_once()


class TestQuiz(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection
    job = fixtures.HomeSearchTests.job

    def source(self):
        jid = self.job('user:alice', '机器学习')
        for at, line in [(10, '过拟合指模型过度适应训练数据的现象。'), (160, '未看内容务必不传给模型。')]:
            core.q("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,1,?,'字幕',?)", (jid, at, line))
        return video(jid, '机器学习', part=1, position=95)

    def test_evidence_model_validation_retries_and_feedback(self):
        item = self.source()
        answer = dict(terms=[dict(source=0, term='过拟合'), dict(source=123, term='外部'), dict(source=0, term='捏造')])
        config = dict(feedback={})
        memory = {}

        def quiz(choice=None):
            nonlocal memory
            if choice:
                config['feedback'][row['key']] = choice
            result = goal_learning.run('review', '复习机器学习', config, memory, [item])
            memory = result['memory']
            return result

        with patch.object(goals, 'model', return_value=answer) as call:
            result = quiz()
            self.assertNotIn('未看内容', str(call.call_args))
            self.assertEqual(len(result['rows']), 2)
            row, clear = result['rows']
            self.assertIn('____', row['label'])
            self.assertNotIn('过拟合', row['label'])
            row = quiz('查看答案')['rows'][0]
            self.assertEqual((row['job'], row['part'], row['start']), (item['id'], 1, 10))
            wrong = quiz('答错')
            self.assertIn('已作答 1', wrong['summary'])
            self.assertEqual(quiz(), wrong)
            changed = quiz('改为答对')
            self.assertIn('答对', changed['rows'][0]['label'])
            row = changed['rows'][0]
            row = quiz('撤销')['rows'][0]
            self.assertIn('____', row['label'])
            self.assertIn('已作答 0', quiz('跳过')['summary'])
            row = clear
            self.assertFalse(quiz('清空记录')['memory']['cards'])
            row = quiz()['rows'][0]
            call.assert_called_once()
            self.assertIn('已作答 0', quiz('重新出题')['summary'])
            self.assertEqual(call.call_count, 2)

    def test_no_invented_or_unwatched_quiz(self):
        item = self.source()
        with patch.object(goals, 'model', return_value={'terms': [{'source': 0, 'term': '未看内容'}]}) as model:
            initial = goal_learning.run('review', '复习', {}, {}, [item])
            self.assertEqual(initial['rows'][0]['choices'], ['重新出题'])
            self.assertFalse(initial['memory']['cards'])
            self.assertEqual(goal_learning.run('review', '复习', {}, initial['memory'], [item]), initial)
            item['position'] = 0
            self.assertFalse(goal_learning.run('review', '复习', {}, {}, [item])['rows'])
            model.assert_called_once()

    def test_review_due_date_and_replaced_subtitles(self):
        item = self.source()
        with patch.object(goals, 'model', return_value=dict(terms=[dict(source=0, term='过拟合')])) as call:
            initial = goal_learning.run('review', '复习', {}, {}, [item])
            key = initial['rows'][0]['key']
            config = dict(feedback={key: '答错'})
            wrong = goal_learning.run('review', '复习', config, initial['memory'], [item])
            with patch.object(goal_learning.weekly, 'day_str', return_value='2099-01-01'):
                due = goal_learning.run('review', '复习', config, wrong['memory'], [item])
            self.assertNotEqual(key, due['rows'][0]['key'])
            self.assertIn('____', due['rows'][0]['label'])
            core.q("DELETE FROM seg WHERE kind='job' AND ref=?", (item['id'],))
            empty = goal_learning.run('review', '复习', config, due['memory'], [item])
            self.assertFalse(empty['rows'])
            self.assertFalse(empty['memory']['cards'])
            call.assert_called_once()


if __name__ == '__main__':
    unittest.main()

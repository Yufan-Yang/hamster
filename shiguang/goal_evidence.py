"""Evidence belongs to a selected source and timestamp, never to a generated URL."""
from hashlib import sha256
import json
import re

from flask import g

from .core import q


def _key(*values):
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()[:24]


def _lines(item, term=None):
    # Window across the entire recording, keeping returned text bounded.
    clauses = " AND instr(text,?)" if term else ""
    args = [item['ref'], item['part']]
    if term:
        args.append(term)
    return q("""SELECT t,substr(text,1,600) text FROM seg
                WHERE kind='job' AND ref=? AND part=? AND src='字幕' AND t>=0 AND length(trim(text))>0"""
             + clauses + ' ORDER BY t,id LIMIT 20000', args)


def _link(item, line):
    return dict(job=item['id'], part=item['part'], start=line['t'])


def _proof(config, items):
    old, new = config['before'], config['after']
    accepted, rows = {}, []
    count = 0
    for item in items:
        if len(rows) >= 100:
            break
        for line in _lines(item, old):
            if old not in line['text']:
                continue
            key = _key(item['id'], item['part'], line['t'], line['text'], old, new)
            action = config['feedback'].get(key)
            if action == '采用':
                accepted[key] = dict(**_link(item, line), original=line['text'],
                                     corrected=line['text'].replace(old, new))
            if len(rows) >= 100:
                break
            count += 1
            rows.append(dict(label=line['text'].replace(old, new),
                             detail=f"{action or '待确认'} · {item['title']} · 原文 {line['text']}",
                             key=key, choices=['撤销'] if action == '采用' else ['采用', '保留原文'],
                             **_link(item, line)))
    return dict(summary=f'找到 {count} 处候选，采用 {len(accepted)} 处。仅覆盖当前账号播放时的首轨字幕，原文件保留。'
                + (' 本轮最多显示 100 条。' if count == 100 else ''),
                rows=rows, memory={'accepted': accepted})


def subtitles(text, jid, part):
    """Apply exact approved cues at response time, scoped to a signed-in owner's own playback."""
    if not getattr(g, 'owner', None) or getattr(g, 'shortcut', False):
        return text
    plans = q("""SELECT memory,ids FROM agent_goals WHERE owner=? AND kind='proof'
                 AND ? IN (SELECT value FROM json_each(ids)) ORDER BY checked""", (g.owner, jid))
    if not plans:
        return text
    from . import web
    if jid in web.privacy_job_ids() or not q("SELECT id FROM jobs WHERE id=? AND owner=? AND status='done'",
                                             (jid, g.owner), one=True):
        return text
    replacements = {}
    for plan in plans:
        from . import goals
        if not goals._visible(json.loads(plan['ids']), 'proof'):
            continue
        for change in json.loads(plan['memory']).get('accepted', {}).values():
            if change['job'] == jid and change['part'] == part:
                replacements[round(change['start'], 3), change['original']] = change['corrected']

    def cue(match):
        hour, minute, second, ms, content = match.groups()
        t = int(hour or 0) * 3600 + int(minute) * 60 + int(second) + float('0.' + ms)
        original = re.sub('<[^>]*>', '', content).strip()
        replacement = replacements.get((round(t, 3), original))
        if not replacement:
            return match[0]
        return match[0][:-len(content)] + replacement.replace('&', '&amp;').replace('<', '&lt;')

    return re.sub(r'^(?:(\d+):)?(\d\d):(\d\d)[.,](\d+)\s*-->[^\n]*\n(.+?)(?=\n\n|\Z)',
                  cue, text.replace('\r', ''), flags=re.M | re.S)


def _sample(goal, items):
    terms = {word.casefold() for word in re.findall(r'[a-zA-Z0-9]{3,}|[\u4e00-\u9fff]{2,}', goal)}
    for word in tuple(terms):
        if re.fullmatch('[一-鿿]+', word):
            terms.update(word[i:i+2] for i in range(len(word)-1))
    excerpts = {}
    for item in items:
        lines = _lines(item)
        if not lines:
            continue
        def score(i):
            text = lines[i]['text'].casefold()
            return sum(len(term) for term in terms if term in text)

        used = []
        for index in sorted(range(len(lines)), key=score, reverse=True):
            t = lines[index]['t']
            if any(abs(t-other) < 25 for other in used):
                continue
            cues = [(r['t'], r['text']) for r in lines[index:index+6] if r['t'] < t+30]
            fragment = ' '.join(r[1] for r in cues)[:360]
            key = _key(item['id'], item['part'], t, fragment)
            excerpts[key] = dict(title=item['title'][:100], quote=fragment, cues=cues, **_link(item, lines[index]))
            used.append(t)
            if len(used) >= max(1, 32 // len(items)):
                break
    return excerpts


def _research(goal, config, memory, items):
    from .goals import model
    excerpts = _sample(goal, items)
    if not excerpts:
        return dict(summary='还没有可引用的字幕。生成字幕后将自动复查。', rows=[], memory={})
    dismissed = config['feedback']
    previous = [p for p in memory.get('points', []) if all(k in excerpts for k in p['refs'])]
    fresh = [k for k in excerpts if k not in memory.get('seen', [])]
    points = list(previous)
    if fresh:
        raw = model('围绕用户的问题整理中文研究笔记。已有观点只用来去重。'
                    '只提取新材料中有直接依据的观点和反例，保留前提。'
                    '每条写一句结论，引用材料的 id 和逐字短引。材料无关则返回空数组。',
                    dict(question=goal, existing=[p['claim'] for p in previous],
                         sources=[dict(id=k, title=excerpts[k]['title'], text=excerpts[k]['quote']) for k in fresh]),
                    {'points': [{'claim': '短结论', 'id': '来源编号', 'quote': '逐字引用'}]}, 'goal-research')
        if not isinstance(raw.get('points'), list):
            raise ValueError('无有效研究结果')
        for point in raw['points'][:12]:
            if not isinstance(point, dict):
                continue
            key, claim, quote = (point.get(f) for f in ('id', 'claim', 'quote'))
            if (not all(isinstance(t, str) and t.strip() for t in (key, claim, quote))
                    or key not in fresh or not 5 <= len(quote) <= 300 or quote not in excerpts[key]['quote']):
                continue
            if any(p['claim'] == claim or p['quote'] == quote for p in points):
                continue
            points.append(dict(claim=claim[:300], quote=quote, refs=[key]))
    points = points[:48]
    rows = []
    for point in points:
        key = point['refs'][0]
        src = excerpts[key]
        if dismissed.get(key) == '排除这条证据':
            continue
        offset = src['quote'].index(point['quote'])
        start = src['start']
        for at, text in src['cues']:
            if offset < len(text):
                start = at
                break
            offset -= len(text) + 1
        rows.append(dict(label=point['claim'], detail=f"{src['title']} · 「{point['quote']}」",
                         key=key, choices=['排除这条证据'], job=src['job'], part=src['part'], start=start))
    return dict(summary=f'目前有 {len(rows)} 条可回看的观点，来自 {len(items)} 个选定片段或视频。'
                if rows else '选定字幕里尚未找到可核实的观点。',
                rows=rows, memory=dict(points=points, seen=list(excerpts)))


def run(kind, goal, config, memory, items):
    if kind == 'proof':
        return _proof(config, items)
    return _research(goal, config, memory, items)

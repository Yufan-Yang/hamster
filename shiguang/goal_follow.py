"""Read-only episode tracking and time-aligned version evidence for saved goals."""
import hashlib
import math
import re
import statistics

from flask import g

from . import core, pipeline, steward, web


def _result(summary, rows=(), **memory):
    return dict(summary=summary, rows=list(rows), memory=memory)


def _exclude(title, goal):
    terms = set(re.findall('花絮|预告|重发|混剪|精华|剪辑|番外', title))
    for term in sorted(terms):
        if re.search(r'只(?:看|追|要|收)(?:正篇|正片)|(?:跳过|不要|排除|略过|过滤|忽略)[^，。；]{0,15}' + term
                     + '|' + term + r'[^，。；]{0,12}(?:跳过|不要|忽略|排除)', goal):
            return term
    return ''


def _owned_uploads():
    """A hidden upload is still owned. Never infer ownership from another library."""
    rows = core.q("""SELECT key FROM jobs WHERE owner=? AND key GLOB 'bilibili:BV*:p[0-9]*'
                     AND status NOT IN ('deleted','cancelled')""", (g.owner,))
    return {match[2] for row in rows if (match := pipeline.PART_KEY.fullmatch(row['key']))}


def visible_report(result):
    """An upload may have joined the library since the last scheduled check."""
    if not result.get('rows'):
        return result
    owned = _owned_uploads()
    rows = []
    for row in result['rows']:
        vid = row.get('related_bvid')
        if not vid:  # Reports saved before the structured reference was added.
            match = re.search(r' · (BV[0-9A-Za-z]{10})$', row.get('detail', ''))
            vid = match[1] if match else None
        if vid not in owned:
            rows.append(row)
    return {**result, 'rows': rows}


def _related(vid, goal):
    """Use only episodes explicitly linked in this upload's collection metadata."""
    view = pipeline._views.get(vid)
    season = view.get('ugc_season') if isinstance(view, dict) else None
    if not isinstance(season, dict):
        return []
    entries = {}
    sections = season.get('sections')
    for section in sections[:50] if isinstance(sections, list) else ():
        episodes = section.get('episodes') if isinstance(section, dict) else None
        for ep in episodes[:500] if isinstance(episodes, list) else ():
            if not isinstance(ep, dict):
                continue
            key = str(ep.get('bvid') or '')
            if re.fullmatch(r'BV[0-9A-Za-z]{10}', key):
                entries[key] = str(ep.get('title') or key)[:100]
    if vid not in entries:
        return []
    owned = _owned_uploads()
    candidates = []
    for key, name in entries.items():
        if key == vid or key in owned:
            continue
        skip = _exclude(name, goal)
        reason = f'标题含「{skip}」，建议跳过' if skip else '同一合集的独立投稿，归属待确认'
        candidates.append(dict(label=name, detail=f'{reason} · {key}', related_bvid=key))
        if len(candidates) == 10:
            break
    return candidates


def _directory_id(directory):
    """The page number is not stable if an uploader reorders the same submission."""
    identities = [str(cid) for _, _, cid in directory]
    if not all(cid.isdecimal() for cid in identities):
        return None
    return hashlib.sha256(','.join(identities).encode()).hexdigest()


def _follow(goal, memory, items):
    if web.revealed():
        return _result('请退出隐私视图后重新核对分 P。')
    selections = {item['id'] for item in items}
    if len(selections) != 1:
        return _result('请只选择一条 B 站投稿作为追更来源。')
    target = selections.pop()
    source = core.q("SELECT key FROM jobs WHERE owner=? AND id=? AND status='done'",
                    (g.owner, target), one=True)
    match = pipeline.PART_KEY.fullmatch(source['key'] or '') if source else None
    if not match:
        return _result('请选择同一条 B 站投稿中的视频，按 BV 或 av 编号追踪分 P。')
    vid = match[2]
    if len(vid) > 32 or not any(r['id'] == target for r in steward._part_groups(vid).get(vid, [])):
        return _result('所选视频已不可用，请重新选择。')
    _, args = steward._visible()
    directory = steward._part_directory(vid)
    current = steward._part_groups(vid).get(vid, [])
    if not any(r['id'] == target for r in current) or not steward._visibility_unchanged(args, [r['id'] for r in current]):
        return _result('所选视频已不可用，请重新选择。')
    if not directory:
        return _result('待核实 · 原站没有返回完整目录，保留上次记录。', **memory)
    total = len(directory)
    previous = memory.get('count', 0) if memory.get('source') == vid else 0
    if previous > total or any(int(pipeline.PART_KEY.fullmatch(r['key'])[3]) > total for r in current):
        return _result(f'待核实 · 原站目录缩至 {total} P，已保留本地内容。', **memory)
    if previous and memory.get('identity') and memory['identity'] != _directory_id(directory[:previous]):
        return _result('待核实 · 原站既有分 P 的内容编号变化，请先对照本地顺序。', **memory)
    report = steward._part_report(current, directory)
    missing = report['missing']
    rows = []
    if missing:
        rows.append(dict(label=f'{vid} · 缺 {len(missing)} P', job=target, inspect_parts=True,
                         detail='打开原站目录后勾选确认，每次最多 50 P。'))
    for part in missing[:25]:
        name = part['name']
        skip = _exclude(name, goal)
        reason = f'标题含「{skip}」，建议跳过' if skip else '同一投稿，等待确认'
        rows.append(dict(label=f"P{part['page']} · {name or '未命名'}", detail=reason))
    if len(missing) > 25:
        rows.append(dict(label=f'另有 {len(missing)-25} 个分 P', detail='在分 P 检查里查看完整目录。'))
    if report['offline']:
        rows.append(dict(label='文件暂不可读', detail='请检查存储，保留原任务。'))
    rows.extend(_related(vid, goal))
    summary = (f"{vid} · 已读到文件 {report['present']}/{total}，排队或处理中 {report['pending']}，"
               f"离线 {len(report['offline'])}，缺 {len(missing)}。")
    return _result(summary, rows, source=vid, count=total, identity=_directory_id(directory))


def _subtitles(ref, part):
    lines = core.q("SELECT t,substr(text,1,500) line FROM seg WHERE kind='job' AND ref=? AND part=? "
                   "AND src='字幕' AND t>=0 ORDER BY t,id LIMIT 10000", (ref, part))
    return [(r['t'], re.sub(r'[\W_]+', '', r['line'].casefold())) for r in lines if r['line']]


def _anchors(lines):
    # Ignore repeated catchphrases and short cues. Adjacent cues help with short lines.
    anchors = {}
    for index, (t, line) in enumerate(lines):
        if len(line) < 10 and index + 1 < len(lines) and lines[index + 1][0] - t < 5:
            line += lines[index + 1][1]
        if len(line) >= 10:
            anchors[line] = t if line not in anchors else None
    return {key: t for key, t in anchors.items() if t is not None}


def _frames(ref, part):
    return core.q("SELECT t,v,model FROM vec WHERE kind='job' AND ref=? AND part=? AND src='画面' "
                  "AND t>=0 ORDER BY t LIMIT 1200", (ref, part))


def _frame_matches(left, right):
    """Require distinct, reciprocal matches rather than counting a static shot repeatedly."""
    if min(len(left), len(right)) < 5:
        return []
    import numpy as np
    widths = {(r['model'], len(r['v'] or b'')) for r in left + right}
    if len(widths) != 1 or not left[0]['v'] or len(left[0]['v']) % 4:
        return []

    def matrix(rows):
        data = np.frombuffer(b''.join(r['v'] for r in rows), np.float32).reshape(len(rows), -1)
        return data / np.maximum(1e-8, np.linalg.norm(data, axis=1, keepdims=True))

    scores = matrix(left) @ matrix(right).T
    best = scores.argmax(axis=0)
    return [(left[i]['t'], right[j]['t']) for i, j in enumerate(scores.argmax(axis=1))
            if best[j] == i and scores[i, j] >= .98]


def _regions(pairs, duration_a, duration_b):
    """Ordered runs with a consistent time offset. Never extrapolate over long gaps."""
    runs = []
    for a, b in sorted(pairs):
        if not (0 <= a < duration_a and 0 <= b < duration_b):
            continue
        if runs:
            x, y = runs[-1][-1]
            if a == x or b == y:
                continue
            if 0 < a - x <= 12 and 0 < b - y <= 12 and abs(a - b - x + y) <= 1.5:
                runs[-1].append((a, b))
                continue
        runs.append([(a, b)])
    spans = []
    for run in runs:
        if len(run) < 5:
            continue
        a, b = run[0]
        x, y = run[-1]
        if min(x-a, y-b) < 10:
            continue
        step = min(6, statistics.median(j[0]-i[0] for i, j in zip(run, run[1:])))
        spans.append((a, b, min(x + step, duration_a), min(y + step, duration_b), len(run)))
    return spans


def _coverage(spans, index, duration):
    end = seconds = 0
    for span in sorted(spans, key=lambda x: x[index]):
        seconds += max(0, span[index+2] - max(end, span[index]))
        end = max(end, span[index+2])
    return seconds / duration


def _clock(seconds):
    return f'{int(seconds)//60}:{int(seconds)%60:02d}'


def _compare(config, items):
    if len(items) != 2:
        return _result('请选两条视频或两个分集进行对照。')
    sources = []
    for item in items:
        row = core.q("SELECT COALESCE(ref,id) ref FROM jobs WHERE id=? AND owner=? AND status='done'",
                     (item['id'], g.owner), one=True)
        if not row or item['id'] in web.hidden_ids():
            return _result('视频已不可用，请重新选择。')
        sources.append((row['ref'], item['part']))
    durs = [float(item.get('duration') or 0) for item in items]
    if not all(math.isfinite(d) and d > 0 for d in durs):
        return _result('缺少有效时长，暂时无法估算重合范围。')
    left, right = [_anchors(_subtitles(*source)) for source in sources]
    matches = [(t, right[key]) for key, t in left.items() if key in right]
    spans = _regions(matches, *durs)
    method = '字幕'
    if not spans:
        matches = _frame_matches(*[_frames(*source) for source in sources])
        spans = _regions(matches, *durs)
        method = '画面'
    if not spans:
        return _result('证据不足 · 未找到至少 5 个连续、时间对齐的字幕或画面锚点。')
    coverage = [_coverage(spans, i, duration) for i, duration in enumerate(durs)]
    if max(coverage) < .6:
        finding = '局部重合，可能只有公共片头' if all(max(a, b) < 5 for a, b, *_ in spans) else '局部重合'
    elif min(coverage) >= .9:
        finding = '高度重合，可能为同一版本'
    else:
        finding = '疑似节选或有删改'
    revision = hashlib.sha256(repr((sources, durs, method, spans)).encode()).hexdigest()[:20]
    dismiss = '忽略这次匹配'
    if config.get('feedback', {}).get(revision) == dismiss:
        return _result('已忽略这次匹配，证据变化后重新核查。')
    summary = f'{finding} · 按{method}时间估算，甲约 {coverage[0]:.0%}，乙约 {coverage[1]:.0%}。'
    rows = []
    for number, span in enumerate(sorted(spans, key=lambda s: s[2] - s[0], reverse=True)[:3], 1):
        for i, item in enumerate(items):
            rows.append(dict(label=f"{number} · {'甲乙'[i]} {_clock(span[i])}–{_clock(span[i+2])}",
                             detail=f"{item['title']} · {span[4]} 处{method}对齐",
                             job=item['id'], part=item['part'], start=span[i]))
    rows[0].update(key=revision, choices=[dismiss])
    return _result(summary, rows, revision=revision)


def run(kind, goal, config, memory, items):
    if kind == 'follow':
        return _follow(goal, memory, items)
    if kind == 'compare':
        return _compare(config, items)
    raise ValueError('无法识别的追更或版本对照任务')

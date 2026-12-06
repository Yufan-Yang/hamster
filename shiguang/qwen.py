"""Small, evidence-checked local fallback. Long inputs keep the existing route."""
import json
import os
import re
import time

from .core import q


def ready():
    return os.environ.get('QWEN4_ENABLED', '0') == '1' and any(
        'llm_qwen4' in json.loads(r['caps']) and not r['paused']
        for r in q('SELECT caps,paused FROM workers WHERE seen>?', (time.time() - 90,)))


def anchors(source):
    source = source.split('\n\nTASK:', 1)[0]
    matches = list(re.finditer(r'^\[(\d+):(\d{2}):(\d{2})\]\s*', source, re.M))
    return {int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]):
            source[m.end():matches[i + 1].start() if i + 1 < len(matches) else len(source)]
            for i, m in enumerate(matches)}


def grounded(out, source, fields):
    """Accept only copied evidence and exact, program-normalized source anchors."""
    if not isinstance(out, dict) or set(out) != set(fields):
        return False
    spans = anchors(source)
    if not spans:
        return False
    text = ' '.join(spans.values())
    if 'summary' in out:
        summary = out['summary']
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 600:
            return False
        # Several copied passages may be joined only with newlines, without model-written connective claims.
        if any(not any(line.strip() in s for s in spans.values()) for line in summary.splitlines() if line.strip()):
            return False
    for key in ('key_points', 'tags'):
        if key in out and (not isinstance(out[key], list) or not 1 <= len(out[key]) <= 6 or any(
                not isinstance(x, str) or not x.strip() or len(x) > 180 or x not in text for x in out[key])):
            return False
    chapters = out.get('chapters')
    if not isinstance(chapters, list) or not 1 <= len(chapters) <= 12:
        return False
    times = []
    for c in chapters:
        if not isinstance(c, dict) or type(c.get('t')) not in (int, float) or c['t'] not in spans:
            return False
        if not isinstance(c.get('title'), str) or not c['title'].strip() or len(c['title']) > 40:
            return False
        if c['title'] not in spans[c['t']]:
            return False
        times.append(c['t'])
    if times != sorted(set(times)):
        return False
    points = out.get('point_times' if 'point_times' in fields else 'points')
    if not isinstance(points, list) or any(t is not None and (type(t) not in (int, float) or t not in spans)
                                           for t in points):
        return False
    if 'key_points' in out and (len(points) != len(out['key_points']) or any(
            t is not None and out['key_points'][i] not in spans[t] for i, t in enumerate(points))):
        return False
    if 'points' in fields:
        section = source.rsplit('\nKEY POINTS:\n', 1)
        requested = [re.sub(r'^\d+\.\s*', '', line).strip() for line in section[1].splitlines() if line.strip()] \
            if len(section) == 2 else []
        if len(points) != len(requested) or any(
                t is not None and requested[i] not in spans[t] for i, t in enumerate(points)):
            return False
    return True


def normalize(out, source):
    """Resolve timestamps from exact quotes; never trust model arithmetic or array cardinality."""
    if not isinstance(out, dict):
        return out
    spans = anchors(source)

    def locate(quote):
        hits = [t for t, text in spans.items() if isinstance(quote, str) and quote.strip() and quote in text]
        return hits[0] if len(hits) == 1 else None

    chapters = out.get('chapters')
    if not isinstance(chapters, list):
        return out
    resolved = {}
    for c in chapters:
        if not isinstance(c, dict) or (t := locate(c.get('title'))) is None:
            return None  # Never use a model-selected timestamp for ambiguous/missing evidence.
        resolved.setdefault(t, {'t': t, 'title': c['title']})
    result = {**out, 'chapters': [resolved[t] for t in sorted(resolved)]}
    if 'key_points' in out and isinstance(out['key_points'], list):
        result['point_times'] = [locate(point) for point in out['key_points']]
    elif 'points' in out:
        section = source.rsplit('\nKEY POINTS:\n', 1)
        requested = [re.sub(r'^\d+\.\s*', '', line).strip() for line in section[1].splitlines() if line.strip()] \
            if len(section) == 2 else []
        result['points'] = [locate(point) for point in requested]
    return result


def attempt(system, user, fields, purpose, job_id, usage, validate):
    if purpose not in ('summarize', 'chapters') or not ready() or len((system + user).encode()) > 6500:
        return None
    spans = anchors(user)
    if not spans:
        return None
    from .llm import mac_json
    instruction = ('\nLOCAL EXTRACTIVE MODE: Copy summary as verbatim passages from the subtitle blocks, separated only by newlines. '
                   'Copy every key point, tag and chapter title verbatim from its source block; never paraphrase. '
                   'For all times, copy a seconds value from TIME_ANCHORS, never calculate. '
                   'A point time must identify the block containing that exact point. Use null if unknown. '
                   'Keep the summary under 100 characters, each key point under 36 characters and each title '
                   'under 16 characters; select 1-3 key points, 1-3 tags and at most 4 chapters. '
                   'Return only the requested fields. TIME_ANCHORS=' + json.dumps(list(spans)))
    raw = mac_json(system + instruction, user, fields, purpose, job_id, usage, False, model='qwen4')
    out = normalize(raw, user)
    if out is not None and grounded(out, user, fields) and validate(out):
        return out
    usage['fallback_reason'] = 'Qwen4 unavailable or evidence validation failed'
    activity = usage.get('_route_activity')
    if activity is not None and raw is not None:
        activity['fallback_code'] = 'qwen4_invalid_result'
    return None

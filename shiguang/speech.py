"""Typed speech records, quality checks and reversible subtitle promotion."""
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

from . import board, core, library


def stamp(path):
    stat = Path(path).stat()
    return {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


def validate(result, duration, *, allow_unrecognized=False):
    if not isinstance(result, dict) or result.get('schema') != 2 or not str(result.get('pipeline', '')).startswith('speech-v2-'):
        raise ValueError('unsupported speech result')
    actual = result.get('audio_seconds')
    if type(actual) not in (int, float) or not math.isfinite(actual) or actual <= 0 or abs(actual - duration) > 1:
        raise ValueError('speech duration differs from source media')
    speakers = result.get('speakers')
    if not isinstance(speakers, list) or len(speakers) > 4:
        raise ValueError('invalid speaker list')
    names = set()
    for speaker in speakers:
        if not isinstance(speaker, dict) or not re.fullmatch(r'Speaker [A-D]', str(speaker.get('id', ''))) or speaker['id'] in names:
            raise ValueError('invalid speaker identity')
        names.add(speaker['id'])
    cues, segments = result.get('cues'), result.get('segments')
    if not isinstance(cues, list) or len(cues) > 100000 or not isinstance(segments, list) or len(cues) != len(segments):
        raise ValueError('empty or incomplete speech result')
    previous, characters = 0, 0
    for cue, segment in zip(cues, segments):
        if not isinstance(cue, dict) or not isinstance(segment, list) or len(segment) != 3:
            raise ValueError('invalid caption')
        a, b, text, speaker = cue.get('start'), cue.get('end'), cue.get('text'), cue.get('speaker')
        if any(type(t) not in (int, float) or not math.isfinite(t) for t in (a, b)) \
                or not 0 <= a < b <= actual + .05 or a < previous - .002:
            raise ValueError('invalid speech time ordering')
        if not isinstance(text, str) or not text.strip() or len(text) > 1000 or '\n' in text or '\r' in text:
            raise ValueError('invalid caption text')
        if speaker not in names | {'Unknown', 'Overlap'} or segment != [a, b, text.strip()]:
            raise ValueError('caption evidence differs from segments')
        previous, characters = b, characters + len(text)
    if characters > 2_000_000:
        raise ValueError('speech result too large')
    if not re.fullmatch(r'[a-f0-9]{64}', str(result.get('source_sha256', ''))):
        raise ValueError('missing audio provenance')
    models, quality = result.get('models'), result.get('quality')
    if not isinstance(models, dict) or any(not re.fullmatch(r'[a-f0-9]{40}', str(models.get(k, '')))
                                          for k in ('asr', 'aligner', 'diarizer', 'vad')):
        raise ValueError('missing pinned model evidence')
    if not isinstance(quality, dict) or type(quality.get('sample_clock_frames')) is not int \
            or abs(quality['sample_clock_frames'] - math.ceil(actual / .08)) > 1:
        raise ValueError('speaker timeline does not cover source audio')
    if quality.get('coverage') == 'unrecognized':
        windows, seconds = quality.get('speech_windows'), quality.get('vad_seconds')
        if (not allow_unrecognized or cues or type(quality.get('words')) is not int or quality['words'] != 0
                or type(windows) is not int or not 0 <= windows <= 2
                or type(seconds) not in (int, float) or not 0 <= seconds <= min(3, actual * .01 + .001)
                or bool(windows) != bool(seconds)):
            raise ValueError('unverified absence of speech')
    elif not cues:
        raise ValueError('empty or incomplete speech result')
    return cues


def labeled(cue, multiple):
    if not multiple and cue['speaker'].startswith('Speaker '):
        return cue['text'].strip()
    label = {'Unknown': '未确认', 'Overlap': '重叠发言'}.get(cue['speaker'], cue['speaker'])
    return f"[{label}] {cue['text'].strip()}"


def sparse_coverage(track):
    """Honor the engine flag, or require all three signals on older results."""
    quality = track.get('quality') if isinstance(track, dict) else None
    if not isinstance(quality, dict):
        return False
    if 'coverage' in quality:
        return quality['coverage'] == 'sparse'
    seconds = track.get('audio_seconds')
    return (type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 600
            and all(type(quality.get(k)) is int and 0 <= quality[k] <= 5 for k in ('words', 'speech_windows')))


def uses_sparse_speech(jid, part, analysis, *, summary_transcript=None):
    """Check the actual model input. An edited transcript or a new subtitle index may supersede speech."""
    tracks = analysis.get('speech')
    track = tracks.get(str(part)) if isinstance(tracks, dict) else None
    if not sparse_coverage(track):
        return False
    row = core.q('SELECT json_extract(speech, ?) AS cues FROM jobs WHERE id=?',
                 (f'$."{part}".body.cues', jid), one=True)
    if not row or not row['cues']:
        return False
    cues = json.loads(row['cues'])
    multiple = len(track.get('speakers') or []) > 1
    lines = [labeled(cue, multiple) for cue in cues]
    indexed = core.q("SELECT text FROM seg WHERE kind='job' AND ref=? AND part=? "
                     "AND src='字幕' AND t IS NOT NULL ORDER BY t", (jid, part))
    # Mirror pi_summarize's choice between the plain transcript and the timed index.
    if summary_transcript is not None and len(indexed) < 20:
        return summary_transcript == '\n'.join(lines)[:200000]
    return lines == [r['text'] for r in indexed]


def _replace(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.speech-', delete=False) as f:
        temp = Path(f.name)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        temp.chmod(0o644)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _record_unrecognized(task, result, path, before):
    """Record an explicit skip, never promote empty captions or replace previous work."""
    p = task['payload']
    jid, part = p['job'], p['part']
    with board.mutation(durable=True) as db:
        row = db.execute('SELECT files,owner,ref,status,analysis,speech,transcript FROM jobs WHERE id=?', (jid,)).fetchone()
        if not row or any(row[k] != before[k] for k in ('files', 'owner', 'ref', 'status')) or stamp(path) != p['speech_stamp']:
            raise ValueError('video deleted or replaced before speech check')
        analysis = json.loads(row['analysis'] or '{}')
        indexed = db.execute("SELECT 1 FROM seg WHERE kind='job' AND ref=? AND part=? AND src='字幕' LIMIT 1",
                             (jid, part)).fetchone()
        if (not indexed and not (part == 0 and row['transcript']) and not library.subtitle_paths(path)
                and str(part) not in json.loads(row['speech'] or '{}')):
            analysis.setdefault('speech', {})[str(part)] = {
                k: result[k] for k in ('pipeline', 'audio_seconds', 'quality')}
            db.execute('UPDATE jobs SET analysis=?,updated=? WHERE id=?',
                       (json.dumps(analysis, ensure_ascii=False), time.time(), jid))
    outcome = {'skipped': 'no usable speech', 'pipeline': result['pipeline'], 'language': 'zh'}
    board.drop_parent_result(task, outcome)
    core.ring('jobs')
    return outcome


def save_result(task, result, path):
    p = task['payload']
    jid, part = p['job'], p['part']
    expected = p.get('speech_stamp')
    if not expected or stamp(path) != expected or result.get('source_stamp') != expected:
        raise ValueError('media changed since transcription started')
    cues = validate(result, library.duration_of(str(path)), allow_unrecognized=True)
    sparse = sparse_coverage(result)
    before = core.q('SELECT * FROM jobs WHERE id=?', (jid,), one=True)
    media = library.playable(core.job_dict(before)) if before else []
    if not 0 <= part < len(media) or Path(media[part]['path']) != path:
        raise ValueError('transcript no longer belongs to this video part')
    if not cues:
        return _record_unrecognized(task, result, path, before)
    multiple = len(result['speakers']) > 1
    lines = [[c['start'], c['end'], labeled(c, multiple)] for c in cues]
    subtitle = path.with_name(f'{path.stem}.zh.srt')
    old = subtitle.read_bytes() if subtitle.exists() else None
    def ts(value):
        ms = round(value * 1000)
        sec, ms = divmod(ms, 1000)
        minute, sec = divmod(sec, 60)
        hour, minute = divmod(minute, 60)
        return f'{hour:02}:{minute:02}:{sec:02},{ms:03}'
    content = '\n'.join(f'{i}\n{ts(a)} --> {ts(b)}\n{text}\n' for i, (a, b, text) in enumerate(lines, 1)).encode()
    prior_tracks = json.loads(before['speech'] or '{}')
    prior = (prior_tracks.get(str(part)) or {}).get('body') or {}
    if prior.get('cues') == result['cues'] and prior.get('pipeline') == result['pipeline'] and old == content:
        board.drop_parent_result(task, {'language': 'zh', 'lines': len(cues), 'pipeline': result['pipeline']})
        return {'lines': len(cues), 'language': 'zh', 'unchanged': True}
    wrote = False
    try:
        with board.mutation(durable=True) as db:
            row = db.execute('SELECT files,owner,ref,status,analysis,speech,transcript FROM jobs WHERE id=?', (jid,)).fetchone()
            if not row or any(row[k] != before[k] for k in ('files', 'owner', 'ref', 'status')) or stamp(path) != expected:
                raise ValueError('video deleted or replaced before subtitle promotion')
            tracks = json.loads(row['speech'] or '{}')
            a = json.loads(row['analysis'] or '{}')
            old_summary = a.get('_summary_source') or {}
            auto_summary = old_summary.get('output') == hashlib.sha256(str(a.get('summary') or '').encode()).hexdigest() \
                and old_summary.get('transcript') == hashlib.sha256(str(row['transcript'] or '').encode()).hexdigest()
            tracks[str(part)] = {'body': result, 'updated': time.time(), 'previous_subtitle':
                                 base64.b64encode(old).decode() if old is not None else None}
            a.setdefault('speech', {})[str(part)] = {k: result[k] for k in ('pipeline', 'models', 'quality', 'speakers', 'audio_seconds')}
            if not sparse:
                a.get('chapters', {}).pop(str(part), None)
                if part == 0:
                    a.pop('point_times', None)
            transcript = '\n'.join(text for _, _, text in lines)[:200000] if part == 0 else row['transcript']
            db.execute("DELETE FROM seg WHERE kind='job' AND ref=? AND part=? AND src='字幕'", (jid, part))
            db.executemany("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,?,?,'字幕',?)",
                           [(jid, part, start, text) for start, _, text in lines])
            db.execute('UPDATE jobs SET speech=?,analysis=?,transcript=?,updated=? WHERE id=?',
                       (json.dumps(tracks, ensure_ascii=False), json.dumps(a, ensure_ascii=False), transcript, time.time(), jid))
            if (subtitle.read_bytes() if subtitle.exists() else None) != old:
                raise ValueError('subtitle edited while transcription was being saved')
            _replace(subtitle, content)
            wrote = True
    except BaseException:
        if wrote and subtitle.exists() and subtitle.read_bytes() == content:
            if old is None:
                subtitle.unlink()
            else:
                _replace(subtitle, old)
        raise
    priority = task['priority']
    if not sparse:
        when = __import__('shiguang.tasks', fromlist=['ai_when']).ai_when(priority)
        if part == 0 and a.get('needs_transcript') and (not a.get('key_points') or auto_summary) and core.LLM_API_KEY:
            board.publish('summarize', f'job:{jid}', priority, parent=task['id'], force=True, not_before=when)
        else:
            board.publish('chapters', task['target'], priority - 1, parent=task['id'], force=True, not_before=when)
    library._cues.cache_clear()
    core.ring('jobs')
    library.plex_refresh()
    if not sparse:
        from . import learning_map
        learning_map.schedule(jid, part, priority - 5)
    board.drop_parent_result(task, {'language': 'zh', 'lines': len(cues), 'pipeline': result['pipeline']})
    return {'lines': len(cues), 'language': 'zh', 'speakers': len(result['speakers'])}

"""Sample recorded livestream frames twice: scout a window, then verify one event up close."""
import json
import subprocess
import time
from io import BytesIO

from flask import request, send_file
from PIL import Image, ImageDraw

from . import board, live
from .core import app, q
from .live_curator import evaluate_highlight


SCOUT_FRAMES = 12
REVIEW_FRAMES = 8


def enqueue(session, config, start, end, cursor):
    if not config['visual_highlights'] or end - cursor < 1:
        return
    start = max(start, cursor - 12)
    if end - start < config['min_seconds']:
        return
    board.publish('live_visual', f"live-visual:{session['key']}:{end:.3f}", 65,
                  payload={'session': session['key'], 'owner': session['owner'], 'start': start,
                           'end': end, 'cursor': cursor, 'max_seconds': config['max_seconds'], 'min_seconds': config['min_seconds'],
                           'preferences': config['preferences'], 'title': '直播画面选亮点'})


def context(p):
    source = q("SELECT u.* FROM live_sessions s JOIN live_sources u ON s.source_id=u.id AND s.owner=u.owner "
               "WHERE s.key=? AND s.owner=?", (p['session'], p['owner']), one=True)
    if source:
        config = live.source_settings(source)
        if config['visual_highlights']:
            return source, config
    return None, None


def frame_times(start, end, count):
    return [start + (end - start) * (i + .5) / count for i in range(count)]


def review_window(p, first, last):
    if type(first) is not int or type(last) is not int or not 1 <= first < last <= SCOUT_FRAMES:
        raise ValueError('无效的候选画面范围')
    step = (p['end'] - p['start']) / SCOUT_FRAMES
    start = p['start'] + (first - 1) * step
    end = p['start'] + last * step
    if end <= p['cursor'] or end - start > p['max_seconds'] + 1e-6:
        raise ValueError('候选画面超出本轮时段或时长限制')
    length = min(p['end'] - p['start'], p['max_seconds'], max(p['min_seconds'], end - start + step))
    start = min(max(p['start'], (start + end - length) / 2), p['end'] - length)
    return start, start + length


def storyboard(p, start, end, count):
    rows = q("SELECT offset,duration,path FROM live_recordings WHERE session_key=? AND owner=? "
             "AND offset<? AND offset+duration>? ORDER BY offset", (p['session'], p['owner'], end, start))
    if (not rows or rows[0]['offset'] > start + .1 or rows[-1]['offset'] + rows[-1]['duration'] < end - .1
            or any(b['offset'] - a['offset'] - a['duration'] > 2 for a, b in zip(rows, rows[1:]))):
        raise ValueError('候选时段缺少连续录像')
    sheet = Image.new('RGB', (4 * 320, ((count + 3) // 4) * 202))
    draw = ImageDraw.Draw(sheet)
    for i, at in enumerate(frame_times(start, end, count)):
        row = next((r for r in rows if r['offset'] <= at < r['offset'] + r['duration']), None)
        if row is None:
            raise ValueError('采样位置缺少录像')
        result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-ss', f"{at-row['offset']:.3f}",
                                 '-i', str(live.media_path(row['path'])), '-frames:v', '1', '-vf',
                                 'scale=320:180:force_original_aspect_ratio=decrease', '-f', 'image2pipe',
                                 '-vcodec', 'mjpeg', '-'], check=True, capture_output=True, timeout=12)
        with Image.open(BytesIO(result.stdout)) as frame:
            x, y = (i % 4) * 320, (i // 4) * 202
            sheet.paste(frame, (x + (320 - frame.width) // 2, y))
            draw.text((x + 4, y + 182), f'{i+1}   {at:.1f}s', fill='white')
    image = BytesIO()
    sheet.save(image, 'JPEG', quality=85)
    image.seek(0)
    return image


@app.get('/api/tasks/<int:tid>/live-frames')
def worker_frames(tid):
    from .web import compute_auth, my_task, _worker
    if denied := compute_auth():
        return denied
    task = my_task(tid)
    if (not task or task['kind'] != 'live_visual' or not task['claim_token']
            or request.args.get('claim_token') != task['claim_token']):
        return '', 404
    p = task['payload']
    _, config = context(p)
    if not config:
        return '', 410
    start, end, count = p['start'], p['end'], SCOUT_FRAMES
    try:
        if 'first' in request.args or 'last' in request.args:
            start, end = review_window(p, request.args.get('first', type=int), request.args.get('last', type=int))
            count = REVIEW_FRAMES
        sheet = storyboard(p, start, end, count)
    except (ValueError, OSError, subprocess.SubprocessError):
        return '', 422
    if not q("SELECT 1 FROM tasks WHERE id=? AND worker=? AND state='running' AND lease_until>? "
             "AND json_extract(payload,'$._claim_token')=?", (tid, _worker(), time.time(), task['claim_token']), one=True) or not context(p)[0]:
        return '', 409
    response = send_file(sheet, mimetype='image/jpeg', max_age=0)
    response.headers['Cache-Control'] = 'no-store'
    return response


def visual_done(task, result):
    p = json.loads(task['payload'])
    source, config = context(p)
    review = result.get('review')
    if not source or not isinstance(review, dict) or review.get('verified') is not True or review.get('content_kind') != 'content':
        return
    try:
        start, end = review_window(p, result.get('first'), result.get('last'))
    except ValueError:
        return
    before, after = review.get('before'), review.get('after')
    proof = review.get('proof')
    if (type(before) is not int or type(after) is not int or not 1 <= before < after <= REVIEW_FRAMES
            or not isinstance(proof, str) or not proof.strip()):
        return
    times = frame_times(start, end, REVIEW_FRAMES)
    if times[after-1] <= p['cursor']:
        return
    item = evaluate_highlight(dict(review, start=start, end=end), config, p['start'], p['end'], p['cursor'])
    if item:
        item['reason'] = f'画面复核 {times[before-1]:.1f}–{times[after-1]:.1f} 秒 · {proof.strip()[:360]}'
        live.create_clip(p['owner'], source, p['session'], 'highlight', item)


@board.task('live_visual', '直播画面选亮点', 'mac', then=visual_done)
def visual_task(task, beat):
    raise ValueError('直播画面复核由 Mac 执行')

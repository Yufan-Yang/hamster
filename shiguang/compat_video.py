"""Source-versioned Mac video renditions and bounded block delivery."""
import fcntl
import hashlib
import hmac
import json
import os
import shutil
import time
from pathlib import Path

from flask import jsonify, request
from . import board, core, library, media_access, media_metadata, read_connection, thumbnail_access

BLOCK = 4 << 20
LIMIT = 50 << 30
KIND = 'compat_video'


@board.task(KIND, '制作兼容播放版本', 'mac')
def remote_only(task, beat):
    raise RuntimeError('需要 Mac 工人')


def output(version, height, audio):
    if height not in (720, 1080) or not 0 <= audio < 128:
        raise ValueError('invalid profile')
    root = library.PLAY_CACHE / 'compat'
    if not root.resolve().is_relative_to(core.MEDIA.resolve()) or root.is_symlink():
        raise ValueError('invalid cache')
    return root / f'v1-{version}-{height}-{audio}.mp4'


def profile(jid, part):
    item = library.job_media(jid, part)
    if not item:
        return thumbnail_access.denied()
    entry = item['_access']
    height = request.args.get('height', type=int)
    audio = request.args.get('audio', 0, type=int)
    if height not in (720, 1080) or not 0 <= audio < 128:
        return jsonify(error='无效的播放配置'), 400
    out = output(entry['version'], height, audio)
    if out.is_file():
        if request.args.get('stream') == '1':
            return media_access.send(out, entry, mime='video/mp4')
        return jsonify(state='ready')
    if request.args.get('stream') == '1':
        return thumbnail_access.denied()
    prior = core.q('SELECT state FROM tasks WHERE kind=? AND target=?', (KIND, out.stem), one=True)
    state = prior['state'] if prior else 'missing'
    if request.method == 'POST' and state in ('missing', 'failed', 'done'):
        if not entry.get('_grant') or entry.get('share'):
            return thumbnail_access.denied()
        board.publish(KIND, out.stem, 45, force=bool(prior), payload={
            'job': jid, 'part': part, 'height': height, 'audio': audio,
            'grant': entry['_grant'], 'version': entry['version'], 'title': '制作兼容播放版本'})
        state = 'queued'
    if state == 'queued':
        rows = core.q("SELECT caps FROM workers WHERE seen>? AND paused IS NULL", (time.time()-board.WORKER_FRESH,))
        if not any(KIND in json.loads(row['caps']) for row in rows):
            state = 'offline'
    return jsonify(state='missing' if state == 'done' else state)


def claimed(db, tid, worker, token):
    row = db.execute("SELECT payload FROM tasks WHERE id=? AND kind=? AND worker=? AND state='running' AND lease_until>?",
                     (tid, KIND, worker, time.time())).fetchone()
    if not row:
        raise PermissionError()
    p = json.loads(row['payload'])
    if not token or not hmac.compare_digest(token, p.get('_claim_token') or ''):
        raise PermissionError()
    grant = db.execute('SELECT data FROM media_stream_grants WHERE id=? AND expires>?', (p['grant'], time.time())).fetchone()
    if not grant:
        raise PermissionError()
    entry = json.loads(grant['data'])
    entry['_grant'] = p['grant']
    if entry['version'] != p['version'] or entry['jid'] != p['job'] or not media_access._live(db, entry):
        raise PermissionError()
    return p, entry


def transfer(tid, worker):
    token = request.headers.get('X-Task-Claim', '')
    try:
        with read_connection.snapshot(seconds=2) as db:
            p, entry = claimed(db, tid, worker, token)
        if request.method == 'GET':
            return media_access.send(Path(entry['path']), entry, mime='application/octet-stream')
        if not media_access.check(entry):
            raise PermissionError()
        out = output(p['version'], p['height'], p['audio'])
        size = request.args.get('size', 0, type=int)
        offset = request.args.get('offset', -1, type=int)
        if not 0 <= offset < size <= LIMIT or request.content_length != min(BLOCK, size-offset):
            return jsonify(error='invalid block'), 400
        chunk = request.get_data(cache=False)
        if hashlib.sha256(chunk).hexdigest() != request.headers.get('X-Block-SHA256'):
            return jsonify(error='checksum mismatch'), 400
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix('.' + hashlib.sha256(token.encode()).hexdigest() + '.part')
        with (out.parent/'.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with read_connection.snapshot(seconds=2) as db:
                claimed(db, tid, worker, token)
            if not offset:
                for stale in out.parent.glob('*.part'):
                    if (stale.name.startswith(out.stem + '.') and stale != tmp
                            or time.time()-stale.stat().st_mtime > board.LEASE * 2):
                        stale.unlink(missing_ok=True)
                if shutil.disk_usage(out.parent).free < size + (128 << 20):
                    return jsonify(error='空间不足'), 507
            with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as f:
                if f.seek(0, os.SEEK_END) != offset:
                    return jsonify(error='unexpected offset'), 409
                f.write(chunk)
            received = offset + len(chunk)
            if received < size:
                return jsonify(received=received)
            try:
                _, info = media_metadata.inspect_file(tmp)
                streams = info['streams']
                video = [s for s in streams if s['codec_type']=='video']
                if (len(video) != 1 or video[0]['codec_name'] != 'h264' or video[0]['height'] > p['height']
                        or video[0]['width'] > {720:1280,1080:1920}[p['height']]
                        or 'mp4' not in info['format']['format_name'].split(',')
                        or any(s['codec_name'] != 'aac' for s in streams if s['codec_type'] != 'video')):
                    return jsonify(error='invalid rendition'), 422
                if not media_access.check(entry):
                    raise PermissionError()
                files = sorted(out.parent.glob('*.mp4'), key=lambda x:x.stat().st_atime)
                total = sum(x.stat().st_size for x in files) + size
                with board.mutation() as db:
                    claimed(db, tid, worker, token)
                    for old in files:
                        if total <= LIMIT:
                            break
                        total -= old.stat().st_size
                        old.unlink()
                    tmp.replace(out)
                return jsonify(received=received)
            finally:
                tmp.unlink(missing_ok=True)
    except (PermissionError, media_metadata.MediaMetadataError):
        return thumbnail_access.denied()

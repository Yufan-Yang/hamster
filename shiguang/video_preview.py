"""Bounded, immutable filmstrips built by the background CPU worker."""
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from flask import jsonify, request
from . import board, core, library, media_access, media_metadata, read_connection, thumbnail_access

WIDTH, HEIGHT, COLUMNS, MAX_FRAMES = 160, 90, 10, 120
LIMIT = 2 << 30


def root():
    path = library.PLAY_CACHE / 'previews-v1'
    if path.is_symlink() or not path.resolve().is_relative_to(core.MEDIA.resolve()):
        raise PermissionError()
    return path


def serve(jid, part):
    item = library.job_media(jid, part)
    if not item or Path(item['path']).suffix.lower() in core.AUDIO_EXT:
        return thumbnail_access.denied()
    entry = item['_access']
    key = entry['version']
    try:
        folder = root()/key
        if request.args.get('image') == '1':
            return media_access.send(folder/'sheet.jpg', entry, mime='image/jpeg')
        if folder.is_dir():
            index = json.loads(media_access.text(folder/'index.json', entry))
            if index['version'] != key:
                raise PermissionError()
            return media_access.finish(jsonify(state='ready', **index), entry)
        task = core.q("SELECT state FROM tasks WHERE kind='video_preview' AND target=?", (key,), one=True)
        state = task['state'] if task else 'missing'
        if request.method == 'POST' and state in ('missing','done','failed'):
            board.publish('video_preview', key, 5, force=bool(task), payload={
                'job':jid,'part':part,'version':key,'title':'生成进度预览'})
            state = 'queued'
        return media_access.finish(jsonify(state=state), entry)
    except (OSError, media_metadata.MediaMetadataError, ValueError):
        return thumbnail_access.denied()


@board.task('video_preview','生成进度预览','cpu')
def build(task, beat):
    payload = task['payload']
    key = payload['version']
    with read_connection.snapshot(seconds=2) as db:
        row = media_access._row(db, payload['job'])
        paths = media_access._paths(db,row) if row else []
    for path in paths:
        try:
            with media_metadata.source_file(path) as source:
                if source['version'] == key:
                    return render(Path(path), source, beat)
        except media_metadata.MediaMetadataError:
            continue
    raise ValueError('预览源文件已变化')


def render(path, source, beat):
    from PIL import Image
    key = source['version']
    parent = root()
    parent.mkdir(parents=True,exist_ok=True)
    target = parent/key
    if target.is_dir():
        return {'ready':True}
    _, info = media_metadata.inspect_file(path,key)
    duration = media_metadata.normalize_probe(info,source['size'])['duration']
    if not duration or duration <= 0:
        raise ValueError('无法确定预览时长')
    step = max(1, math.ceil(duration/MAX_FRAMES))
    def pulse():
        if beat({'phase':'preview'}) is False:
            raise board.LostLease('预览任务已取消')
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        raw = Path(tmp)/'frames.rgb'
        filters = (f'setpts=PTS-STARTPTS,fps=1/{step}:round=up:start_time=0,'
                   f'scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,'
                   f'pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2')
        cmd = ['nice','-n','15','ffmpeg','-nostdin','-v','error','-threads','2',
               '-protocol_whitelist','file,pipe','-i',f"/dev/fd/{source['fd']}",
               '-map','0:V:0','-an','-vf',filters,'-frames:v',str(MAX_FRAMES),
               '-pix_fmt','rgb24','-threads','1','-f','rawvideo',str(raw)]
        pulse()
        deadline = time.monotonic()+1800
        with subprocess.Popen(cmd,pass_fds=(source['fd'],),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) as proc:
            try:
                while proc.poll() is None:
                    try:proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pulse()
                        if time.monotonic() > deadline:
                            raise TimeoutError('预览生成超时')
            finally:
                if proc.poll() is None:proc.kill()
        stride = WIDTH*HEIGHT*3
        count, extra = divmod(raw.stat().st_size,stride)
        if proc.returncode or extra or not 1 <= count <= MAX_FRAMES or duration > count*step + .1:
            raise ValueError('预览采样不完整')
        cols = min(count,COLUMNS)
        sheet = Image.new('RGB',(cols*WIDTH,math.ceil(count/cols)*HEIGHT))
        with raw.open('rb') as frames:
            for i in range(count):
                tile = Image.frombytes('RGB',(WIDTH,HEIGHT),frames.read(stride))
                sheet.paste(tile,((i%cols)*WIDTH,(i//cols)*HEIGHT))
        raw.unlink()
        output = Path(tmp)/'publish'
        output.mkdir()
        sheet.save(output/'sheet.jpg',quality=80)
        index = dict(version=key,width=WIDTH,height=HEIGHT,columns=cols,interval=step,
                     times=[i*step for i in range(count)],duration=duration)
        (output/'index.json').write_text(json.dumps(index))
        pulse()
        media_metadata.ensure_unchanged(source,path)
        with board.mutation():
            if not target.exists():
                output.rename(target)
        files = sorted(parent.glob('[0-9a-f]'*64+'/sheet.jpg'),key=lambda f:f.stat().st_atime)
        total = sum(f.stat().st_size for f in files)
        for old in files:
            if total <= LIMIT:break
            if old.parent!=target and not old.parent.is_symlink():
                total -= old.stat().st_size
                shutil.rmtree(old.parent)
        return {'ready':True,'frames':count}

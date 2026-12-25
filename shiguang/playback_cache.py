"""Small HLS startup metadata for long MP4s, with immutable source-bound assets."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time

from . import board, core, library, media_metadata

VERSION = 'hls-single-file-v2-source-version'
LARGE_INDEX = 4 << 20
MAX_CACHE = 50 << 30


def signature(path):
    with media_metadata.source_file(path) as source:
        return _signature(source['version'])


def _signature(version):
    return hashlib.sha256(f"{VERSION}:{version}".encode()).hexdigest()


def index_size(path):
    path=Path(path)
    if path.suffix.lower() not in ('.mp4','.m4v','.mov'):return 0
    with media_metadata.source_file(path) as source,os.fdopen(os.dup(source['fd']),'rb') as stream:
        at=0;size=source['size']
        for _ in range(128):
            if at+8>size:break
            stream.seek(at);raw=stream.read(8)
            if len(raw)!=8:break
            length,name=struct.unpack('>I4s',raw);header=8
            if length==1:
                raw=stream.read(8)
                if len(raw)!=8:break
                length,header=struct.unpack('>Q',raw)[0],16
            if length==0:length=size-at
            if length<header or at+length>size:break
            if name==b'moov':return length
            at+=length
    return 0


def cache_root():
    root = library.PLAY_CACHE / 'hls'
    if not root.resolve().is_relative_to(core.MEDIA.resolve()):
        raise ValueError('播放缓存不在受管目录')
    return root


def ready(path):
    return _ready_key(signature(path))


def ready_version(version):
    # Listing only. Serving HLS still reopens the actual source via ready(path).
    return _ready_key(_signature(version))


def _ready_key(key):
    directory = cache_root() / key
    if directory.is_symlink():
        return None
    files = [directory / name for name in ('index.m3u8', 'media.mp4', 'source.json')]
    if not all(p.is_file() and not p.is_symlink() for p in files):
        return None
    try:
        if json.loads(files[2].read_text()).get('signature') != key:
            return None
    except (ValueError, OSError):
        return None
    return key


def schedule(jid, part=None, priority=0):
    row = core.q("SELECT * FROM jobs WHERE id=? AND status='done'", (jid,), one=True)
    if not row:
        return []
    tasks = []
    for n, media in enumerate(library.playable(core.job_dict(row))):
        if part is not None and part != n:
            continue
        path = Path(media['path'])
        if path.suffix.lower() not in ('.mp4', '.m4v', '.mov'):
            continue
        try:
            if ready(path) or index_size(path) < LARGE_INDEX:
                continue
            key = signature(path)
        except OSError:
            continue
        target = f'job:{jid}:{n}'
        prior = core.q("SELECT id,state,payload FROM tasks WHERE kind='prepare_playback' AND target=?", (target,), one=True)
        changed = prior and json.loads(prior['payload']).get('signature') != key
        if not prior or changed and prior['state'] in ('done', 'failed'):
            tasks.append(board.publish('prepare_playback', target, min(priority, 50), force=bool(changed), payload={
                'job': jid, 'part': n, 'signature': key, 'owner': row['owner'], 'title': '准备快速播放'}))
    return tasks


def build(path,expected,beat=lambda *_:None):
    with media_metadata.source_file(path) as source:return _build(path,expected,beat,source)


def _build(path, expected, beat, source):
    def pulse(progress):
        if beat(progress) is False:
            raise board.LostLease('播放缓存任务已取消')

    path = Path(path)
    if signature(path) != expected:
        raise ValueError('播放源已变化')
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.build.lock').open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                pulse({'phase': 'waiting'})
                time.sleep(2)
        if ready(path):
            return expected
        if source['size'] > MAX_CACHE:
            raise ValueError('视频超出播放缓存容量')
        _,info=media_metadata.inspect_file(path,expected_version=source['version'])
        streams = info.get('streams', [])
        video = next((s for s in streams if s.get('codec_type') == 'video'), {})
        audio = next((s for s in streams if s.get('codec_type') == 'audio'), {})
        if video.get('codec_name') not in ('h264', 'hevc') or audio.get('codec_name') not in (None, 'aac'):
            raise ValueError('该编码暂不使用快速播放缓存')
        with tempfile.TemporaryDirectory(prefix='.building-', dir=root) as temporary:
            directory = Path(temporary)
            command = ['nice', '-n', '10', 'ffmpeg', '-nostdin', '-v', 'error', '-y','-protocol_whitelist','file,pipe','-i','/dev/fd/'+str(source['fd']),
                       '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'hls', '-hls_time', '6',
                       '-hls_playlist_type', 'vod', '-hls_segment_type', 'fmp4', '-hls_flags',
                       'single_file+independent_segments', '-hls_segment_filename', str(directory / 'media.mp4'),
                       str(directory / 'index.m3u8')]
            started = last = time.monotonic()
            with tempfile.TemporaryFile() as errors:
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=errors,pass_fds=(source['fd'],))
                try:
                    while process.poll() is None:
                        if os.fstat(errors.fileno()).st_size>1024*1024:raise RuntimeError('播放封装错误过多')
                        if time.monotonic() - started > 3600:
                            raise TimeoutError('播放缓存准备超时')
                        if time.monotonic() - last >= 10:
                            pulse({'phase': 'packaging'})
                            last = time.monotonic()
                        time.sleep(.2)
                    if process.returncode:
                        raise RuntimeError('播放封装失败，原视频保留')
                    if os.fstat(errors.fileno()).st_size>1024*1024:raise RuntimeError('播放封装错误过多')
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
            playlist = (directory / 'index.m3u8').read_text()
            if '#EXT-X-ENDLIST' not in playlist or '#EXT-X-MAP:' not in playlist or not (directory / 'media.mp4').stat().st_size:
                raise ValueError('播放缓存不完整')
            if (directory/'media.mp4').stat().st_size>MAX_CACHE:raise ValueError('播放缓存超出容量')
            if signature(path) != expected:
                raise ValueError('播放源已变化，放弃缓存')
            pulse({'phase': 'verifying'})
            (directory / 'source.json').write_text(json.dumps({'signature': expected, 'format': VERSION}))
            target = root / expected
            if target.is_symlink():
                raise ValueError('播放缓存路径无效')
            with board.mutation():
                if target.exists():
                    shutil.rmtree(target)
                directory.rename(target)
        # Do not evict the artifact just prepared. Media itself is never removed.
        assets = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                         and len(p.name) == 64), key=lambda p: p.stat().st_atime)
        sizes = {p: sum(f.stat().st_size for f in p.iterdir() if f.is_file()) for p in assets}
        total = sum(sizes.values())
        for asset in assets:
            if total <= MAX_CACHE:
                break
            if asset.name != expected:
                shutil.rmtree(asset)
                total -= sizes[asset]
    return expected


@board.task('prepare_playback', '准备快速播放', 'cpu')
def prepare(task, beat):
    path, _ = board.task_media(task)
    return {'signature': build(path, task['payload']['signature'], beat), 'ready': True}


def request_remux(entry, *, listen=False):
    """Deduplicate across references to the same source. Never wait for the encoder."""
    version = entry['version']
    out = library.browser_cache_path(version, listen)
    if out.is_file():
        return out, 'ready'
    target = ('listen-v1:' if listen else 'mp4-v1:') + version
    prior = core.q("SELECT state FROM tasks WHERE kind='browser_remux' AND target=?", (target,), one=True)
    if prior and prior['state'] == 'failed':
        return None, 'failed'
    if not prior or prior['state'] == 'done':
        if out.is_file():
            return out, 'ready'
        board.publish('browser_remux', target, 45, force=bool(prior), payload={
            'job': entry['jid'], 'part': entry['part'], 'signature': version,
            'title': '准备后台播放音轨' if listen else '准备浏览器播放版本', 'listen':listen})
    return None, 'pending'


@board.task('browser_remux', '准备浏览器播放版本', 'cpu')
def prepare_remux(task, beat):
    from . import media_access, read_connection
    payload = task['payload']
    with read_connection.snapshot(seconds=2) as db:
        row = media_access._row(db, payload['job'])
        paths = media_access._paths(db, row) if row else []
    for name in paths:
        try:
            with media_metadata.source_file(name) as source:
                if source['version'] != payload['signature']:
                    continue
        except media_metadata.MediaMetadataError:
            continue
        listen = payload.get('listen') is True
        if not library.remux_for_browser(Path(name), payload['signature'], beat, listen=listen):
            raise ValueError('无法生成浏览器播放版本')
        return {'ready': True}
    raise ValueError('原文件已变更')

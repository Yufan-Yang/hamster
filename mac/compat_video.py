"""One leased H.264/AAC rendition. Only temporary files live on the Mac."""
import hashlib
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

BLOCK = 4 << 20
MAX_OUTPUT = 50 << 30


def encode(ffmpeg, source, output, height, heartbeat, audio=0):
    if height not in (720, 1080) or type(audio) is not int or not 0 <= audio < 128:
        raise ValueError('无效的兼容版本配置')
    width, rate = (1280, '3000k') if height == 720 else (1920, '5500k')
    scale = (f"scale=w='min({width},iw)':h='min({height},ih)':"
             "force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuv420p")
    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-n', '-protocol_whitelist', 'file,pipe',
           '-format_whitelist', 'mov,matroska,webm,avi,mpegts,mpeg,flv,asf,ogg,mov,mp4,m4a,3gp,3g2,mj2',
           '-i', str(source), '-map', '0:V:0', '-map', f'0:a:{audio}' + ('' if audio else '?'),
           '-map_metadata', '-1', '-map_chapters', '-1', '-vf', scale,
           '-c:v', 'libx264', '-threads', '3', '-preset', 'veryfast', '-crf', '21',
           '-maxrate', rate, '-bufsize', '11000k', '-c:a', 'aac', '-ac', '2',
           '-b:a', '160k', '-movflags', '+faststart', str(output)]
    heartbeat()
    deadline = time.monotonic() + 6 * 3600
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            while proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    heartbeat()
                    if time.monotonic() >= deadline or (output.exists() and output.stat().st_size > MAX_OUTPUT):
                        raise RuntimeError('兼容版本超时或超过缓存上限')
            if proc.returncode or not 0 < output.stat().st_size <= MAX_OUTPUT:
                raise RuntimeError('兼容版本编码失败，请检查媒体格式和磁盘空间')
            heartbeat()
        finally:
            if proc.poll() is None:
                proc.kill()


def run(task, session, base, worker, ffmpeg, heartbeat):
    payload = task['payload']
    endpoint = f"{base}/api/tasks/{task['id']}/compat"
    headers = {'X-Task-Claim': task['claim_token']}
    params = {'worker': worker}
    with tempfile.TemporaryDirectory(prefix='sg-compat-') as folder:
        source, output = Path(folder)/'source', Path(folder)/'output.mp4'
        with session.get(endpoint, headers=headers, params=params, stream=True, timeout=(10, 60)) as response:
            response.raise_for_status()
            size = int(response.headers['Content-Length'])
            if size <= 0 or size + (256 << 20) > shutil.disk_usage(folder).free:
                raise RuntimeError('Mac 临时空间不足')
            with source.open('xb') as f:
                for chunk in response.iter_content(BLOCK):
                    f.write(chunk)
            if source.stat().st_size != size:
                raise RuntimeError('原文件传输不完整')
        encode(ffmpeg, source, output, payload['height'], heartbeat, payload['audio'])
        size = output.stat().st_size
        with output.open('rb') as f:
            while chunk := f.read(BLOCK):
                offset = f.tell() - len(chunk)
                response = session.post(endpoint, headers={**headers, 'X-Block-SHA256': hashlib.sha256(chunk).hexdigest()},
                                        params={**params, 'offset': offset, 'size': size}, data=chunk, timeout=(10, 120))
                response.raise_for_status()
                if response.json().get('received') != f.tell():
                    raise RuntimeError('兼容版本分块校验失败')
        return {'ready': True, 'height': payload['height'], 'bytes': size}

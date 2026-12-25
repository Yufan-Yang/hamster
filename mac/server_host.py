"""Launch one macOS host role from the active release, only on its paired media volume."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time


def check_media(media, expected):
    volume = media.parent
    if not volume.is_mount() or media.is_symlink() or not media.is_dir():
        raise RuntimeError('media disk unavailable')
    info = subprocess.check_output(['/usr/sbin/diskutil', 'info', '-plist', str(volume)], timeout=10)
    if not expected or plistlib.loads(info).get('VolumeUUID') != expected:
        raise RuntimeError('unexpected media disk')
    if not os.access(media, os.R_OK | os.W_OK) or media.stat().st_dev != volume.stat().st_dev:
        raise RuntimeError('cannot access media folder')
    # Opening a directory also checks macOS removable-volume permissions.
    with os.scandir(media) as entries:
        if not next(entries, None):
            raise RuntimeError('empty media folder')
    return media.stat().st_dev


def main(role):
    if role not in ('web', 'worker', 'recorder'):
        raise ValueError('invalid service role')
    os.umask(0o077)
    root = Path(__file__).resolve().parent
    settings = json.loads((root / 'env.json').read_text())
    media = Path(settings['MEDIA_ROOT'])
    device = check_media(media, settings.pop('MEDIA_UUID'))
    for key in ('DB_PATH', 'STATE_DIR'):
        Path(settings[key]).resolve(strict=True).relative_to(root / 'state')
    app = (root / 'current').resolve(strict=True)
    app.relative_to(root / 'releases')
    child = subprocess.Popen([sys.executable, '-B', app / 'grabber.py', role], cwd=app,
                             env={**os.environ, **settings})
    # launchd also terminates the process group when the supervisor exits.
    try:
        while child.poll() is None:
            try:
                return child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if media.stat().st_dev != device or not media.parent.is_mount():
                    raise RuntimeError('media mount changed')
        return child.returncode
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))

"""Optional independent media volume. Never create a missing disk's directory."""
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import time

_verified = None


def _paired(volume, expected, dev):
    global _verified
    key = (volume, expected, dev)
    if _verified and _verified[0] == key and time.monotonic() < _verified[1]:
        return True
    info = plistlib.loads(subprocess.check_output(
        ["/usr/sbin/diskutil", "info", "-plist", str(volume)], timeout=5))
    if info.get("VolumeUUID") != expected or info.get("MountPoint") != str(volume):
        return False
    _verified = (key, time.monotonic() + 30)
    return True


def expansion(media):
    expected = os.environ.get("SHIGUANG_EXPANSION_UUID")
    location = os.environ.get("SHIGUANG_EXPANSION_ROOT")
    if not expected or not location:
        return None
    path = Path(location)
    volume = path.parent
    try:
        if (not path.is_absolute() or path.name != "Media" or not volume.is_mount()
                or volume.resolve(strict=True) != volume or path.is_symlink()):
            return None
        dev = volume.stat().st_dev
        if dev == media.stat().st_dev or not _paired(volume, expected, dev):
            return None
        if not path.exists():
            # Pin the verified volume during first use, even if it is unplugged.
            fd = os.open(volume, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.fstat(fd).st_dev != dev:
                    return None
                try:
                    os.mkdir(path.name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            finally:
                os.close(fd)
        if path.is_dir() and not path.is_symlink() and path.stat().st_dev == dev and os.access(path, os.W_OK):
            return path
    except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException, subprocess.SubprocessError):
        pass
    return None


def root_for(primary, path):
    """Return the owning root. Reject unpaired volumes and paths escaping both roots."""
    resolved = path.resolve()
    root = primary.resolve()
    if resolved.is_relative_to(root):
        return root
    extra = expansion(primary)
    if extra and resolved.is_relative_to(extra):
        return extra
    return None


def filing_root(media, files):
    """Keep one job together. Download staging already occupies space on the primary."""
    extra = expansion(media)
    if extra is not None:
        try:
            free = shutil.disk_usage(extra).free
            if free > shutil.disk_usage(media).free and free > (2 << 30) + sum(p.stat().st_size for p in files):
                return extra
        except OSError:
            pass
    return media


def usage(media):
    first = shutil.disk_usage(media)
    extra = expansion(media)
    if extra is not None:
        try:
            second = shutil.disk_usage(extra)
            return type(first)(*(a + b for a, b in zip(first, second)))
        except OSError:
            pass
    return first

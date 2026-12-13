"""A downloader may update its own cookie jar, never the shared login store."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile


@contextmanager
def cookie_snapshot(options, shared_cookiefile):
    source = options.get('cookiefile')
    if not source or Path(source).resolve() != Path(shared_cookiefile).resolve():
        yield options
        return
    # The login flow atomically replaces the shared file. Each yt-dlp instance
    # saves cookies on close, so both probes and downloads need private copies.
    with tempfile.TemporaryDirectory(prefix='grabber-cookie-') as directory:
        snapshot = Path(directory) / 'cookies.txt'
        shutil.copyfile(source, snapshot)
        os.chmod(snapshot, 0o600)
        yield {**options, 'cookiefile': str(snapshot)}

"""Bounded request-local read snapshots without the shared writer connection lock."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import sqlite3
import os
import time

from flask import current_app, jsonify, request

_current = ContextVar('library_read_connection', default=None)


def connection():
    return _current.get()


@contextmanager
def using(db):
    """Run existing read helpers on an owned transaction without committing it."""
    token = _current.set(db)
    try:
        yield db
    finally:
        _current.reset(token)


_media_handles = ContextVar('media_list_handles', default=None)


def media_batch(function):
    """Only connections are reused. Each grant gets its own fresh read transaction."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        if request.args.get('compact') == '1':
            return function(*args, **kwargs)
        handles = {}
        token = _media_handles.set(handles)
        try:
            return function(*args, **kwargs)
        finally:
            _media_handles.reset(token)
            for db in handles.values():
                db.close()
    return wrapped


@contextmanager
def media_handle(*, writer=False):
    from . import core
    handles = _media_handles.get()
    mode = 'rw' if writer else 'ro'
    key = (str(core.DB_PATH), mode)
    db = handles.pop(key, None) if handles is not None else None
    if db is None:
        db = sqlite3.connect(Path(core.DB_PATH).absolute().as_uri()+'?mode='+mode,
                             uri=True, timeout=.05 if writer else .2)
        db.row_factory = sqlite3.Row
        if not writer:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA cache_size=-2048')
    if not writer:
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        if writer:
            yield db
        else:
            db.execute('BEGIN')
            with using(db):
                yield db
    finally:
        if not writer:
            db.set_progress_handler(None, 0)
        db.rollback()
        if handles is None or key in handles:
            db.close()
        else:
            handles[key] = db


@contextmanager
def snapshot(seconds=8, *, pin=True):
    from . import core
    db = sqlite3.connect(Path(core.DB_PATH).absolute().as_uri()+'?mode=ro', uri=True, timeout=.2)
    db.row_factory = sqlite3.Row
    deadline = time.monotonic()+seconds
    token = None
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA cache_size=-2048')
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        if pin:
            db.execute('BEGIN')
        token = _current.set(db)
        yield db
    finally:
        if token is not None:
            _current.reset(token)
        db.rollback()
        db.close()


@contextmanager
def live():
    """Final authorization reads must observe current committed state."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def authorization_reader():
    """Keep live permission checks off the writer lock on snapshot-backed routes.

    Without BEGIN each fully fetched SELECT sees the latest committed data.
    Leave the existing writer path intact when deferred reads are disabled.
    """
    if connection() is None:
        return live()
    return snapshot(seconds=2, pin=False)


def enabled():
    return current_app.config.get('LIBRARY_DEFERRED_READS', os.environ.get('LIBRARY_DEFERRED_READS', '1') != '0')


def library_reader(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        use_reader = enabled()
        if use_reader and (request.path == '/api/jobs/changes' or request.path.startswith('/api/library/series/') or kwargs.get('metadata_override') or
                request.args.get('compact') == '1' and request.args.get('defer_metadata') == '1'
                and not request.args.get('q') and not request.args.get('mode')):
            try:
                with snapshot(seconds=2 if request.path == '/api/jobs/changes' else 8):
                    return function(*args, **kwargs)
            except sqlite3.OperationalError as error:
                if any(marker in str(error).lower() for marker in ('interrupted', 'database is locked', 'database is busy')):
                    return jsonify(error='片库查询暂时繁忙，请稍后重试'), 503
                raise
        return function(*args, **kwargs)
    return wrapped

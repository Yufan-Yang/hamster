"""Restartable background media metadata ingestion; no request-time ffprobe."""
import fcntl
import json
import re
from pathlib import Path
import sqlite3
import threading
import time

from . import core, media_metadata

_thread=None
_lock=threading.Lock()


def install(db):
    media_metadata.install(db)
    db.executescript('''
    CREATE TABLE IF NOT EXISTS media_probe_state(id INTEGER PRIMARY KEY CHECK(id=1),cursor INTEGER NOT NULL DEFAULT 0,ready INTEGER NOT NULL DEFAULT 0);
    INSERT OR IGNORE INTO media_probe_state(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS media_probe_jobs(job_id INTEGER PRIMARY KEY,generation INTEGER NOT NULL DEFAULT 1,
        cursor INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,retry_at REAL NOT NULL DEFAULT 0,
        finished INTEGER NOT NULL DEFAULT 0,error_count INTEGER NOT NULL DEFAULT 0,updated REAL NOT NULL DEFAULT 0,priority INTEGER NOT NULL DEFAULT 100);
    CREATE INDEX IF NOT EXISTS media_probe_due ON media_probe_jobs(finished,priority DESC,retry_at,job_id);
    CREATE TABLE IF NOT EXISTS media_probe_failures(job_id INTEGER NOT NULL,generation INTEGER NOT NULL,file_index INTEGER NOT NULL,
        path TEXT NOT NULL,version TEXT NOT NULL,error TEXT NOT NULL,updated REAL NOT NULL,PRIMARY KEY(job_id,path,version));
    CREATE TRIGGER IF NOT EXISTS media_probe_insert AFTER INSERT ON jobs
    WHEN new.status IN ('done','linked') AND (COALESCE(new.files,'[]') NOT IN ('','[]') OR new.ref IS NOT NULL) BEGIN
        INSERT OR IGNORE INTO media_probe_jobs(job_id) VALUES(new.id);
    END;
    CREATE TRIGGER IF NOT EXISTS media_probe_update AFTER UPDATE OF files,ref,status ON jobs
    WHEN (old.files IS NOT new.files OR old.ref IS NOT new.ref OR old.status IS NOT new.status)
      AND (EXISTS(SELECT 1 FROM media_probe_jobs WHERE job_id=new.id)
        OR new.status IN ('done','linked') AND (COALESCE(new.files,'[]') NOT IN ('','[]') OR new.ref IS NOT NULL)) BEGIN
        INSERT INTO media_probe_jobs(job_id) VALUES(new.id) ON CONFLICT(job_id) DO UPDATE SET
            generation=generation+1,cursor=0,attempts=0,retry_at=0,finished=0,error_count=0,priority=100;
    END;
    CREATE TRIGGER IF NOT EXISTS media_probe_delete AFTER DELETE ON jobs BEGIN
        DELETE FROM media_probe_jobs WHERE job_id=old.id;
        DELETE FROM media_probe_failures WHERE job_id=old.id;
    END;
    ''')


def backfill(db,limit=25):
    """Enumerate database records only, in bounded restartable ID batches."""
    if type(limit)is not int or not 1<=limit<=100:raise ValueError('invalid_batch')
    if db.execute('SELECT ready FROM media_probe_state WHERE id=1').fetchone()[0]:return 0
    db.execute('BEGIN IMMEDIATE')
    try:
        state=db.execute('SELECT cursor,ready FROM media_probe_state WHERE id=1').fetchone()
        if state['ready']:db.commit();return 0
        rows=db.execute('SELECT id,status,files,ref FROM jobs WHERE id>? ORDER BY id LIMIT ?',(state['cursor'],limit)).fetchall()
        db.executemany('INSERT OR IGNORE INTO media_probe_jobs(job_id,priority) VALUES(?,0)',[(row['id'],) for row in rows if row['status'] in ('done','linked') and (row['ref'] is not None or row['files'] not in (None,'','[]'))])
        if rows:db.execute('UPDATE media_probe_state SET cursor=? WHERE id=1',(rows[-1]['id'],))
        else:db.execute('UPDATE media_probe_state SET ready=1 WHERE id=1')
        db.commit();return len(rows)
    except BaseException:db.rollback();raise


def files_for(db,jid):
    row=db.execute("SELECT s.files FROM jobs j JOIN jobs s ON s.id=COALESCE(j.ref,j.id) WHERE j.id=? AND j.status IN ('done','linked') AND s.status='done'",(jid,)).fetchone()
    if not row:return []
    try:files=json.loads(row['files'] or '[]')
    except (ValueError,TypeError):return []
    if not isinstance(files,list):return []
    return list(dict.fromkeys(path for path in files if isinstance(path,str) and Path(path).suffix.lower() in core.VIDEO_EXT|core.AUDIO_EXT))


def request_refresh(jid,path,version):
    """Cache-miss scheduling only: one short transaction, never filesystem/probe.

    A known failure for this file version stays failed until explicit retry or a
    different version. Repeated UI reads cannot reset its bounded retry count.
    """
    from . import read_connection
    try:
        with read_connection.media_handle(writer=True) as db:
            db.execute('BEGIN IMMEDIATE')
            files=files_for(db,jid)
            if path not in files:db.rollback();return 'pending'
            index=files.index(path)
            item=db.execute('SELECT * FROM media_probe_jobs WHERE job_id=?',(jid,)).fetchone()
            if item:
                failure=db.execute('SELECT 1 FROM media_probe_failures WHERE job_id=? AND path=? AND version=?',(jid,path,version or 'unavailable')).fetchone()
                if failure:db.rollback();return 'failed'
                if not item['finished'] and item['cursor']<=index:
                    db.execute('UPDATE media_probe_jobs SET priority=100 WHERE job_id=? AND priority<100',(jid,));db.commit();return 'pending'
            db.execute('''INSERT INTO media_probe_jobs(job_id) VALUES(?) ON CONFLICT(job_id) DO UPDATE SET
                generation=generation+1,cursor=0,attempts=0,retry_at=0,finished=0,error_count=0,priority=100''',(jid,))
            db.commit();return 'pending'
    except sqlite3.OperationalError:
        return 'pending'


def retry_file(db,jid,path,version):
    if path not in files_for(db,jid):raise ValueError('媒体文件已变化，请刷新')
    failure=db.execute('SELECT 1 FROM media_probe_failures WHERE job_id=? AND path=? AND version=?',(jid,path,version)).fetchone()
    item=db.execute('SELECT finished FROM media_probe_jobs WHERE job_id=?',(jid,)).fetchone()
    if not failure and item and not item['finished']:return False
    db.execute('DELETE FROM media_probe_failures WHERE job_id=? AND path=? AND version=?',(jid,path,version))
    db.execute('''INSERT INTO media_probe_jobs(job_id) VALUES(?) ON CONFLICT(job_id) DO UPDATE SET
        generation=generation+1,cursor=0,attempts=0,retry_at=0,finished=0,error_count=0,priority=100''',(jid,))
    return True


def install_routes(app):
    def retry(jid):
        from flask import request
        from . import board,library,read_connection,thumbnail_access,transfers
        try:
            request.max_content_length=8192
            body=request.get_json(silent=True)
            if (not isinstance(body,dict) or set(body)!={'n','file_version'} or type(body['n'])is not int or body['n']<0
                    or not isinstance(body['file_version'],str) or not re.fullmatch('[0-9a-f]{64}',body['file_version'])):
                raise ValueError('媒体重试参数无效')
            transfers.context();row,stamp=thumbnail_access.check(jid,False)
            items=library.playable({'files':json.loads(row['files'] or '[]')})
            if body['n']>=len(items):raise transfers.PageChanged('媒体文件已变化，请刷新')
            path=items[body['n']]['path']
            with media_metadata.source_file(path) as source:
                if source['version']!=body['file_version']:raise transfers.PageChanged('媒体文件版本已变化，请刷新')
                media_metadata.ensure_unchanged(source,path)
                with board.mutation() as db,read_connection.using(db):
                    current,fresh=thumbnail_access.authorize(db,jid,False)
                    if fresh!=stamp or current['files']!=row['files']:raise transfers.PageChanged('媒体访问范围已变化，请刷新')
                    queued=retry_file(db,jid,path,source['version'])
                    transfers.context();thumbnail_access.authorize(db,jid,False)
            return thumbnail_access.finish(transfers.reply(metadata_state='pending',queued=queued),jid,stamp,False)
        except PermissionError:return thumbnail_access.denied()
        except transfers.PageChanged as error:return transfers.reply(error=str(error),refresh_required=True),409
        except (ValueError,media_metadata.MediaMetadataError):return transfers.reply(error='媒体重试参数或文件无效，请刷新'),400
        except sqlite3.OperationalError:return transfers.reply(error='媒体任务暂时繁忙，请稍后重试'),503
    app.add_url_rule('/api/jobs/<int:jid>/media-metadata/retry',view_func=retry,endpoint='media_metadata_retry',methods=['POST'])


def work_one(db,stop=None):
    """One file per work unit; probe outside a write transaction or shared lock."""
    if stop is not None and stop.is_set():return False
    item=db.execute('SELECT * FROM media_probe_jobs WHERE finished=0 AND retry_at<=? ORDER BY priority DESC,retry_at,job_id LIMIT 1',(time.time(),)).fetchone()
    if not item:return False
    jid,generation,index=item['job_id'],item['generation'],item['cursor']
    files=files_for(db,jid)
    if index>=len(files):
        if not files:db.execute('DELETE FROM media_probe_failures WHERE job_id=?',(jid,))
        db.execute('UPDATE media_probe_jobs SET finished=1,updated=? WHERE job_id=? AND generation=?',(time.time(),jid,generation));db.commit();return True
    path=files[index];version=None;data=None;probe=None;prepared=None;error=None;known_failure=False
    try:
        with media_metadata.source_file(path) as source:version=source['version']
        data=media_metadata.cached(db,path)
        if data is None:
            known=db.execute('SELECT error FROM media_probe_failures WHERE job_id=? AND path=? AND version=?',(jid,path,version)).fetchone()
            if known:error=known['error'];known_failure=True
            else:
                version,probe=media_metadata.inspect_file(path,expected_version=version,stop=stop)
                prepared=media_metadata.prepare(path,version,probe)
                data={'file_version':version,**prepared['data']}
        if error is None:
            with media_metadata.source_file(path) as source:
                if source['version']!=version:raise media_metadata.MediaMetadataError('source_changed')
                mtime=media_metadata.file_stat(source).st_mtime
    except media_metadata.MediaMetadataError as failure:
        error=str(failure)
        if error=='probe_cancelled':return False
        known_failure=bool(db.execute('SELECT 1 FROM media_probe_failures WHERE job_id=? AND path=? AND version=?',(jid,path,version or 'unavailable')).fetchone())
    if stop is not None and stop.is_set():return False
    db.execute('BEGIN IMMEDIATE')
    try:
        live=db.execute('SELECT * FROM media_probe_jobs WHERE job_id=?',(jid,)).fetchone()
        if not live or live['generation']!=generation or live['cursor']!=index:
            db.rollback();return True
        current=files_for(db,jid)
        if index>=len(current) or current[index]!=path:
            db.execute('UPDATE media_probe_jobs SET generation=generation+1,cursor=0,attempts=0,retry_at=0,finished=0,error_count=0 WHERE job_id=?',(jid,))
            db.commit();return True
        if stop is not None and stop.is_set():db.rollback();return False
        if index==0:db.execute('DELETE FROM media_probe_failures WHERE job_id=? AND path NOT IN (SELECT value FROM json_each(?))',(jid,json.dumps(current)))
        if error is None:
            if prepared is not None:data=media_metadata.store(db,prepared)
            video=next(iter(data['video']),{})
            # A statement-level UPSERT can override the pending-library trigger's
            # conflict policy. Under this write lock, skip identical probes and
            # use the same REPLACE operation as the foreground metadata cache.
            values = (mtime, data['duration'], video.get('codec'))
            previous = db.execute('SELECT mtime,duration,vcodec FROM probes WHERE path=?',(path,)).fetchone()
            if previous is None or tuple(previous) != values:
                db.execute('INSERT OR REPLACE INTO probes(path,mtime,duration,vcodec) VALUES(?,?,?,?)',
                           (path, *values))
        now=time.time()
        if error is not None:
            attempts=item['attempts']+1
            if attempts<3 and not known_failure:
                db.execute('UPDATE media_probe_jobs SET attempts=?,retry_at=?,updated=? WHERE job_id=?',(attempts,now+5*attempts,now,jid));db.commit();return True
            db.execute('INSERT OR REPLACE INTO media_probe_failures VALUES(?,?,?,?,?,?,?)',(jid,generation,index,path,version or 'unavailable',error,now))
            db.execute('DELETE FROM media_probe_failures WHERE job_id=? AND path=? AND rowid NOT IN (SELECT rowid FROM media_probe_failures WHERE job_id=? AND path=? ORDER BY updated DESC LIMIT 2)',(jid,path,jid,path))
            db.execute('UPDATE media_probe_jobs SET error_count=error_count+1 WHERE job_id=?',(jid,))
        db.execute('UPDATE media_probe_jobs SET cursor=cursor+1,attempts=0,retry_at=0,updated=? WHERE job_id=?',(now,jid))
        if stop is not None and stop.is_set():db.rollback();return False
        db.commit();return True
    except BaseException:db.rollback();raise


def _run(stop):
    from . import resource_budget
    core.STATE.mkdir(parents=True,exist_ok=True)
    with open(core.STATE/'media-probe.lock','a') as lease:
        while not stop.is_set():
            try:fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:stop.wait(1)
        if stop.is_set():return
        db=sqlite3.connect(Path(core.DB_PATH).resolve().as_uri()+'?mode=rw',uri=True,timeout=.2);db.row_factory=sqlite3.Row
        db.execute('PRAGMA cache_size=-2048')
        try:
            while not stop.is_set():
                try:
                    if resource_budget.defer_nonurgent('probe'):stop.wait(1);continue
                    backfill(db);worked=work_one(db,stop)
                except sqlite3.OperationalError:db.rollback();worked=False
                stop.wait(.2 if worked else 1)
        finally:db.close()


def start_background(stop=None):
    global _thread
    with _lock:
        if _thread and _thread.is_alive():return _thread
        _thread=threading.Thread(target=_run,args=(stop if stop is not None else threading.Event(),),daemon=True,name='media-metadata')
        _thread.start();return _thread

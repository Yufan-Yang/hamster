"""Rebuildable media facts; filesystem work stays in bounded background batches."""
import json
from pathlib import Path
import threading

from . import core, read_connection


def install(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS library_fact_state(id INTEGER PRIMARY KEY CHECK(id=1),
        revision INTEGER NOT NULL DEFAULT 0,cursor INTEGER NOT NULL DEFAULT 0,ready INTEGER NOT NULL DEFAULT 0,initialized INTEGER NOT NULL DEFAULT 0);
    INSERT OR IGNORE INTO library_fact_state(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS library_query_text_state(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL DEFAULT 0);
    INSERT OR IGNORE INTO library_query_text_state(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS library_fact_pending(job_id INTEGER PRIMARY KEY,version INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS library_fact_paths(job_id INTEGER NOT NULL,path TEXT NOT NULL,PRIMARY KEY(job_id,path));
    CREATE INDEX IF NOT EXISTS library_fact_path ON library_fact_paths(path,job_id);
    CREATE TABLE IF NOT EXISTS library_facts(job_id INTEGER PRIMARY KEY,title TEXT,title_key TEXT,
        author TEXT,author_key TEXT,kind TEXT,source TEXT,added REAL,duration REAL,size INTEGER,tags TEXT);
    CREATE INDEX IF NOT EXISTS library_facts_title ON library_facts(title_key,job_id);
    CREATE INDEX IF NOT EXISTS library_facts_duration ON library_facts(duration,job_id);
    CREATE INDEX IF NOT EXISTS library_facts_size ON library_facts(size,job_id);
    CREATE INDEX IF NOT EXISTS library_facts_added ON library_facts(added,job_id);
    CREATE INDEX IF NOT EXISTS library_facts_author ON library_facts(author_key,title_key,job_id);
    CREATE TRIGGER IF NOT EXISTS library_facts_insert AFTER INSERT ON jobs BEGIN
        UPDATE library_fact_state SET revision=revision+1,ready=0 WHERE id=1;
        INSERT OR REPLACE INTO library_fact_pending SELECT new.id,revision FROM library_fact_state;
    END;
    CREATE TRIGGER IF NOT EXISTS library_facts_delete AFTER DELETE ON jobs BEGIN
        UPDATE library_fact_state SET revision=revision+1,ready=0 WHERE id=1;
        DELETE FROM library_facts WHERE job_id=old.id OR job_id IN (SELECT id FROM jobs WHERE ref=old.id);
        DELETE FROM library_fact_pending WHERE job_id=old.id;
        DELETE FROM library_fact_paths WHERE job_id=old.id;
        INSERT OR REPLACE INTO library_fact_pending SELECT jobs.id,revision FROM jobs,library_fact_state WHERE jobs.ref=old.id;
    END;
    CREATE TRIGGER IF NOT EXISTS library_facts_update AFTER UPDATE OF title,kind,source,created,files,analysis,ref,status,owner,thumb ON jobs
    WHEN old.title IS NOT new.title OR old.kind IS NOT new.kind OR old.source IS NOT new.source
      OR old.created IS NOT new.created OR old.files IS NOT new.files OR old.analysis IS NOT new.analysis
      OR old.ref IS NOT new.ref OR old.status IS NOT new.status OR old.owner IS NOT new.owner OR old.thumb IS NOT new.thumb BEGIN
        UPDATE library_fact_state SET revision=revision+1,ready=0 WHERE id=1;
        DELETE FROM library_facts WHERE job_id=new.id OR job_id IN (SELECT id FROM jobs WHERE ref=new.id);
        INSERT OR REPLACE INTO library_fact_pending SELECT new.id,revision FROM library_fact_state;
        INSERT OR REPLACE INTO library_fact_pending SELECT jobs.id,revision FROM jobs,library_fact_state WHERE jobs.ref=new.id;
    END;
    CREATE TRIGGER IF NOT EXISTS library_facts_watch_insert AFTER INSERT ON watch BEGIN
        UPDATE library_fact_state SET revision=revision+1 WHERE id=1;
    END;
    CREATE TRIGGER IF NOT EXISTS library_facts_watch_delete AFTER DELETE ON watch BEGIN
        UPDATE library_fact_state SET revision=revision+1 WHERE id=1;
    END;
    CREATE TRIGGER IF NOT EXISTS library_facts_watch_update AFTER UPDATE OF pos,done ON watch
    WHEN COALESCE(old.done,0)!=COALESCE(new.done,0) OR (COALESCE(old.pos,0)>0)!=(COALESCE(new.pos,0)>0) BEGIN
        UPDATE library_fact_state SET revision=revision+1 WHERE id=1;
    END;
    ''')
    for event,row,condition in [('INSERT','new',"new.kind='job'"),('DELETE','old',"old.kind='job'"),
                                ('UPDATE','new',"(old.kind='job' OR new.kind='job') AND (old.text IS NOT new.text OR old.ref IS NOT new.ref OR old.kind IS NOT new.kind)")]:
        db.executescript(f'''CREATE TRIGGER IF NOT EXISTS library_query_text_seg_{event.lower()}
            AFTER {event} ON seg WHEN {condition} BEGIN
                UPDATE library_query_text_state SET revision=revision+1 WHERE id=1;
            END;''')
    db.executescript('''CREATE TRIGGER IF NOT EXISTS library_query_text_job_update
        AFTER UPDATE OF transcript,url ON jobs WHEN old.transcript IS NOT new.transcript OR old.url IS NOT new.url BEGIN
            UPDATE library_query_text_state SET revision=revision+1 WHERE id=1;
        END;''')
    # Subtitle additions/removals change query membership but never do file I/O.
    for event,row,condition in [
        ('INSERT','new',"NOT EXISTS(SELECT 1 FROM seg WHERE kind='job' AND ref=new.ref AND id!=new.id)"),
        ('DELETE','old',"NOT EXISTS(SELECT 1 FROM seg WHERE kind='job' AND ref=old.ref)"),
        ('UPDATE','new',"old.kind IS NOT new.kind OR old.ref IS NOT new.ref")]:
        db.executescript(f'''CREATE TRIGGER IF NOT EXISTS library_facts_seg_{event.lower()}
            AFTER {event} ON seg WHEN ({row}.kind='job'{" OR old.kind='job'" if event=='UPDATE' else ''}) AND ({condition}) BEGIN
                UPDATE library_fact_state SET revision=revision+1 WHERE id=1;
            END;''')
    for event,row in [('INSERT','new'),('UPDATE','new'),('DELETE','old')]:
        when=" AND (old.duration IS NOT new.duration OR old.mtime IS NOT new.mtime OR old.path IS NOT new.path)" if event=='UPDATE' else ''
        paths=f'path={row}.path'+(' OR path=old.path' if event=='UPDATE' else '')
        db.executescript(f'''CREATE TRIGGER IF NOT EXISTS library_facts_probe_{event.lower()}
            AFTER {event} ON probes WHEN EXISTS(SELECT 1 FROM library_fact_paths WHERE {paths}) {when} BEGIN
                UPDATE library_fact_state SET revision=revision+1,ready=0 WHERE id=1;
                DELETE FROM library_facts WHERE job_id IN (SELECT job_id FROM library_fact_paths WHERE {paths});
                INSERT OR REPLACE INTO library_fact_pending SELECT job_id,revision FROM library_fact_paths,library_fact_state WHERE {paths};
            END;''')


    # Web and worker may initialize an older database concurrently. Serialize
    # the schema check before ALTER, and retain the first completed backfill.
    db.execute('BEGIN IMMEDIATE')
    try:
        columns={row[1] for row in db.execute('PRAGMA table_info(library_fact_state)')}
        if 'initialized' not in columns:db.execute('ALTER TABLE library_fact_state ADD COLUMN initialized INTEGER NOT NULL DEFAULT 0')
        db.execute('UPDATE library_fact_state SET initialized=1 WHERE ready=1 AND initialized=0')
        db.commit()
    except BaseException:db.rollback();raise


def state():
    return dict(core.q('SELECT * FROM library_fact_state WHERE id=1',one=True))


def _number(value):
    import math
    return value if type(value) in (int,float) and math.isfinite(value) and value>=0 else None


def _facts(row,source,db):
    def parse(value,fallback,kind):
        try:result=json.loads(value or '')
        except (ValueError,TypeError):return fallback
        return result if isinstance(result,kind) else fallback
    analysis=parse(source['analysis'],{},dict)
    own=parse(row['analysis'],{},dict)
    title=own.get('title') or row['title'] or analysis.get('title') or source['title'] or ''
    author=own.get('creator') or analysis.get('creator') or None
    if not isinstance(title,str):title=''
    if not isinstance(author,str) or not author.strip():author=None
    from .diagnostics import redact
    title=redact(title)[:512]
    author=redact(author)[:200] if author else None
    files=parse(source['files'],[],list)
    files=list(dict.fromkeys(value for value in files if isinstance(value,str)))
    media=[]
    root=core.MEDIA.resolve()
    for value in files if isinstance(files,list) else []:
        if not isinstance(value,str):continue
        path=Path(value)
        if path.suffix.lower() not in core.VIDEO_EXT | core.AUDIO_EXT:continue
        try:
            # Only inspect the configured managed media root. Unindexed or
            # unsupported paths stay unknown; a query never follows them.
            if not path.resolve().is_relative_to(root):continue
            stat=path.stat()
            if not path.is_file():continue
            probe=db.execute('SELECT duration FROM probes WHERE path=? AND mtime=?',(str(path),stat.st_mtime)).fetchone()
            media.append((stat.st_size,_number(probe['duration']) if probe else None,path.suffix.lower()))
        except OSError:continue
    expected=sum(isinstance(value,str) and Path(value).suffix.lower() in core.VIDEO_EXT | core.AUDIO_EXT for value in files) if isinstance(files,list) else 0
    complete=bool(expected) and len(media)==expected
    duration=sum(item[1] for item in media) if complete and all(item[1] is not None for item in media) else None
    size=sum(item[0] for item in media) if complete else None
    kind='video' if any(item[2] in core.VIDEO_EXT for item in media) else 'audio' if media else 'unknown'
    if kind=='unknown' and (own.get('library') or analysis.get('library')) in ('Videos','TV','Movies'):kind='video'
    tags=own.get('tags',analysis.get('tags',[]))
    tags=sorted({tag.strip().casefold()[:120] for tag in tags if isinstance(tag,str) and tag.strip()})[:50] if isinstance(tags,list) else []
    return (row['id'],title,title.casefold(),author,author.casefold() if author else None,kind,redact(row['source'])[:200] if row['source'] else None,row['created'],duration,size,json.dumps(tags,ensure_ascii=False))


def build_batch(limit=25):
    if type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid facts batch size')
    compiled=[]
    with read_connection.snapshot() as db:
        before=state()
        backlog=db.execute('SELECT id FROM jobs WHERE id>? ORDER BY id LIMIT ?',(before['cursor'],limit)).fetchall()
        pending=db.execute('SELECT job_id FROM library_fact_pending ORDER BY version,job_id LIMIT ?',(limit,)).fetchall()
        ids=sorted({r['id'] for r in backlog}|{r['job_id'] for r in pending})
        for ident in ids:
            columns='id,ref,analysis,title,files,kind,source,created,status'
            row=db.execute('SELECT '+columns+' FROM jobs WHERE id=?',(ident,)).fetchone()
            if not row:continue
            version=db.execute('SELECT version FROM library_fact_pending WHERE job_id=?',(ident,)).fetchone()
            source=db.execute('SELECT '+columns+' FROM jobs WHERE id=?',(row['ref'],)).fetchone() if row['ref'] else row
            if source is None:source=row
            try:paths=json.loads(source['files'] or '[]')
            except (ValueError,TypeError):paths=[]
            paths=sorted({value for value in paths if isinstance(value,str)}) if isinstance(paths,list) else []
            compiled.append((_facts(row,source,db),version['version'] if version else None,paths))
    if not compiled and before['ready']:
        return 0
    with core.db_lock:
        db=core.DB;db.execute('BEGIN IMMEDIATE')
        try:
            published=0
            for values,version,paths in compiled:
                live=db.execute('SELECT version FROM library_fact_pending WHERE job_id=?',(values[0],)).fetchone()
                if (live['version'] if live else None)!=version or not db.execute('SELECT 1 FROM jobs WHERE id=?',(values[0],)).fetchone():continue
                db.execute('INSERT OR REPLACE INTO library_facts VALUES('+','.join('?'*11)+')',values)
                published+=1
                db.execute('DELETE FROM library_fact_paths WHERE job_id=?',(values[0],))
                db.executemany('INSERT INTO library_fact_paths VALUES(?,?)',[(values[0],path) for path in paths])
                db.execute('DELETE FROM library_fact_pending WHERE job_id=?',(values[0],))
            cursor=max([before['cursor']]+[r['id'] for r in backlog])
            complete='NOT EXISTS(SELECT 1 FROM library_fact_pending) AND NOT EXISTS(SELECT 1 FROM jobs WHERE id>?)'
            db.execute('UPDATE library_fact_state SET cursor=MAX(cursor,?),ready='+complete+',initialized=initialized OR ('+complete+'),revision=revision+? WHERE id=1',(cursor,cursor,cursor,int(published>0)))
            db.commit()
        except BaseException:db.rollback();raise
    return len(compiled)


_started=set()
_lock=threading.Lock()


def start_background(stop_event=None):
    path=str(core.DB_PATH);stop=stop_event or threading.Event()
    with _lock:
        if path in _started:return None
        _started.add(path)
    def run():
        try:
            while not stop.is_set():
                try:
                    if not state()['ready']:build_batch()
                except Exception as error:core.app.logger.warning('library_facts_retry error=%s',type(error).__name__)
                stop.wait(1)
        finally:
            with _lock:_started.discard(path)
    thread=threading.Thread(target=run,name='library-facts',daemon=True);thread.start();return thread

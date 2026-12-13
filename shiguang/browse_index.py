"""Rebuildable library grouping/sort projection, maintained outside request handlers."""
import hashlib
import json
import threading
import time

from . import core, read_connection, series


def install(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS browse_state(
        id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL DEFAULT 0,
        generation INTEGER NOT NULL DEFAULT 0, cursor INTEGER NOT NULL DEFAULT 0,
        ready INTEGER NOT NULL DEFAULT 0);
    INSERT OR IGNORE INTO browse_state(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS browse_pending(job_id INTEGER PRIMARY KEY,version INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS browse_pending_version ON browse_pending(version,job_id);
    CREATE TABLE IF NOT EXISTS browse_items(
        job_id INTEGER PRIMARY KEY,owner TEXT,source TEXT,status TEXT,unit_key TEXT NOT NULL,
        series TEXT NOT NULL,series_key TEXT NOT NULL,category TEXT NOT NULL,
        added REAL,published,title TEXT COLLATE NOCASE,author TEXT COLLATE NOCASE,author_empty INTEGER);
    CREATE INDEX IF NOT EXISTS browse_owner_added ON browse_items(owner,status,added DESC,job_id DESC);
    CREATE INDEX IF NOT EXISTS browse_owner_title ON browse_items(owner,status,title COLLATE NOCASE,job_id DESC);
    CREATE INDEX IF NOT EXISTS browse_owner_published ON browse_items(owner,status,published DESC,job_id DESC);
    CREATE INDEX IF NOT EXISTS browse_owner_author ON browse_items(owner,status,author_empty,author COLLATE NOCASE,title COLLATE NOCASE,job_id DESC);
    CREATE INDEX IF NOT EXISTS browse_unit ON browse_items(unit_key,job_id);
    CREATE TRIGGER IF NOT EXISTS browse_job_insert AFTER INSERT ON jobs BEGIN
        UPDATE browse_state SET revision=revision+1,ready=0 WHERE id=1;
        INSERT OR REPLACE INTO browse_pending SELECT new.id,revision FROM browse_state WHERE id=1;
    END;
    CREATE TRIGGER IF NOT EXISTS browse_job_delete AFTER DELETE ON jobs BEGIN
        DELETE FROM browse_items WHERE job_id=old.id;
        DELETE FROM browse_pending WHERE job_id=old.id;
        UPDATE browse_state SET revision=revision+1,ready=0 WHERE id=1;
    END;
    CREATE TRIGGER IF NOT EXISTS browse_job_update AFTER UPDATE OF owner,source,status,title,analysis,created,key ON jobs
    WHEN old.owner IS NOT new.owner OR old.source IS NOT new.source OR old.status IS NOT new.status
         OR old.title IS NOT new.title OR old.analysis IS NOT new.analysis OR old.created IS NOT new.created OR old.key IS NOT new.key
    BEGIN
        UPDATE browse_state SET revision=revision+1,ready=0 WHERE id=1;
        INSERT OR REPLACE INTO browse_pending SELECT new.id,revision FROM browse_state WHERE id=1;
    END;
    ''')
    db.executescript("""
    CREATE TABLE IF NOT EXISTS browse_access(owner TEXT PRIMARY KEY,revision INTEGER NOT NULL);
    CREATE TRIGGER IF NOT EXISTS browse_access_delete AFTER DELETE ON jobs BEGIN
        INSERT INTO browse_access VALUES(COALESCE(old.owner,''),1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
        INSERT INTO browse_access VALUES('*',1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
    END;
    CREATE TRIGGER IF NOT EXISTS browse_access_owner AFTER UPDATE OF owner ON jobs WHEN old.owner IS NOT new.owner BEGIN
        INSERT INTO browse_access VALUES(COALESCE(old.owner,''),1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
        INSERT INTO browse_access VALUES('*',1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
    END;
    CREATE TRIGGER IF NOT EXISTS browse_access_cancel AFTER UPDATE OF status ON jobs
    WHEN new.status='cancelled' AND old.status IS NOT new.status BEGIN
        INSERT INTO browse_access VALUES(COALESCE(old.owner,''),1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
        INSERT INTO browse_access VALUES('*',1) ON CONFLICT(owner) DO UPDATE SET revision=revision+1;
    END;
    """)
    for table, events, condition in (
        ('subs', ('INSERT', 'UPDATE', 'DELETE'), ''),
        ('kv', ('INSERT', 'UPDATE', 'DELETE'), "{row}.k GLOB 'native-series:v1:*' OR {row}.k GLOB 'bili-download-group:*' OR {row}.k GLOB 'bili-multipart:*'"),
    ):
        for event in events:
            row = 'old' if event == 'DELETE' else 'new'
            when = 'WHEN (' + condition.format(row=row) + ')' if condition else ''
            if event == 'UPDATE':
                changed = 'old.v IS NOT new.v' if table == 'kv' else (
                    'old.name IS NOT new.name OR old.platform IS NOT new.platform OR old.key IS NOT new.key OR old.owner IS NOT new.owner')
                when += (' AND (' if when else 'WHEN (') + changed + ')'
            db.executescript(f'''CREATE TRIGGER IF NOT EXISTS browse_{table}_{event.lower()}
                AFTER {event} ON {table} {when} BEGIN
                    UPDATE browse_state SET revision=revision+1,generation=generation+1,cursor=0,ready=0 WHERE id=1;
                END;''')


def state():
    return dict(core.q('SELECT * FROM browse_state WHERE id=1', one=True))


def build_batch(limit=100):
    """Compile a bounded snapshot, then publish only if source versions still match."""
    from . import native_series
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('invalid projection batch size')
    with read_connection.snapshot():
        before = state()
        backfill = core.q('SELECT id FROM jobs WHERE id>? ORDER BY id LIMIT ?', (before['cursor'], limit))
        pending = core.q('SELECT job_id FROM browse_pending ORDER BY version,job_id LIMIT ?', (limit,))
        ids = sorted({r['id'] for r in backfill} | {r['job_id'] for r in pending})
        jobs = []
        if ids:
            fields = ('library', 'folder', 'show', 'title', 'creator', 'published')
            analysis = 'json_object(' + ','.join("'"+k+"',json_extract(analysis,'$."+k+"')" for k in fields) + ')'
            rows = core.q('SELECT id,owner,source,status,title,created,'+analysis+' analysis,'
                          '(SELECT version FROM browse_pending WHERE job_id=jobs.id) pending_version '
                          'FROM jobs WHERE id IN (SELECT value FROM json_each(?))', (json.dumps(ids),))
            jobs = [{**dict(r), 'analysis': json.loads(r['analysis'])} for r in rows]
        subscriptions = {f"sub:{r['id']}": dict(r) for r in core.q('SELECT id,owner,name,platform FROM subs')}
        native_series.attach(jobs)
        compiled = []
        for job in jobs:
            analysis = job['analysis']
            sub = subscriptions.get(job['source'])
            scoped_subs = {job['source']: sub} if sub and sub['owner'] == job['owner'] else {}
            name = series.series_name(job, scoped_subs)
            identity = series.series_identity(job, scoped_subs) if name else ''
            unit = hashlib.sha256(json.dumps([job['owner'], 'series' if identity else 'job', identity or job['id']]).encode()).hexdigest()
            category = (analysis.get('folder') or 'Other') if analysis.get('library') == 'Videos' else analysis.get('library') or 'Other'
            title = analysis.get('title') if analysis.get('title') is not None else job['title'] or ''
            author = analysis.get('creator') or ''
            compiled.append((job['id'],job['owner'],job['source'],job['status'],unit,name,identity,category,
                             job['created'],analysis.get('published'),title,author,int(author == ''),job['pending_version']))
    with core.db_lock:
        db = core.DB
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute('SELECT generation FROM browse_state WHERE id=1').fetchone()[0] != before['generation']:
                db.rollback()
                return 0
            count = 0
            for values in compiled:
                current = db.execute('SELECT version FROM browse_pending WHERE job_id=?', (values[0],)).fetchone()
                if (current[0] if current else None) != values[-1] or not db.execute('SELECT 1 FROM jobs WHERE id=?', (values[0],)).fetchone():
                    continue
                db.execute('INSERT OR REPLACE INTO browse_items VALUES('+','.join('?'*13)+')', values[:-1])
                db.execute('DELETE FROM browse_pending WHERE job_id=?', (values[0],))
                count += 1
            cursor = max([before['cursor']] + [r['id'] for r in backfill])
            db.execute('UPDATE browse_state SET cursor=? WHERE id=1', (cursor,))
            db.execute('UPDATE browse_state SET ready=NOT EXISTS(SELECT 1 FROM browse_pending) '
                       'AND NOT EXISTS(SELECT 1 FROM jobs WHERE id>?) WHERE id=1', (cursor,))
            db.commit()
            return count
        except BaseException:
            db.rollback()
            raise


_started = set()
_start_lock = threading.Lock()


def start_background(stop_event=None):
    path = str(core.DB_PATH)
    stop_event = stop_event or threading.Event()
    with _start_lock:
        if path in _started:
            return None
        _started.add(path)
    def run():
        delay = 1
        try:
            while not stop_event.is_set():
                try:
                    from . import resource_budget
                    if resource_budget.defer_nonurgent('browse'):
                        stop_event.wait(5)
                        continue
                    build_batch()
                    delay = 1
                    stop_event.wait(2 if state()['ready'] else .25)
                except Exception as error:
                    core.app.logger.warning('browse_index_retry error=%s', type(error).__name__)
                    stop_event.wait(delay)
                    delay = min(60, delay*2)
        finally:
            with _start_lock:
                _started.discard(path)
    thread = threading.Thread(target=run, name='library-browse-index', daemon=True)
    thread.start()
    return thread


class CursorError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def page(*, owner, admin, hidden, reveal, access, sort='added', cursor='', limit=30, category='', source='', members_of=None):
    """Choose visible display units in SQL. A large series contributes one row."""
    from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
    orders = {
        'added': [('COALESCE(added,-1e300)', 'DESC', False), ('job_id', 'DESC', False)],
        'published': [('published IS NULL', 'ASC', False), ('COALESCE(published,0)', 'DESC', False), ('job_id','DESC',False)],
        'title': [('title', 'ASC', True), ('job_id', 'DESC', False)],
        'author': [('author_empty','ASC',False), ('author','ASC',True), ('title','ASC',True), ('job_id','DESC',False)],
    }
    if sort not in orders or type(limit) is not int or not 1 <= limit <= 100:
        raise CursorError('分页参数无效', 400)
    current = state()
    if not current['ready']:
        if cursor:
            raise CursorError('片库已更新，请重新加载')
        return None
    unit = None
    if members_of is not None:
        if type(members_of) is not int or members_of <= 0 or members_of in hidden:
            raise CursorError('找不到这个合集', 404)
        match = core.q("SELECT unit_key FROM browse_items WHERE job_id=? AND status='done'" +
                       ('' if admin else ' AND owner=?'), (members_of,) if admin else (members_of,owner), one=True)
        if not match:
            raise CursorError('找不到这个合集', 404)
        unit = match['unit_key']
    permission = core.q('SELECT revision FROM browse_access WHERE owner=?', ('*' if admin else owner,), one=True)
    permission_revision = permission['revision'] if permission else 0
    fingerprint = hashlib.sha256(json.dumps([owner, bool(admin), bool(reveal), sorted(hidden), access, category, source, unit, permission_revision],
                                            sort_keys=True).encode()).hexdigest()
    serializer = URLSafeTimedSerializer(core.app.secret_key, salt='library-browse-v1')
    position = None
    if cursor:
        if not isinstance(cursor, str) or len(cursor) > 4096:
            raise CursorError('分页标识无效', 400)
        try:
            saved = serializer.loads(cursor, max_age=3600)
        except (BadSignature, SignatureExpired):
            raise CursorError('分页标识已失效，请重新加载') from None
        if not isinstance(saved, dict) or saved.get('scope') != fingerprint:
            raise CursorError('访问范围已变化，请重新加载', 403)
        if saved.get('revision') != current['revision'] or saved.get('sort') != sort:
            raise CursorError('片库或排序已变化，请重新加载')
        anchor = saved.get('anchor')
        if type(anchor) is not int or anchor <= 0:
            raise CursorError('分页标识无效',400)
        columns = ','.join(expression+f' AS k{i}' for i,(expression,_,_) in enumerate(orders[sort]))
        row = core.q('SELECT '+columns+' FROM browse_items WHERE job_id=?',(anchor,),one=True)
        if not row:
            raise CursorError('分页标识已失效，请重新加载')
        position = [row[f'k{i}'] for i in range(len(orders[sort]))]
    where, args = ["status='done'"], []
    if not admin:
        where.append('owner=?'); args.append(owner)
    if hidden:
        where.append('job_id NOT IN (SELECT value FROM json_each(?))'); args.append(json.dumps(sorted(hidden)))
    if category:
        where.append('category=?'); args.append(category)
    if source:
        where.append('source=?'); args.append(source)
    if unit:
        where.append('unit_key=?'); args.append(unit)
    total = core.q('SELECT COUNT(*) n FROM browse_items WHERE '+' AND '.join(where), args, one=True)['n'] if unit else None
    keys = orders[sort]
    projected = ','.join(expression+f' AS k{i}' for i,(expression,_,_) in enumerate(keys))
    order = ','.join(f'k{i}'+(' COLLATE NOCASE' if nocase else '')+' '+direction for i,(_,direction,nocase) in enumerate(keys))
    after, after_args = '', []
    if position is not None:
        choices = []
        for i,(_,direction,nocase) in enumerate(keys):
            terms = []
            for j in range(i):
                terms.append(f'k{j}'+(' COLLATE NOCASE' if keys[j][2] else '')+' = ?')
                after_args.append(position[j])
            terms.append(f'k{i}'+(' COLLATE NOCASE' if nocase else '')+(' < ?' if direction == 'DESC' else ' > ?'))
            after_args.append(position[i])
            choices.append('('+' AND '.join(terms)+')')
        after = ' AND ('+' OR '.join(choices)+')'
    ranking = ('SELECT *,1 unit_count,1 rn FROM eligible' if unit else
               'SELECT *,COUNT(*) OVER(PARTITION BY unit_key) unit_count,'
               'ROW_NUMBER() OVER(PARTITION BY unit_key ORDER BY '+order+') rn FROM eligible')
    rows = core.q('WITH eligible AS (SELECT *,'+projected+' FROM browse_items WHERE '+' AND '.join(where)+'), '
                  'ranked AS ('+ranking+') SELECT * FROM ranked WHERE rn=1'+after+' ORDER BY '+order+' LIMIT ?',
                  (*args,*after_args,limit+1))
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if more and rows:
        next_cursor = serializer.dumps({'scope':fingerprint,'revision':current['revision'],'sort':sort,
                                        'anchor':rows[-1]['job_id']})
    return {'items':[dict(row) for row in rows], 'more':more, 'cursor':next_cursor,
            'revision':current['revision'], 'generation':current['generation'], 'scope':fingerprint, 'total':total}

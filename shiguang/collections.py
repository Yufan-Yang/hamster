"""Account-owned watch later and manually ordered library collections."""
from functools import wraps
import json
from pathlib import Path

from flask import g, request

from . import board, crawl, saved_search, web
from .core import AUDIO_EXT, VIDEO_EXT, app

LATER = '稍后看'
VISIBLE_JOB = """j.owner=:owner AND
    (j.id IN (SELECT value FROM json_each(:private_ids))) = :private"""
VISIBLE_LIST = 'c.owner=:owner AND (c.watch_later=1 OR c.private=:private)'
MAX_ID = 2**63 - 1


def _privacy():
    owner, private = saved_search._context()
    expected = request.headers.get('X-Expected-Private')
    if expected is not None and expected != str(int(private)):
        raise PermissionError('隐私视图已变化，请刷新后重试')
    return owner, private


def _scope(db, owner, private):
    # Read all classification inputs in the same transaction as the count or edit.
    hidden = crawl.hidden_source_job_ids(owner, query=db.execute)
    row = db.execute('SELECT ids,tags FROM privacy WHERE owner=?', (owner,)).fetchone()
    if row:
        hidden.update(json.loads(row['ids'] or '[]'))
        tags = json.loads(row['tags'] or '[]')
        if tags:
            aliases = db.execute("SELECT v FROM kv WHERE k='tag_aliases'").fetchone()
            aliases = json.loads(aliases['v']) if aliases else {}
            for job in db.execute("SELECT id,json_extract(analysis,'$.tags') tags FROM jobs WHERE owner=?", (owner,)):
                if web.hides_tags(json.loads(job['tags'] or '[]'), {'tags': tags}, aliases):
                    hidden.add(job['id'])
    return {'owner': owner, 'private': int(private), 'private_ids': json.dumps(sorted(hidden))}


def _api(fn):
    @wraps(fn)
    def handle(*args, **kwargs):
        try:
            owner, private = _privacy()
            request.max_content_length = 16384
            with board.mutation() as db:
                if g.user and not db.execute('SELECT 1 FROM devices WHERE id=? AND user=?', (g.device, g.user)).fetchone():
                    raise PermissionError('账号已变化，请刷新后重试')
                scope = _scope(db, owner, private)
                db.execute('INSERT INTO personal_collections(owner,name,watch_later) SELECT ?,?,1 '
                           'WHERE NOT EXISTS (SELECT 1 FROM personal_collections WHERE owner=? AND watch_later=1)',
                           (owner, LATER, owner))
                result = fn(db, scope, *args, **kwargs)
                saved_search._guard(owner, private, db)
            saved_search._guard(owner, private)
            return saved_search._reply(storage_owner=owner, **result)
        except ValueError as exc:
            return saved_search._reply(error=str(exc)), 400
        except LookupError as exc:
            return saved_search._reply(error=str(exc)), 404
        except PermissionError as exc:
            return saved_search._reply(error=str(exc)), 403
    return handle


def _list(db, scope, ident):
    if ident == 'later':
        condition = 'watch_later=1'
    elif _id(ident):
        condition = 'id=:ident'
    else:
        raise LookupError('找不到这个合集')
    row = db.execute(f'SELECT * FROM personal_collections c WHERE {VISIBLE_LIST} AND {condition}',
                     {**scope, 'ident': ident}).fetchone()
    if row is None:
        raise LookupError('找不到这个合集')
    return row


def _summary(row, count):
    return {'id': row['id'], 'name': row['name'], 'private': bool(row['private']),
            'watch_later': bool(row['watch_later']), 'count': count}


def _count(db, scope, ident):
    return db.execute(f'SELECT count(*) FROM personal_collection_items m JOIN jobs j ON j.id=m.job_id '
                      f'WHERE m.collection_id=:ident AND {VISIBLE_JOB}', {**scope, 'ident': ident}).fetchone()[0]


def _name():
    name = saved_search._name(saved_search._body({'name'})['name'])
    if name == LATER:
        raise ValueError('请为命名合集选择其他名称')
    return name


@app.get('/api/collections')
@_api
def api_collections(db, scope):
    bounded = 'limit' in request.args
    limit = int(request.args.get('limit','12'))
    offset = int(request.args.get('offset','0'))
    if not 1<=limit<=100 or not 0<=offset<=1000000000:
        raise ValueError('合集分页无效')
    nonempty = request.args.get('nonempty')=='1'
    rows = db.execute(f'SELECT c.id,c.name,c.private,c.watch_later,count(j.id) n FROM personal_collections c '
                      f'LEFT JOIN personal_collection_items m ON m.collection_id=c.id '
                      f'LEFT JOIN jobs j ON j.id=m.job_id AND {VISIBLE_JOB} WHERE {VISIBLE_LIST} '
                      'GROUP BY c.id '+('HAVING count(j.id)>0 ' if nonempty else '')+'ORDER BY c.watch_later DESC,c.id'+
                      (' LIMIT :limit OFFSET :offset' if bounded else ''),{**scope,'limit':limit+1,'offset':offset}).fetchall()
    return {'items': [_summary(row, row['n']) for row in (rows[:limit] if bounded else rows)],
            'more':bounded and len(rows)>limit}


@app.post('/api/collections')
@_api
def create(db, scope):
    name = _name()
    db.execute('INSERT OR IGNORE INTO personal_collections(owner,name,private) VALUES(:owner,:name,:private)',
               {**scope, 'name': name})
    row = db.execute('SELECT * FROM personal_collections WHERE owner=:owner AND private=:private AND name=:name',
                     {**scope, 'name': name}).fetchone()
    return {'item': _summary(row, _count(db, scope, row['id']))}


@app.get('/api/collections/<int:ident>')
@_api
def detail(db, scope, ident):
    row = _list(db, scope, ident)
    offset = saved_search._page_number('offset', 0, 0, 1_000_000_000)
    limit = saved_search._page_number('limit', 50, 1, 100)
    total = _count(db, scope, ident)
    jobs = db.execute(f"""SELECT j.id,COALESCE(NULLIF(json_extract(j.analysis,'$.title'),''),NULLIF(j.title,''),'未命名视频') title,
        j.status,j.files,w.done FROM personal_collection_items m JOIN jobs j ON m.job_id=j.id
        LEFT JOIN watch w ON w.owner=j.owner AND w.job_id=j.id WHERE m.collection_id=:ident AND {VISIBLE_JOB}
        ORDER BY m.position LIMIT :limit OFFSET :offset""", {**scope, 'ident': ident, 'limit': limit, 'offset': offset})
    items = [{'id': job['id'], 'title': job['title'], 'watched': bool(job['done']),
              'playable': job['status'] == 'done' and any(isinstance(p, str) and Path(p).suffix.lower() in VIDEO_EXT | AUDIO_EXT
                                                         for p in json.loads(job['files'] or '[]'))} for job in jobs]
    return {'collection': _summary(row, total), 'items': items, 'total': total, 'more': offset + len(items) < total}


@app.post('/api/collections/<int:ident>/rename')
@_api
def rename(db, scope, ident):
    row, name = _list(db, scope, ident), _name()
    if row['watch_later']:
        raise ValueError('稍后看的名称固定')
    changed = db.execute('UPDATE OR IGNORE personal_collections SET name=? WHERE id=?', (name, ident)).rowcount
    if not changed:
        raise ValueError('当前视图已有同名合集')
    return {'item': _summary(_list(db, scope, ident), _count(db, scope, ident))}


@app.post('/api/collections/<int:ident>/delete')
@_api
def delete(db, scope, ident):
    saved_search._body(set())
    if _list(db, scope, ident)['watch_later']:
        raise ValueError('稍后看需要保留')
    db.execute('DELETE FROM personal_collection_items WHERE collection_id=?', (ident,))
    db.execute('DELETE FROM personal_collections WHERE id=?', (ident,))
    return {'ok': True}


def _append(db, ident, pairs):
    start = db.execute('SELECT COALESCE(MAX(position),0) FROM personal_collection_items WHERE collection_id=?',
                       (ident,)).fetchone()[0]
    db.executemany('INSERT OR IGNORE INTO personal_collection_items(collection_id,job_id,trash_id,position) VALUES(?,?,?,?)',
                   ((ident, job, archived, start + n) for n, (job, archived) in enumerate(pairs, 1)))


def _reorder(db, scope, ident, ids, before):
    # Preserve the slots occupied by archived entries and the other privacy view.
    members = db.execute(f'SELECT m.job_id,m.position FROM personal_collection_items m JOIN jobs j ON j.id=m.job_id '
                         f'WHERE m.collection_id=:ident AND {VISIBLE_JOB} ORDER BY m.position', {**scope, 'ident': ident}).fetchall()
    existing = [row['job_id'] for row in members]
    selected = set(ids)
    if not selected.issubset(existing) or before is not None and before not in existing:
        raise LookupError('合集成员已变化，请刷新后重试')
    if before in selected:
        raise ValueError('排序目标不能属于已选项目')
    order = [jid for jid in existing if jid not in selected]
    pivot = len(order) if before is None else order.index(before)
    order[pivot:pivot] = ids
    db.executemany('UPDATE personal_collection_items SET position=? WHERE collection_id=? AND job_id=?',
                   ((row['position'], ident, jid) for row, jid in zip(members, order) if row['job_id'] != jid))


def _id(value):
    return type(value) is int and 0 < value <= MAX_ID


@app.post('/api/collections/<int:ident>/items')
@app.post('/api/collections/later/items', defaults={'ident': 'later'})
@_api
def edit_items(db, scope, ident):
    ident = _list(db, scope, ident)['id']
    body = saved_search._body({'action', 'job_ids'}, {'target_id', 'before_id'})
    action, ids = body['action'], body['job_ids']
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200 or not all(_id(jid) for jid in ids):
        raise ValueError('每次请选择 1–200 个视频')
    ids = list(dict.fromkeys(ids))
    args = {**scope, 'selected': json.dumps(ids), 'ident': ident}
    matching = 'IN (SELECT value FROM json_each(:selected))'
    known = db.execute(f'SELECT count(*) FROM jobs j WHERE {VISIBLE_JOB} AND j.id {matching}', args).fetchone()[0]
    if known != len(ids):
        raise LookupError('部分视频已移除或不可见，请刷新后重试')
    if action == 'reorder' and set(body) == {'action', 'job_ids', 'before_id'}:
        before = body['before_id']
        if before is not None and not _id(before):
            raise ValueError('排序位置无效')
        _reorder(db, scope, ident, ids, before)
    elif action == 'move' and set(body) == {'action', 'job_ids', 'target_id'} and _id(body['target_id']):
        target = _list(db, scope, body['target_id'])['id']
        if target == ident:
            raise ValueError('请选择其他目标合集')
        existing = db.execute(f'SELECT distinct job_id FROM personal_collection_items WHERE collection_id IN (:ident,:target) '
                              f'AND job_id {matching}', {**args, 'target': target}).fetchall()
        if len(existing) != len(ids):
            raise LookupError('合集成员已变化，请刷新后重试')
        _append(db, target, ((jid, None) for jid in ids))
        db.execute(f'DELETE FROM personal_collection_items WHERE collection_id=:ident AND job_id {matching}', args)
    elif action == 'add' and set(body) == {'action', 'job_ids'}:
        _append(db, ident, ((jid, None) for jid in ids))
    elif action == 'remove' and set(body) == {'action', 'job_ids'}:
        db.execute(f'DELETE FROM personal_collection_items WHERE collection_id=:ident AND job_id {matching}', args)
    else:
        raise ValueError('合集操作无效')
    return {'ok': True}


def move_owner(old, new):
    """Merge matching lists on sign-in, keeping the account order and archived references."""
    if old == new:
        return
    with board.mutation() as db:
        for row in db.execute('SELECT * FROM personal_collections WHERE owner=? ORDER BY id', (old,)).fetchall():
            target = db.execute('SELECT id FROM personal_collections WHERE owner=? AND private=? AND name=?',
                                (new, row['private'], row['name'])).fetchone()
            if target is None:
                db.execute('UPDATE personal_collections SET owner=? WHERE id=?', (new, row['id']))
            else:
                pairs = db.execute('SELECT job_id,trash_id FROM personal_collection_items WHERE collection_id=? ORDER BY position',
                                   (row['id'],)).fetchall()
                _append(db, target['id'], pairs)
                db.execute('DELETE FROM personal_collection_items WHERE collection_id=?', (row['id'],))
                db.execute('DELETE FROM personal_collections WHERE id=?', (row['id'],))

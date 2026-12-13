"""Reversible removal of standalone files within dedicated roots."""
import os
from pathlib import Path
import stat
import time
import uuid

from flask import g,jsonify
from . import core,file_browser,file_index,file_links,file_operations as ops,housekeeping,thumbnail_access

RETENTION=30*86400


def install(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS file_recycle(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, root TEXT NOT NULL, parent TEXT NOT NULL,
        name TEXT NOT NULL, original TEXT NOT NULL, expires REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS recycle_expiry_order ON file_recycle(expires,id);
    CREATE TABLE IF NOT EXISTS file_recycle_cursor(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), expires REAL NOT NULL, id TEXT NOT NULL);
    """)


def protected(db,root,node,original):
    if not file_links.can_read(db,root['owner'],node['id']):raise PermissionError()
    if db.execute('SELECT 1 FROM file_links WHERE file_id=?',(node['id'],)).fetchone():
        return True
    base=Path(root['path'])
    alias=core.MEDIA/base.relative_to(core.MEDIA.resolve())
    paths=[str(p/rel) for p in (base,alias) for rel in (node['rel'],original)]
    return housekeeping._referenced_elsewhere(paths,-1,db)


def check(db,root,ident,restore=False):
    if root['state']!='ready':raise ValueError('目录正在更新')
    node=db.execute('SELECT * FROM file_nodes WHERE root=? AND id=? AND state=? AND directory=0',
                    (root['id'],ident,'recycled' if restore else 'available')).fetchone()
    if not node:raise PermissionError()
    hidden,masked=file_links.visibility(db,root['owner'],root['id'])
    if ident in hidden or node['parent'] in hidden|masked:raise PermissionError()
    return node


def prepare(db,root,body):
    restore=body['kind']=='restore'
    ident=body.get('id')
    if not isinstance(ident,str):raise PermissionError()
    node=check(db,root,ident,restore)
    if node['version']!=body.get('version'):raise ValueError('文件版本已变化')
    if restore:
        item=db.execute('SELECT * FROM file_recycle WHERE id=? AND root=? AND owner=?',
                        (ident,root['id'],root['owner'])).fetchone()
        if not item:raise PermissionError()
        original=item['original']
        name=body.get('name') or item['name']
        if not isinstance(name,str) or name.strip()!=name or not file_index.allowed(name):
            raise ValueError('恢复名称无效')
    else:
        original=node['rel']
        name='.sg-trash-'+uuid.uuid4().hex
    if protected(db,root,node,original):raise ValueError('文件仍有关联，请从视频详情管理')
    with ops.parent(db,root,node['parent']) as (fd,folder):
        old=ops.entry(fd,node['name'])
        if not old or not stat.S_ISREG(old.st_mode) or old.st_nlink!=1 or file_index.version(old)!=node['version']:
            raise ValueError('原件已变化')
        rel=str(Path(folder)/name)
        if ops.entry(fd,name) or db.execute('SELECT 1 FROM file_nodes WHERE root=? AND rel=?',(root['id'],rel)).fetchone():
            raise ValueError('原位置已被占用，请更改恢复名称')
        return dict(kind=body['kind'],id=ident,parent=node['parent'],source=node['parent'],name=name,
                    rel=rel,old=node['name'],original_rel=original,version=node['version'],
                    dev=old.st_dev,ino=old.st_ino,size=old.st_size,modified=old.st_mtime_ns)


def validate(db,root,plan):
    node=check(db,root,plan['id'],plan['kind']=='restore')
    if node['version']!=plan['version'] or protected(db,root,node,plan['original_rel']):
        raise ValueError('引用或版本已变化')


def commit(db,root,plan):
    if plan['kind']=='trash':
        db.execute("UPDATE file_nodes SET state='recycled' WHERE id=?",(plan['id'],))
        db.execute('INSERT INTO file_recycle VALUES(?,?,?,?,?,?,?)',
                   (plan['id'],root['owner'],root['id'],plan['parent'],plan['old'],plan['original_rel'],time.time()+RETENTION))
    else:
        db.execute("UPDATE file_nodes SET state='available',generation=? WHERE id=?",(root['generation'],plan['id']))
        db.execute('DELETE FROM file_recycle WHERE id=?',(plan['id'],))


@core.app.get('/api/files/<rid>/recycle')
@file_browser.endpoint
def listing(db,rid):
    if 'restore' not in ops.enabled():raise PermissionError()
    rows=db.execute("""SELECT r.id,r.name,r.expires,n.size,n.version,r.parent FROM file_recycle r
      JOIN file_nodes n ON n.id=r.id WHERE r.owner=? AND r.root=? AND n.state='recycled'
      ORDER BY r.expires DESC""",(g.owner,rid))
    return jsonify(items=[dict(r) for r in rows if r['parent'] not in g.file_blocked|g.file_masked])


@core.app.get('/api/files/<rid>/recycle/preview/<ident>')
@file_browser.endpoint
def preview(db,rid,ident):
    if 'trash' not in ops.enabled():raise PermissionError()
    root=file_index.authorized(db,g.owner,rid)
    node=check(db,root,ident)
    shared=protected(db,root,node,node['rel'])
    return jsonify(name=node['name'],version=node['version'],referenced=shared,files=1,
                   immediate=0,estimated=0 if shared else node['size'],days=30)


def _expiry_batch(db,now):
    """Advance past deferred entries. Cursor and cleanup commit together."""
    cursor=db.execute('SELECT expires,id FROM file_recycle_cursor WHERE singleton=1').fetchone()
    def page(after):
        clause=' AND (expires,id)>(?,?)' if after else ''
        args=(now,*after) if after else (now,)
        return db.execute('SELECT * FROM file_recycle WHERE expires<=?'+clause+
                          ' ORDER BY expires,id LIMIT 33',args).fetchall()
    rows=page(cursor)
    if cursor and not rows:
        rows=page(None)
    if len(rows)>32:
        last=rows[31]
        db.execute('INSERT OR REPLACE INTO file_recycle_cursor VALUES(1,?,?)',
                   (last['expires'],last['id']))
    elif cursor:
        db.execute('DELETE FROM file_recycle_cursor WHERE singleton=1')
    return rows[:32]


def expire(now=None):
    if 'trash' not in ops.enabled():return
    now=time.time() if now is None else now
    with ops.serialize(),housekeeping.journal_mutation() as db:
        for row in _expiry_batch(db,now):
            try:
                root=file_index.authorized(db,row['owner'],row['root'])
                if file_browser.configured().get(root['path'])!=row['owner'] or ops.pending_root(db,row['root']):continue
                node=check(db,root,row['id'],True)
                if protected(db,root,node,row['original']):continue
                with ops.parent(db,root,node['parent']) as (fd,_):
                    st=ops.entry(fd,node['name'])
                    if (not st or not node['name'].startswith('.sg-trash-') or st.st_nlink!=1
                            or not stat.S_ISREG(st.st_mode) or file_index.version(st)!=node['version']):continue
                    os.unlink(node['name'],dir_fd=fd)
                    os.fsync(fd)
                for table,field in [('file_recycle','id'),('file_favorites','file_id'),('file_nodes','id')]:
                    db.execute(f'DELETE FROM {table} WHERE {field}=?',(row['id'],))
            except (ValueError,OSError):continue

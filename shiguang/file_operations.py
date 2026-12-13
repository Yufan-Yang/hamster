"""Durable, no-replace directory entry operations on dedicated account roots."""
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time
import uuid

from flask import g, jsonify, request
from . import core, file_index as catalog, file_links, housekeeping, thumbnail_access

KINDS={'mkdir','rename','move','undo','copy','transfer','trash','restore'}


@contextlib.contextmanager
def serialize():
    """Keep the scanner and the filesystem journal from publishing conflicting paths."""
    with (core.STATE/'file-catalog.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('目录更新中，请稍后重试') from None
        yield


def enabled():
    return sorted(KINDS.intersection(os.environ.get('GRABBER_FILE_OPERATIONS','').split(',')))


def install(db):
    from . import file_uploads,file_recycle,file_duplicates
    file_duplicates.install(db)
    file_recycle.install(db)
    file_uploads.install(db)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS file_operations(
      owner TEXT NOT NULL, request_id TEXT NOT NULL, root TEXT NOT NULL, fingerprint TEXT NOT NULL,
      state TEXT NOT NULL, plan TEXT NOT NULL, result TEXT, created REAL NOT NULL, updated REAL NOT NULL,
      PRIMARY KEY(owner,request_id));
    CREATE UNIQUE INDEX IF NOT EXISTS files_one_pending ON file_operations(root) WHERE state='prepared';
    CREATE INDEX IF NOT EXISTS files_history ON file_operations(owner,root,updated DESC);
    """)


def no_replace(src,old,dst,new):
    """Atomic exclusive publication. Never fall back to a replacing rename."""
    libc=ctypes.CDLL(None,use_errno=True)
    fn,flag=('renameatx_np',4) if sys.platform=='darwin' else ('renameat2',1)
    rename=getattr(libc,fn,None)
    if rename is None:raise OSError(errno.ENOTSUP,'exclusive rename unavailable')
    if rename(src,os.fsencode(old),dst,os.fsencode(new),flag):
        code=ctypes.get_errno()
        raise OSError(code,os.strerror(code))


def entry(fd,name):
    try:return os.stat(name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:return None


@contextlib.contextmanager
def parent(db,root,ident):
    node=root if ident==root['id'] else catalog.lookup(db,root['id'],ident)
    rel='' if ident==root['id'] else node['rel']
    with catalog.directory(Path(root['path'])/rel) as fd:
        st=os.fstat(fd)
        if (st.st_dev,catalog.sqlite_inode(st.st_ino))!=(node['dev'],node['ino']):raise PermissionError()
        yield fd,rel


def prepare(db,root,body,*,inverse=False):
    kind=body['kind']
    if kind in ('trash','restore'):
        from . import file_recycle
        return file_recycle.prepare(db,root,body)
    rid=root['id']
    if root['state']!='ready':raise ValueError('目录正在更新')
    blocked,masked=file_links.visibility(db,root['owner'],rid)
    destination=root
    if kind in ('transfer','copy'):
        from . import file_browser
        destination=file_browser.guard(db,body.get('destination') or rid)
        if destination['state']!='ready':raise ValueError('目标目录正在更新')
        if kind=='transfer' and destination['id']==rid:raise ValueError('同目录树请使用移动')
    target=body.get('parent') or destination['id']
    if destination!=root:
        denied,hidden=file_links.visibility(db,root['owner'],destination['id'])
        if target in denied|hidden:raise PermissionError()
    if not isinstance(target,str) or target in blocked|masked:raise PermissionError()
    name=body.get('name')
    ident=uuid.uuid4().hex
    plan=dict(kind=kind,id=ident,parent=target)
    if kind!='mkdir':
        ident=body.get('id')
        if not isinstance(ident,str) or ident in blocked|masked:raise PermissionError()
        node=catalog.lookup(db,rid,ident)
        if node['version']!=body.get('version'):raise ValueError('源文件版本已变化')
        if kind=='rename' and node['parent']!=target:raise ValueError('重命名不能更换目录')
        if kind in ('copy','transfer') and node['directory']:raise ValueError('请选择文件')
        if kind in ('move','transfer','copy') and not inverse:name=node['name']
        links=db.execute('SELECT * FROM file_links WHERE file_id=?',(ident,)).fetchall()
        with parent(db,root,node['parent']) as (fd,_):
            st=entry(fd,node['name'])
            if not st or catalog.version(st)!=node['version']:raise ValueError('源文件已变化')
            if node['directory']:
                with catalog.directory(Path(root['path'])/node['rel']) as child:
                    if os.listdir(child):raise ValueError('目录中仍有文件')
            elif not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:raise PermissionError()
        plan.update(id=ident,old=node['name'],source=node['parent'],version=node['version'],
                    dev=st.st_dev,ino=catalog.sqlite_inode(st.st_ino),size=st.st_size,modified=st.st_mtime_ns)
    if not isinstance(name,str) or name.strip()!=name or not catalog.allowed(name):
        raise ValueError('名称不可用')
    policy=body.get('conflict','cancel')
    if policy not in ('cancel','skip','keep'):raise ValueError('无效的冲突策略')
    with parent(db,destination,target) as (fd,rel):
        def taken(value):
            return entry(fd,value) or db.execute('SELECT 1 FROM file_nodes WHERE root=? AND rel=?',
                    (destination['id'],str(Path(rel)/value))).fetchone()
        if taken(name):
            if policy=='skip':return dict(skip=True,kind=kind)
            if policy!='keep':raise ValueError('目标名称已存在')
            for n in range(2,1002):
                candidate=f'{Path(name).stem} ({n}){Path(name).suffix}'
                if catalog.allowed(candidate) and not taken(candidate):
                    name=candidate
                    break
            else:raise ValueError('无法分配新名称')
        if os.fstatvfs(fd).f_bavail<1:raise ValueError('空间不足')
        plan.update(name=name,rel=str(Path(rel)/name))
        if kind=='mkdir':
            plan.update(source=target,old='.sg-create-'+ident)
    if kind!='mkdir' and links:
        from . import file_groups
        file_groups.attach(db,root,plan,node,links,destination)
    if kind in ('copy','transfer'):
        from . import file_transfer
        file_transfer.initialize(db,destination,plan)
    return plan


def finish(owner,request_id,hook=lambda phase:None):
    from . import file_browser
    op=core.q('SELECT plan,state FROM file_operations WHERE owner=? AND request_id=?',(owner,request_id),one=True)
    if op['state'] in ('prepared','cleanup') and 'destination' in json.loads(op['plan']):
        from . import file_transfer
        return file_transfer.run(owner,request_id,hook)
    with housekeeping.journal_mutation() as db:
        op=db.execute('SELECT * FROM file_operations WHERE owner=? AND request_id=?',(owner,request_id)).fetchone()
        if op['state']!='prepared':return json.loads(op['result'])
        plan=json.loads(op['plan'])
        root=catalog.authorized(db,owner,op['root'])
        if file_browser.configured().get(root['path'])!=owner:raise PermissionError()
        with parent(db,root,plan['source']) as (src,_),parent(db,root,plan['parent']) as (dst,_):
            recycling=plan['kind'] in ('trash','restore')
            if recycling:
                from . import file_recycle
                file_recycle.validate(db,root,plan)
            old=entry(src,plan['old'])
            new=entry(dst,plan['name'])
            if plan['kind']=='mkdir' and 'ino' not in plan:
                if old or new:raise ValueError('目录已被占用，请核对')
                os.mkdir(plan['old'],mode=0o750,dir_fd=src)
                old=entry(src,plan['old'])
                os.fsync(src)
                plan.update(dev=old.st_dev,ino=catalog.sqlite_inode(old.st_ino),size=old.st_size,modified=old.st_mtime_ns,version=catalog.version(old))
                db.execute('UPDATE file_operations SET plan=? WHERE owner=? AND request_id=?',
                           (json.dumps(plan),owner,request_id))
                stage=True
            else:
                stage=False
                if plan.get('members'):
                    from . import file_groups
                    file_groups.publish(db,root,plan,src,dst,hook)
                    new=entry(dst,plan['name'])
                elif old:
                    if new or catalog.version(old)!=plan['version']:raise ValueError('操作路径已变化')
                    if stat.S_ISDIR(old.st_mode):
                        with catalog.directory(Path(root['path'])/Path(plan['rel']).parent/plan['old'] if plan['kind']=='mkdir'
                                               else Path(root['path'])/catalog.lookup(db,root['id'],plan['id'])['rel']) as directory_fd:
                            if os.listdir(directory_fd):raise ValueError('目录不为空')
                    if plan['kind']!='mkdir' and not recycling:
                        node=catalog.lookup(db,root['id'],plan['id'])
                        if node['version']!=plan['version'] or not file_links.can_read(db,owner,plan['id']):
                            raise PermissionError()
                        if db.execute('SELECT 1 FROM file_links WHERE file_id=?',(plan['id'],)).fetchone():
                            raise PermissionError()
                    no_replace(src,plan['old'],dst,plan['name'])
                    os.fsync(dst)
                    os.fsync(src)
                    hook('published')
                    new=entry(dst,plan['name'])
                if not new or (new.st_dev,catalog.sqlite_inode(new.st_ino),new.st_size,new.st_mtime_ns)!=tuple(plan[k] for k in ('dev','ino','size','modified')):
                    raise ValueError('需核对操作结果')
                version=catalog.version(new)
                db.execute("""INSERT INTO file_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET parent=excluded.parent,name=excluded.name,rel=excluded.rel,
                  modified=excluded.modified,version=excluded.version""",
                  (plan['id'],root['id'],plan['parent'],plan['name'],plan['rel'],int(stat.S_ISDIR(new.st_mode)),
                   new.st_size,new.st_mtime_ns,new.st_dev,catalog.sqlite_inode(new.st_ino),version,root['generation'],'available'))
                if recycling:file_recycle.commit(db,root,plan)
                if plan.get('members'):
                    plan['after']={i:catalog.version(entry(dst,m['name'])) for i,m in plan['members'].items()}
                    db.execute('UPDATE file_operations SET plan=? WHERE owner=? AND request_id=?',
                               (json.dumps(plan),owner,request_id))
                result=dict(state='done',id=plan['id'],version=version)
                db.execute("UPDATE file_operations SET state='done',result=?,updated=? WHERE owner=? AND request_id=?",
                           (json.dumps(result),time.time(),owner,request_id))
    if stage:return finish(owner,request_id,hook)
    if plan.get('members'):
        from . import library
        library._listings.clear()
        core.ring('jobs')
    hook('committed')
    return result


def execute(rid,body,hook=lambda phase:None):
    from . import file_browser
    if not isinstance(body,dict) or body.get('kind') not in enabled():raise PermissionError()
    key=body.get('request_id')
    if not isinstance(key,str) or uuid.UUID(key).hex!=key:raise ValueError('无效请求编号')
    fingerprint=hashlib.sha256(json.dumps([rid,body],sort_keys=True).encode()).hexdigest()
    with housekeeping.journal_mutation() as db:
        root=file_browser.guard(db,rid)
        row=db.execute('SELECT * FROM file_operations WHERE owner=? AND request_id=?',(g.owner,key)).fetchone()
        if row:
            if row['fingerprint']!=fingerprint:raise ValueError('请求编号已用于其他操作')
        else:
            dest=body.get('destination') or rid
            if not isinstance(dest,str):raise PermissionError()
            if pending_root(db,rid) or pending_root(db,dest):
                raise ValueError('有未完成的文件操作')
            plan=inverse_plan(db,root,body) if body['kind']=='undo' else prepare(db,root,body)
            skip=plan.get('skip')
            db.execute('INSERT INTO file_operations VALUES(?,?,?,?,?,?,?,?,?)',
                       (g.owner,key,rid,fingerprint,'skipped' if skip else 'prepared',json.dumps(plan),
                        json.dumps(dict(state='skipped')) if skip else None,time.time(),time.time()))
    hook('prepared')
    return finish(g.owner,key,hook)


@core.app.post('/api/files/<rid>/operations')
def apply_operation(rid):
    try:
        with serialize():
            return thumbnail_access.no_store(jsonify(execute(rid,request.get_json(silent=True))))
    except PermissionError:return thumbnail_access.denied()
    except ValueError as e:return jsonify(error=str(e)),409
    except OSError:return jsonify(error='文件操作未完成，请核对目录状态'),409


def pending_root(db,rid):
    return db.execute("""SELECT 1 FROM file_operations WHERE state IN ('prepared','cleanup')
        AND (root=? OR json_extract(plan,'$.destination')=?) LIMIT 1""",(rid,rid)).fetchone()


def recover():
    pending=core.q("SELECT owner,request_id FROM file_operations WHERE state IN ('prepared','cleanup')")
    failures=[]
    for op in pending:
        try:
            with serialize():finish(op['owner'],op['request_id'])
        except (OSError,ValueError):failures.append(op['request_id'])
    return failures


def inverse_plan(db,root,body):
    key=body.get('original')
    if not isinstance(key,str):raise ValueError('无效操作')
    row=db.execute("SELECT plan,result FROM file_operations WHERE owner=? AND root=? AND request_id=? AND state='done'",
                   (root['owner'],root['id'],key)).fetchone()
    if not row:raise PermissionError()
    prior=json.loads(row['plan'])
    result=json.loads(row['result'])
    if prior['kind'] not in ('move','rename') or prior['kind'] not in enabled() or 'original' in prior:
        raise ValueError('无法撤销此操作')
    node=catalog.lookup(db,root['id'],prior['id'])
    if node['rel']!=prior['rel'] or node['version']!=result['version']:
        raise ValueError('操作后文件已变化')
    reverse=prepare(db,root,dict(kind=prior['kind'],parent=prior['source'],name=prior['old'],
                                id=node['id'],version=result['version']),inverse=True)
    if {i:m['version'] for i,m in reverse.get('members',{}).items()}!=prior.get('after',{}):
        raise ValueError('关联文件已变化')
    reverse['original']=key
    return reverse


@core.app.get('/api/files/<rid>/operations')
def history(rid):
    from . import file_browser,read_connection
    try:
        state=request.args.get('state','')
        before=request.args.get('before','')
        if state not in ('','prepared','cleanup','done','skipped'):raise ValueError()
        bound=int(before) if before else 2**63-1
        if not 0<bound<2**63:raise ValueError()
        with read_connection.snapshot(seconds=2) as db:
            file_browser.guard(db,rid)
            blocked,masked=file_links.visibility(db,g.owner,rid)
            rows=db.execute('''SELECT rowid,* FROM file_operations WHERE owner=? AND root=?
                AND rowid<? AND (?='' OR state=?) ORDER BY rowid DESC LIMIT 51''',
                (g.owner,rid,bound,state,state)).fetchall()
            items=[]
            for row in rows[:50]:
                plan=json.loads(row['plan'])
                kind='undo' if 'original' in plan else plan.get('kind','')
                item=dict(kind=kind,state=row['state'],created=row['created'])
                if plan.get('id') and plan['id'] not in blocked|masked and file_links.can_read(db,g.owner,plan['id']):
                    node=db.execute('SELECT version,rel FROM file_nodes WHERE root=? AND id=? AND state=?',
                                    (rid,plan['id'],'available')).fetchone()
                    if node and node['rel']==plan['rel']:
                        item['name']=plan['name']
                        if (row['state']=='done' and kind in ('move','rename') and kind in enabled()
                                and 'undo' in enabled() and node['version']==json.loads(row['result'])['version']):
                            item['undo']=row['request_id']
                items.append(item)
            return thumbnail_access.no_store(jsonify(items=items,next=rows[49]['rowid'] if len(rows)>50 else None))
    except PermissionError:return thumbnail_access.denied()
    except (ValueError,OSError):return jsonify(error='暂时无法读取操作记录'),409

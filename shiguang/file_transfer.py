"""Recoverable verified copies between account roots. Caller holds the catalog lock."""
import contextlib
import hashlib
import json
import os
import stat
import time
import uuid
from pathlib import Path

from . import core, file_browser, file_groups, file_index as catalog, file_links, housekeeping
from .file_operations import entry, parent, no_replace


def initialize(db,dest,plan):
    members=plan.setdefault('members',{plan['id']:dict(plan)})
    plan['destination']=dest['id']
    with parent(db,dest,plan['parent']) as (fd,_):
        fs=os.fstatvfs(fd)
        if sum(m['size']+fs.f_frsize for m in members.values())>fs.f_bavail*fs.f_frsize:
            raise ValueError('目标空间不足')
    for ident,m in members.items():
        m['target_id']=uuid.uuid4().hex if plan['kind']=='copy' else ident
        m['temp']='.sg-copy-'+uuid.uuid4().hex


def identity(st):
    if not st or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
        raise ValueError('文件身份已变化')
    return [st.st_dev,st.st_ino]


def digest(fd):
    os.lseek(fd,0,os.SEEK_SET)
    h=hashlib.sha256()
    while data:=os.read(fd,1024*1024):
        h.update(data)
    return h.hexdigest()


@contextlib.contextmanager
def opened(folder,name,flags):
    fd=os.open(name,flags|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=folder)
    try:yield fd
    finally:os.close(fd)


def save(plan,key):
    with housekeeping.journal_mutation() as db:
        db.execute('UPDATE file_operations SET plan=?,updated=? WHERE owner=? AND request_id=?',
                   (json.dumps(plan),time.time(),*key))


def stage(src,dst,m,plan,key,hook):
    final=entry(dst,m['name'])
    if final:
        if identity(final)!=m.get('stage') or not m.get('sha'):
            raise ValueError('目标已被占用')
        return
    with opened(src,m['old'],os.O_RDONLY) as source:
        if catalog.version(os.fstat(source))!=m['version']:raise ValueError('源文件已变化')
        flags=os.O_RDWR if 'stage' in m else os.O_RDWR|os.O_CREAT|os.O_EXCL
        with opened(dst,m['temp'],flags) as target:
            stamp=identity(os.fstat(target))
            if 'stage' not in m:
                os.fsync(dst)
                m['stage']=stamp
                save(plan,key)
            if stamp!=m['stage']:raise ValueError('临时文件已变化')
            if m.get('sha'):
                if digest(target)!=m['sha']:raise ValueError('临时文件校验失败')
                return
            os.ftruncate(target,0)
            h=hashlib.sha256()
            while data:=os.read(source,1024*1024):
                h.update(data)
                view=memoryview(data)
                while view:
                    n=os.write(target,view)
                    if n<=0:raise OSError('short write')
                    view=view[n:]
                hook('copying')
            os.fsync(target)
            if (catalog.version(os.fstat(source))!=m['version'] or os.fstat(target).st_size!=m['size']
                    or digest(target)!=h.hexdigest()):
                raise ValueError('源文件已变化或复制校验失败')
            m['sha']=h.hexdigest()
            save(plan,key)
            hook('verified')


def verify(dst,m):
    with opened(dst,m['name'],os.O_RDONLY) as fd:
        st=os.fstat(fd)
        if (identity(st)!=m['stage'] or st.st_size!=m['size'] or digest(fd)!=m['sha']
                or catalog.version(os.fstat(fd))!=catalog.version(st)):
            raise ValueError('目标文件校验失败，原件保留')
        return catalog.version(st)


def roots(db,owner,rid,plan):
    mapping=file_browser.configured()
    pair=[catalog.authorized(db,owner,i) for i in (rid,plan['destination'])]
    if any(mapping.get(r['path'])!=owner for r in pair):raise PermissionError()
    return pair


def validate(db,root,dest,plan):
    if 'job' in plan:file_groups.validate(db,root,plan)
    blocked,masked=file_links.visibility(db,root['owner'],dest['id'])
    if plan['parent'] in blocked|masked:raise PermissionError()
    for ident,m in plan['members'].items():
        node=catalog.lookup(db,root['id'],ident)
        if node['version']!=m['version'] or not file_links.can_read(db,root['owner'],ident):
            raise PermissionError()
        if 'job' not in plan and db.execute('SELECT 1 FROM file_links WHERE file_id=?',(ident,)).fetchone():
            raise PermissionError()


def recheck(db,owner,rid,plan,src,dst):
    root,dest=roots(db,owner,rid,plan)
    for directory,folder,held in ((root,plan['source'],src),(dest,plan['parent'],dst)):
        with parent(db,directory,folder) as (current,_):
            if not os.path.samestat(os.fstat(current),os.fstat(held)):raise PermissionError()


def run(owner,request_id,hook):
    key=(owner,request_id)
    with contextlib.ExitStack() as stack:
        with housekeeping.journal_mutation() as db:
            row=db.execute('SELECT * FROM file_operations WHERE owner=? AND request_id=?',key).fetchone()
            plan=json.loads(row['plan'])
            root,dest=roots(db,owner,row['root'],plan)
            src,relative=stack.enter_context(parent(db,root,plan['source']))
            dst,_=stack.enter_context(parent(db,dest,plan['parent']))
            if row['state']=='prepared':validate(db,root,dest,plan)
        members=plan['members']
        move=plan['kind']=='transfer'
        if row['state']=='prepared':
            for m in members.values():stage(src,dst,m,plan,key,hook)
            with housekeeping.journal_mutation() as db:
                recheck(db,owner,row['root'],plan,src,dst)
                validate(db,root,dest,plan)
                for m in members.values():
                    if catalog.version(entry(src,m['old']) or missing())!=m['version']:
                        raise ValueError('源文件版本已变化')
                    if not entry(dst,m['name']):
                        if identity(entry(dst,m['temp']))!=m['stage']:raise ValueError('临时文件已变化')
                        no_replace(dst,m['temp'],dst,m['name'])
                        os.fsync(dst)
                        hook('published')
            versions={i:verify(dst,m) for i,m in members.items()}
            with housekeeping.journal_mutation() as db:
                recheck(db,owner,row['root'],plan,src,dst)
                validate(db,root,dest,plan)
                for ident,m in members.items():
                    st=entry(dst,m['name']) or missing()
                    if (catalog.version(st)!=versions[ident] or
                            catalog.version(entry(src,m['old']) or missing())!=m['version']):
                        raise ValueError('文件已变化')
                    args=(dest['id'],plan['parent'],m['name'],m['rel'],st.st_size,st.st_mtime_ns,
                          st.st_dev,st.st_ino,versions[ident],dest['generation'],m['target_id'])
                    if move:
                        db.execute('''UPDATE file_nodes SET root=?,parent=?,name=?,rel=?,size=?,modified=?,
                            dev=?,ino=?,version=?,generation=? WHERE id=?''',args)
                    else:
                        db.execute("""INSERT INTO file_nodes(root,parent,name,rel,size,modified,dev,ino,
                            version,generation,id,directory,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,0,'available')""",args)
                if move and 'job' in plan:file_groups.relink(db,plan)
                result=dict(state='done',id=members[plan['id']]['target_id'],version=versions[plan['id']])
                db.execute('UPDATE file_operations SET state=?,result=?,updated=? WHERE owner=? AND request_id=?',
                           ('cleanup' if move else 'done',json.dumps(result),time.time(),*key))
            hook('committed')
            if not move:return result
        else:
            result=json.loads(row['result'])
        versions={i:verify(dst,m) for i,m in members.items()}
        with housekeeping.journal_mutation() as db:
            recheck(db,owner,row['root'],plan,src,dst)
            paths=[str(Path(root['path'])/relative/m['old']) for m in members.values()]
            paths.extend(str(core.MEDIA/Path(p).relative_to(core.MEDIA.resolve())) for p in paths[:])
            if housekeeping._referenced_elsewhere(paths,-1,db):raise ValueError('原件仍被引用')
            for ident,m in members.items():
                if catalog.version(entry(dst,m['name']) or missing())!=versions[ident]:raise ValueError('目标已变化')
                old=entry(src,m['old'])
                if old:
                    if catalog.version(old)!=m['version']:raise ValueError('原件已变化，保留原件')
                    os.unlink(m['old'],dir_fd=src)
                    os.fsync(src)
                    hook('cleaning')
            db.execute("UPDATE file_operations SET state='done',updated=? WHERE owner=? AND request_id=?",
                       (time.time(),*key))
        if 'job' in plan:
            from . import library
            library._listings.clear()
            core.ring('jobs')
        return result


def missing():
    raise ValueError('文件已不存在')

"""Sequential resumable uploads. Acknowledgements follow data and journal sync."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid

from flask import g, jsonify, request
from . import core, file_browser, file_index, file_links, file_operations as ops, housekeeping, thumbnail_access

BLOCK = 5_000_000
TTL = 24 * 3600


def install(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS file_uploads(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, root TEXT NOT NULL, parent TEXT NOT NULL,
        name TEXT NOT NULL, size INTEGER NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL,
        offset INTEGER NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL, sha TEXT, version TEXT);
    CREATE INDEX IF NOT EXISTS file_upload_expiry ON file_uploads(state,expires);
    CREATE TABLE IF NOT EXISTS upload_checks(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, root TEXT NOT NULL, expected TEXT NOT NULL,
        device TEXT NOT NULL, device_epoch INTEGER NOT NULL, user_epoch INTEGER NOT NULL,
        checked INTEGER NOT NULL, state TEXT NOT NULL, error TEXT, created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS upload_check_queue ON upload_checks(state,created);
    CREATE TABLE IF NOT EXISTS file_upload_blocks(
        upload TEXT NOT NULL, start INTEGER NOT NULL, sha TEXT NOT NULL, PRIMARY KEY(upload,start));
    """)


def enabled():
    return 'upload' in os.environ.get('GRABBER_FILE_OPERATIONS','').split(',')


@contextlib.contextmanager
def lock():
    with (core.STATE/'file-upload.lock').open('a') as handle:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('上传正在写入，请稍后重试') from None
        yield


def validate(db,rid,parent):
    root=file_browser.guard(db,rid)
    hidden,masked=file_links.visibility(db,g.owner,rid)
    if not isinstance(parent,str) or parent in hidden|masked:
        raise PermissionError()
    return root


def get(db,rid,key,job=None):
    owner=job['owner'] if job else g.owner
    row=db.execute('SELECT * FROM file_uploads WHERE id=? AND owner=? AND root=?',(key,owner,rid)).fetchone()
    if not row:
        raise PermissionError()
    if job:
        from .media_access import _epoch
        root=file_index.authorized(db,owner,rid)
        if (not enabled() or file_browser.configured().get(root['path'])!=owner
                or _epoch(db,'devices',job['device'])!=job['device_epoch']
                or _epoch(db,'users',owner[5:])!=job['user_epoch']
                or not db.execute('SELECT 1 FROM devices JOIN users ON devices.user=users.name WHERE devices.id=? AND users.name=?',
                                  (job['device'],owner[5:])).fetchone()):
            raise PermissionError()
        hidden,masked=file_links.visibility(db,owner,rid)
        if row['parent'] in hidden|masked:raise PermissionError()
    else:
        root=validate(db,rid,row['parent'])
    if row['state']=='open' and row['expires']<=time.time():
        raise ValueError('上传已过期，请重新选择文件')
    return row,root


def summary(db,row):
    return dict(id=row['id'],offset=row['offset'],size=row['size'],expires=row['expires'],
                state=row['state'],sha=row['sha'],block=BLOCK,
                hashes=[x[0] for x in db.execute('SELECT sha FROM file_upload_blocks WHERE upload=? ORDER BY start',(row['id'],))])


def temp(key):
    return '.sg-upload-'+key


def match(row,st):
    if (not st or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or
            (st.st_dev,file_index.sqlite_inode(st.st_ino))!=(row['dev'],row['ino'])):
        raise ValueError('上传文件已被替换')


def reserve(folder,size):
    fs=os.fstatvfs(folder)
    if fs.f_bavail*fs.f_frsize < size + (64<<20):
        raise ValueError('磁盘空间不足')


def start(rid,key,body):
    name=body.get('name')
    size=body.get('size')
    parent=body.get('parent') or rid
    if not isinstance(name,str) or name!=name.strip() or not file_index.allowed(name):
        raise ValueError('文件名不可用')
    if type(size)!=int or not 0<=size<=10**12:
        raise ValueError('文件大小无效')
    with contextlib.ExitStack() as stack:
        with housekeeping.journal_mutation() as db:
            root=validate(db,rid,parent)
            if db.execute('SELECT 1 FROM file_uploads WHERE id=?',(key,)).fetchone():
                row,_=get(db,rid,key)
                if (name,size,parent)!=(row['name'],row['size'],row['parent']):
                    raise ValueError('上传编号已被使用')
                return summary(db,row)
            folder,rel=stack.enter_context(ops.parent(db,root,parent))
            if ops.entry(folder,name) or db.execute('SELECT 1 FROM file_nodes WHERE root=? AND rel=?',
                                                    (rid,str(Path(rel)/name))).fetchone():
                raise ValueError('目标名称已存在')
            reserve(folder,size)
            fd=os.open(temp(key),os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=folder)
            stack.callback(os.close,fd)
            st=os.fstat(fd)
            os.fsync(folder)
            db.execute("INSERT INTO file_uploads VALUES(?,?,?,?,?,?,?,?,0,?,'open',NULL,NULL)",
                       (key,g.owner,rid,parent,name,size,st.st_dev,file_index.sqlite_inode(st.st_ino),time.time()+TTL))
        try:
            if size and hasattr(os,'posix_fallocate'):
                os.posix_fallocate(fd,0,size)
            elif size:
                # Allocate actual blocks even on hosts without posix_fallocate.
                chunk=bytes(1024*1024)
                left=size
                while left:
                    n=os.write(fd,chunk[:left])
                    if not n:raise OSError('short write')
                    left-=n
            os.fsync(fd)
        except OSError:
            with housekeeping.journal_mutation() as db:
                db.execute('UPDATE file_uploads SET expires=0 WHERE id=?',(key,))
            raise ValueError('无法预留磁盘空间') from None
        with housekeeping.journal_mutation() as db:
            return summary(db,get(db,rid,key)[0])


@contextlib.contextmanager
def opened(rid,key,job=None):
    with contextlib.ExitStack() as stack:
        with housekeeping.journal_mutation() as db:
            row,root=get(db,rid,key,job)
            folder,_=stack.enter_context(ops.parent(db,root,row['parent']))
            name=temp(key)
            if row['state']=='publishing' and not ops.entry(folder,name):
                name=row['name']
            match(row,ops.entry(folder,name))
            fd=os.open(name,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=folder)
            stack.callback(os.close,fd)
            match(row,os.fstat(fd))
            if os.fstat(fd).st_size!=row['size']:
                raise ValueError('临时文件长度异常')
        yield row,folder,fd


def append(rid,key,data):
    offset=request.headers.get('Upload-Offset','')
    sha=hashlib.sha256(data).hexdigest()
    if not re.fullmatch('[0-9]{1,13}',offset) or not data or sha!=request.headers.get('X-Chunk-SHA256'):
        raise ValueError('分块校验失败')
    offset=int(offset)
    with opened(rid,key) as (row,folder,fd):
        if row['state']!='open' or offset!=row['offset'] or len(data)!=min(BLOCK,row['size']-offset):
            raise ValueError('分块位置不正确，请重新读取上传进度')
        view=memoryview(data)
        while view:
            n=os.pwrite(fd,view,offset+len(data)-len(view))
            if not n:raise OSError('short write')
            view=view[n:]
        os.fsync(fd)
        with housekeeping.journal_mutation() as db:
            row,root=get(db,rid,key)
            with ops.parent(db,root,row['parent']) as (current,_):
                match(row,ops.entry(current,temp(key)))
            db.execute('INSERT INTO file_upload_blocks VALUES(?,?,?)',(key,offset,sha))
            db.execute('UPDATE file_uploads SET offset=?,expires=? WHERE id=?',(offset+len(data),time.time()+TTL,key))
        return dict(offset=offset+len(data),sha=sha)


def finish(rid,key,expected=None,job=None):
    with housekeeping.journal_mutation() as db:
        row,_=get(db,rid,key,job)
        if row['state']=='done':return summary(db,row)
        if row['offset']!=row['size']:raise ValueError('还有未上传的分块')
        blocks=summary(db,row)['hashes']
    with opened(rid,key,job) as (row,folder,fd):
        version=file_index.version(os.fstat(fd))
        digest=hashlib.sha256()
        for index,sha in enumerate(blocks):
            data=os.read(fd,BLOCK)
            if hashlib.sha256(data).hexdigest()!=sha:raise ValueError('存储分块校验失败')
            digest.update(data)
            if job and (index%10==0 or index==len(blocks)-1):
                with housekeeping.journal_mutation() as db:
                    get(db,rid,key,job)
                    db.execute('UPDATE upload_checks SET checked=? WHERE id=?',(os.lseek(fd,0,os.SEEK_CUR),key))
        actual=digest.hexdigest()
        if os.read(fd,1) or expected is not None and expected!=actual or row['sha'] and row['sha']!=actual:
            raise ValueError('整文件校验失败')
        with ops.serialize():
            with housekeeping.journal_mutation() as db:
                row,root=get(db,rid,key,job)
                if ops.pending_root(db,rid):raise ValueError('目录有未完成的操作')
                with ops.parent(db,root,row['parent']) as (current,rel):
                    if not os.path.samestat(os.fstat(current),os.fstat(folder)):raise PermissionError()
                    target=ops.entry(current,row['name'])
                    if target:
                        if row['state']!='publishing':raise ValueError('目标名称已存在')
                        match(row,target)
                    else:
                        match(row,ops.entry(current,temp(key)))
                    if version!=file_index.version(os.fstat(fd)):raise ValueError('校验期间文件发生变化')
                    db.execute("UPDATE file_uploads SET state='publishing',sha=? WHERE id=?",(actual,key))
            with housekeeping.journal_mutation() as db:
                row,root=get(db,rid,key,job)
                with ops.parent(db,root,row['parent']) as (current,rel):
                    if not os.path.samestat(os.fstat(current),os.fstat(folder)):raise PermissionError()
                    if version!=file_index.version(os.fstat(fd)):raise ValueError('文件已变化')
                    if not target:
                        match(row,ops.entry(current,temp(key)))
                        ops.no_replace(current,temp(key),current,row['name'])
                    os.fsync(current)
                    st=ops.entry(current,row['name'])
                    match(row,st)
                    path=str(Path(rel)/row['name'])
                    node=db.execute('SELECT * FROM file_nodes WHERE root=? AND rel=?',(rid,path)).fetchone()
                    if node and (node['dev'],node['ino'])!=(st.st_dev,file_index.sqlite_inode(st.st_ino)):
                        raise ValueError('目标索引冲突')
                    ident=node['id'] if node else uuid.uuid4().hex
                    if not node:
                        db.execute('INSERT INTO file_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                   (ident,rid,row['parent'],row['name'],path,0,st.st_size,st.st_mtime_ns,
                                    st.st_dev,file_index.sqlite_inode(st.st_ino),file_index.version(st),root['generation'],'available'))
                    db.execute("UPDATE file_uploads SET state='done',version=? WHERE id=?",(file_index.version(st),key))
                    db.execute('DELETE FROM upload_checks WHERE id=?',(key,))
                    now=time.time()
                    db.execute("INSERT INTO file_operations VALUES(?,?,?,?,'done',?,?,?,?)",
                               (row['owner'],'upload-'+key,rid,actual,json.dumps(dict(kind='upload',id=ident,name=row['name'],rel=path)),
                                json.dumps(dict(state='done',id=ident,version=file_index.version(st))),now,now))
                    return summary(db,get(db,rid,key,job)[0])



_wake=threading.Event()


def queue(db,row,sha):
    from .media_access import _epoch
    if not isinstance(sha,str) or not re.fullmatch('[a-f0-9]{64}',sha):
        raise ValueError('需要完整文件 SHA-256')
    if row['offset']!=row['size']:raise ValueError('还有未上传的分块')
    if row['state']=='done':
        if row['sha']!=sha:raise ValueError('文件校验值不一致')
        return summary(db,row)
    prior=db.execute('SELECT * FROM upload_checks WHERE id=?',(row['id'],)).fetchone()
    if prior and prior['state']=='checking':
        if prior['expected']!=sha:raise ValueError('已有不同的校验任务')
    else:
        db.execute("""INSERT OR REPLACE INTO upload_checks VALUES(?,?,?,?,?,?,?,0,'checking',NULL,?)""",
                   (row['id'],row['owner'],row['root'],sha,g.device,_epoch(db,'devices',g.device),
                    _epoch(db,'users',g.user),time.time()))
    return status(db,row)


def status(db,row):
    job=db.execute('SELECT state,checked,error FROM upload_checks WHERE id=?',(row['id'],)).fetchone()
    if row['state']=='done' or not job:return summary(db,row)
    return dict(state=job['state'],checked=job['checked'],size=row['size'],error=job['error'])


def process_one():
    # flock is released by the OS on process death. Pending entries are replayed from byte zero.
    with (core.STATE/'upload-check.lock').open('a') as handle:
        try:fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        job=core.q("SELECT * FROM upload_checks WHERE state='checking' ORDER BY created LIMIT 1",one=True)
        if not job:return False
        try:
            finish(job['root'],job['id'],job['expected'],job)
        except (OSError,ValueError) as exc:
            error=str(exc) if isinstance(exc,ValueError) else '校验中断，请检查目录与账号权限后重试'
            with housekeeping.journal_mutation() as db:
                db.execute("UPDATE upload_checks SET state='failed',error=? WHERE id=?",(error,job['id']))
        return True


def check_loop(stop=None):
    while stop is None or not stop.is_set():
        try:
            if enabled() and process_one():continue
        except Exception:
            core.app.logger.exception('upload verification interrupted')
        _wake.wait(10)
        _wake.clear()

@core.app.route('/api/files/<rid>/uploads/<key>',methods=['POST','GET','PUT'])
def upload(rid,key):
    try:
        if not enabled() or not re.fullmatch('[a-f0-9]{32}',key):raise PermissionError()
        if request.method=='GET':
            with housekeeping.journal_mutation() as db:
                result=status(db,get(db,rid,key)[0])
        elif request.method=='PUT':
            if not request.content_length or request.content_length>BLOCK:raise ValueError('分块大小无效')
            with housekeeping.journal_mutation() as db:get(db,rid,key)
            data=request.get_data()
            with lock():result=append(rid,key,data)
        else:
            body=request.get_json(silent=True)
            if not isinstance(body,dict):raise ValueError('上传参数无效')
            with lock():
                if body.get('finish') is True:
                    with housekeeping.journal_mutation() as db:
                        row,_=get(db,rid,key)
                        queued=row['size']>BLOCK or body.get('background') is True or db.execute(
                            'SELECT 1 FROM upload_checks WHERE id=?',(key,)).fetchone()
                        if queued:result=queue(db,row,body.get('sha'))
                    if queued:_wake.set()
                    else:result=finish(rid,key,body.get('sha'))
                else:result=start(rid,key,body)
        if result.get('state')=='checking':
            return thumbnail_access.no_store(jsonify(result)),202
        return thumbnail_access.no_store(jsonify(result))
    except PermissionError:return thumbnail_access.denied()
    except ValueError as exc:return jsonify(error=str(exc)),409
    except OSError:return jsonify(error='上传未完成，请检查磁盘并重试'),409


def expire():
    with lock(),ops.serialize(),housekeeping.journal_mutation() as db:
        for row in db.execute("SELECT * FROM file_uploads WHERE state='open' AND expires<=? AND id NOT IN (SELECT id FROM upload_checks WHERE state='checking') LIMIT 32",(time.time(),)).fetchall():
            try:
                root=file_index.authorized(db,row['owner'],row['root'])
                if file_browser.configured().get(root['path'])!=row['owner']:continue
                with ops.parent(db,root,row['parent']) as (folder,_):
                    match(row,ops.entry(folder,temp(row['id'])))
                    os.unlink(temp(row['id']),dir_fd=folder)
                    os.fsync(folder)
                db.execute('DELETE FROM upload_checks WHERE id=?',(row['id'],))
                db.execute('DELETE FROM file_upload_blocks WHERE upload=?',(row['id'],))
                db.execute('DELETE FROM file_uploads WHERE id=?',(row['id'],))
            except (OSError,ValueError):continue


def background():
    threading.Thread(target=check_loop,name="upload-checks",daemon=True).start()
    def loop():
        while True:
            try:expire()
            except (OSError,ValueError):pass
            time.sleep(600)
    threading.Thread(target=loop,name='file-upload-expiry',daemon=True).start()

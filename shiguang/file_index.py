"""Read-only catalog. A configured root is dedicated to exactly one account."""
import contextlib
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import uuid

EXCLUDED = {'backup','backups','trash','recycle','recycler','system volume information',
            'lost+found','tmp','temp','incomplete','credentials','secrets','private','备份','回收站'}
BLOCKED = {'.db','.sqlite','.sqlite3','.pem','.key','.p12','.pfx','.part','.tmp','.torrent','.crdownload',
           '.bak','.env','.wal','.shm','.sql','.conf','.ini','.log','.token','.kdbx','.ovpn'}
BATCH = 256


def allowed(name):
    lower = name.casefold()
    return (bool(name) and len(os.fsencode(name))<=255 and not name.startswith(('.', '$', '~'))
            and '/' not in name and '\\' not in name and lower not in EXCLUDED
            and not any(ord(c)<32 or 0xd800<=ord(c)<=0xdfff for c in name)
            and Path(lower).suffix not in BLOCKED and not lower.endswith(('-wal','-shm','-journal','~'))
            and not any(x in lower for x in ('password','cookie','secret','credential','id_rsa','id_ed25519','token')))


def install(db):
    db.row_factory=sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS file_roots(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, path TEXT UNIQUE NOT NULL,
        dev INTEGER NOT NULL, ino INTEGER NOT NULL, generation INTEGER DEFAULT 0,
        state TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS file_nodes(
        id TEXT PRIMARY KEY, root TEXT NOT NULL, parent TEXT NOT NULL, name TEXT NOT NULL,
        rel TEXT NOT NULL, directory INTEGER NOT NULL, size INTEGER NOT NULL, modified INTEGER NOT NULL,
        dev INTEGER NOT NULL, ino INTEGER NOT NULL, version TEXT NOT NULL,
        generation INTEGER NOT NULL, state TEXT NOT NULL, UNIQUE(root,rel));
    CREATE INDEX IF NOT EXISTS files_by_parent ON file_nodes(root,parent,state,directory DESC,name,id);
    CREATE INDEX IF NOT EXISTS files_by_identity ON file_nodes(root,dev,ino);
    CREATE INDEX IF NOT EXISTS files_by_date ON file_nodes(root,state,modified DESC,id);
    CREATE TABLE IF NOT EXISTS file_scan(
        root TEXT NOT NULL, parent TEXT NOT NULL, rel TEXT NOT NULL,
        after_name TEXT NOT NULL DEFAULT '', PRIMARY KEY(root,parent));
    CREATE TABLE IF NOT EXISTS file_links(
        file_id TEXT NOT NULL, job INTEGER NOT NULL, part INTEGER NOT NULL, role TEXT NOT NULL,
        PRIMARY KEY(file_id,job,part,role));
    CREATE INDEX IF NOT EXISTS files_by_job ON file_links(job,part);
    CREATE TABLE IF NOT EXISTS file_favorites(
        owner TEXT NOT NULL, file_id TEXT NOT NULL, PRIMARY KEY(owner,file_id));
    """)


@contextlib.contextmanager
def directory(path):
    path=Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise PermissionError()
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    fd=os.open('/',flags)
    try:
        for part in path.parts[1:]:
            child=os.open(part,flags,dir_fd=fd)
            os.close(fd)
            fd=child
        yield fd
    finally:
        os.close(fd)


def sqlite_inode(value):
    """Preserve all 64 inode bits in SQLite's signed INTEGER domain."""
    value=int(value)
    if not 0<=value<1<<64:
        raise ValueError('invalid inode')
    return value if value<1<<63 else value-(1<<64)


def register(db,media,relative,owner):
    """Only explicit, non-overlapping subdirectories under the configured media base."""
    base=Path(media).resolve(strict=True)
    parts=Path(relative).parts
    if not owner.startswith('user:') or not owner[5:] or not parts or not all(map(allowed,parts)):
        raise ValueError('需要明确的专属账号和媒体子目录')
    path=base.joinpath(*parts)
    with directory(path) as fd:
        st=os.fstat(fd)
    with db:
        for row in db.execute('SELECT * FROM file_roots'):
            other=Path(row['path'])
            if other==path and row['owner']==owner:
                return row['id']
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise ValueError('文件根目录不能重叠')
        rid=uuid.uuid4().hex
        db.execute("INSERT INTO file_roots(id,owner,path,dev,ino,state) VALUES(?,?,?,?,?,'new')",
                   (rid,owner,str(path),st.st_dev,sqlite_inode(st.st_ino)))
    return rid


def version(st):
    return hashlib.sha256(repr((st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)).encode()).hexdigest()


def check_root(root):
    if not root or not root['enabled']:
        raise PermissionError()
    with directory(root['path']) as fd:
        st=os.fstat(fd)
        if (st.st_dev,sqlite_inode(st.st_ino))!=(root['dev'],root['ino']):
            raise OSError('挂载目录已变化')


def scan_batch(db,rid,limit=BATCH):
    """Dedicated connection, one scanner. Persist the last committed directory entry."""
    if not 1 <= limit <= 1024:raise ValueError("invalid batch")
    db.row_factory=sqlite3.Row
    root=db.execute('SELECT * FROM file_roots WHERE id=? AND enabled=1',(rid,)).fetchone()
    if not root:
        raise PermissionError()
    try:
        check_root(root)
        work=db.execute('SELECT * FROM file_scan WHERE root=? ORDER BY rowid LIMIT 1',(rid,)).fetchone()
        gen=root['generation']
        if work is None:
            gen+=1
            with db:
                db.execute("UPDATE file_roots SET state='scanning',generation=? WHERE id=?",(gen,rid))
                db.execute("INSERT INTO file_scan(root,parent,rel) VALUES(?,?,'')",(rid,rid))
            work=dict(parent=rid,rel='',after_name='')
        rows=[]
        with directory(Path(root['path'])/work['rel']) as fd:
            if os.fstat(fd).st_dev!=root['dev']:
                raise OSError('跨设备目录')
            names=sorted(n for n in os.listdir(fd) if n>work['after_name'] and allowed(n))
            for name in names[:limit]:
                try:st=os.stat(name,dir_fd=fd,follow_symlinks=False)
                except FileNotFoundError:continue
                folder=stat.S_ISDIR(st.st_mode)
                if st.st_dev!=root['dev'] or not (folder or stat.S_ISREG(st.st_mode) and st.st_nlink==1):
                    continue
                rel=str(Path(work['rel'])/name)
                rows.append((name,rel,folder,st))
        check_root(root)
        with db:
            db.execute("UPDATE file_roots SET state='scanning' WHERE id=?",(rid,))
            for name,rel,folder,st in rows:
                old=db.execute('SELECT * FROM file_nodes WHERE root=? AND rel=?',(rid,rel)).fetchone()
                ident=old['id'] if old else uuid.uuid4().hex
                state='available'
                if old and (old['dev'],old['ino'],old['directory'])!=(st.st_dev,sqlite_inode(st.st_ino),folder):
                    state='review'
                elif old and old['state']=='review':
                    state='review'
                elif not old and db.execute('SELECT 1 FROM file_nodes WHERE root=? AND dev=? AND ino=?',(rid,st.st_dev,sqlite_inode(st.st_ino))).fetchone():
                    state='review'
                if state=='available' and (not old or old['state']!='available'):
                    state='pending'
                db.execute("""INSERT INTO file_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(root,rel) DO UPDATE SET parent=excluded.parent,directory=excluded.directory,
                  size=excluded.size,modified=excluded.modified,dev=excluded.dev,ino=excluded.ino,
                  version=excluded.version,generation=excluded.generation,state=excluded.state""",
                  (ident,rid,work['parent'],name,rel,int(folder),st.st_size,st.st_mtime_ns,st.st_dev,sqlite_inode(st.st_ino),version(st),gen,state))
                if folder and state in ('available','pending'):
                    db.execute('INSERT OR IGNORE INTO file_scan(root,parent,rel) VALUES(?,?,?)',(rid,ident,rel))
            if len(names)>limit:
                db.execute('UPDATE file_scan SET after_name=? WHERE root=? AND parent=?',(names[limit-1],rid,work['parent']))
            else:
                db.execute('DELETE FROM file_scan WHERE root=? AND parent=?',(rid,work['parent']))
            if not db.execute('SELECT 1 FROM file_scan WHERE root=?',(rid,)).fetchone():
                db.execute("UPDATE file_nodes SET state='missing' WHERE root=? AND generation<>? AND state='available'",(rid,gen))
                db.execute("UPDATE file_nodes SET state='available' WHERE root=? AND generation=? AND state='pending'",(rid,gen))
                db.execute("UPDATE file_roots SET state='ready' WHERE id=?",(rid,))
                return 'ready'
        return 'scanning'
    except OSError:
        with db:
            db.execute("UPDATE file_roots SET state='offline' WHERE id=?",(rid,))
        return 'offline'


def authorized(db,owner,rid):
    root=db.execute("SELECT * FROM file_roots WHERE id=? AND owner=? AND enabled=1 AND state IN ('ready','scanning')",
                    (rid,owner)).fetchone()
    if not root:raise PermissionError()
    check_root(root)
    return root


def lookup(db,rid,ident):
    row=db.execute("SELECT * FROM file_nodes WHERE id=? AND root=? AND state='available'",(ident,rid)).fetchone()
    if not row:raise PermissionError()
    return row


def listing(db,owner,rid,parent=None,after=None,blocked=(),folders=False):
    import json
    root=authorized(db,owner,rid)
    parent=parent or rid
    if parent in blocked or after in blocked:raise PermissionError()
    if parent!=rid:
        folder=lookup(db,rid,parent)
        if not folder['directory']:raise PermissionError()
        with directory(Path(root['path'])/folder['rel']) as fd:
            st=os.fstat(fd)
            if (st.st_dev,sqlite_inode(st.st_ino))!=(folder['dev'],folder['ino']):raise PermissionError()
    args=[rid,parent]
    condition=' AND directory=1' if folders else ''
    if after:
        pivot=lookup(db,rid,after)
        if pivot['parent']!=parent:raise PermissionError()
        condition+=' AND (directory<? OR (directory=? AND name>?))'
        args.extend([pivot['directory'],pivot['directory'],pivot['name']])
    if blocked:
        args.append(json.dumps(sorted(blocked)))
        condition+=' AND id NOT IN (SELECT value FROM json_each(?))'
    items=db.execute("""SELECT id,name,directory,size,modified,version FROM file_nodes
        WHERE root=? AND parent=? AND state='available'"""+condition+
        " ORDER BY directory DESC,name,id LIMIT 101",args).fetchall()
    return dict(items=[dict(r) for r in items[:100]],next=items[99]['id'] if len(items)>100 else None)


@contextlib.contextmanager
def open_file(db,owner,rid,ident):
    root=authorized(db,owner,rid)
    item=lookup(db,rid,ident)
    if item['directory']:raise PermissionError()
    path=Path(root['path'])/item['rel']
    with directory(path.parent) as parent:
        fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
        with os.fdopen(fd,'rb') as stream:
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or version(st)!=item['version']:
                raise PermissionError()
            yield stream

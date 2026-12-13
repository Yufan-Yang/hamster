"""Account-scoped, explicitly mapped file folders. No client path parameters."""
import json
import os
from pathlib import Path
import threading
import time

from flask import g, jsonify, request, send_file
from . import core, file_links, file_index as catalog, read_connection, transfers, thumbnail_access


def root_owners():
    mapping=json.loads(os.environ.get('GRABBER_FILE_ROOTS','{}'))
    if not isinstance(mapping,dict):
        raise ValueError('invalid file roots')
    result={}
    for folder,user in mapping.items():
        if (not isinstance(user,str) or not user or not catalog.allowed(folder)
                or Path(folder).name!=folder):
            raise ValueError('invalid dedicated folder')
        result[folder]='user:'+user
    return result


def available(owner):
    # Keep network or sleeping media mounts off the initial library request.
    try:
        return owner in root_owners().values()
    except (ValueError,TypeError):
        return False


def configured():
    base=core.MEDIA.resolve()
    return {str(base/'Files'/folder):owner for folder,owner in root_owners().items()}


def sync_roots(db):
    mapping=configured()
    with db:
        for row in db.execute('SELECT * FROM file_roots'):
            active=mapping.get(row['path'])==row['owner']
            if active!=bool(row['enabled']):
                db.execute('UPDATE file_roots SET enabled=? WHERE id=?',(int(active),row['id']))
    for path,owner in mapping.items():
        if not db.execute('SELECT 1 FROM users WHERE name=?',(owner[5:],)).fetchone():
            continue
        try:
            yield catalog.register(db,core.MEDIA,Path('Files')/Path(path).name,owner)
        except (OSError,ValueError):
            # A missing mount must never create an empty replacement directory.
            with db:
                db.execute("UPDATE file_roots SET state='offline' WHERE path=?",(path,))


def start_background():
    if not os.environ.get('GRABBER_FILE_ROOTS'):
        return
    from . import file_uploads
    file_uploads.background()
    def loop():
        import logging
        db=core.db()
        try:
            while True:
                try:
                    from . import file_operations
                    file_operations.recover()
                    from . import file_recycle
                    file_recycle.expire()
                    pending=list(sync_roots(db))
                    while pending:
                        rid=pending.pop(0)
                        try:
                            with file_operations.serialize():
                                if not file_operations.pending_root(db,rid):
                                    if catalog.scan_batch(db,rid)=='scanning':pending.append(rid)
                        except ValueError:pending.append(rid)
                        time.sleep(.08)
                except Exception as exc:
                    db.rollback()
                    logging.warning('file catalog update failed: %s',type(exc).__name__)
                until=time.monotonic()+300
                while time.monotonic()<until:
                    try:
                        time.sleep(.05 if file_links.reconcile(db) else 1)
                    except Exception as exc:
                        db.rollback()
                        logging.warning('file link refresh failed: %s',type(exc).__name__)
                        time.sleep(10)
        finally:
            db.close()
    threading.Thread(target=loop,name='file-catalog',daemon=True).start()


def guard(db,rid=None):
    from . import web
    if not g.user or web.revealed():raise PermissionError()
    transfers.authorize(db)
    if rid:
        root=catalog.authorized(db,g.owner,rid)
        if (root['state']!='ready' and root['generation']<=1) or configured().get(root['path'])!=g.owner:raise PermissionError()
        return root


def endpoint(fn):
    from functools import wraps
    @wraps(fn)
    def run(*args,**kwargs):
        try:
            with read_connection.snapshot(seconds=2) as db:
                rid=kwargs.get('rid')
                guard(db,rid)
                g.file_blocked,g.file_masked=file_links.visibility(db,g.owner,rid) if rid else (set(),set())
                if kwargs.get('ident') in g.file_blocked:raise PermissionError()
                response=fn(db,*args,**kwargs)
            with read_connection.snapshot(seconds=2) as db:
                guard(db,rid)
                if rid and file_links.visibility(db,g.owner,rid)!=(g.file_blocked,g.file_masked):
                    response.close()
                    raise PermissionError()
            return thumbnail_access.no_store(response)
        except (OSError,ValueError):
            return thumbnail_access.denied()
    return run


@core.app.get('/api/files')
@endpoint
def roots(db):
    from . import file_operations,file_uploads,file_duplicates
    mapping=configured()
    rows=db.execute('SELECT * FROM file_roots WHERE owner=? AND enabled=1 ORDER BY path',(g.owner,))
    return jsonify(roots=[dict(id=r['id'],name=Path(r['path']).name,state=r['state'])
                          for r in rows if mapping.get(r['path'])==g.owner],storage_owner=g.owner,operations=file_operations.enabled()+(['upload'] if file_uploads.enabled() else [])+(['duplicates'] if file_duplicates.enabled() else []))


@core.app.get('/api/files/<rid>')
@endpoint
def browse(db,rid):
    parent=request.args.get('parent') or rid
    mode=request.args.get('mode','folder')
    if mode in ('folder','tree'):
        result=catalog.listing(db,g.owner,rid,parent,request.args.get('after'),g.file_blocked,folders=mode=='tree')
    elif mode in ('recent','favorites'):
        extra=" AND directory=0" if mode=='recent' else " AND id IN (SELECT file_id FROM file_favorites WHERE owner=?)"
        params=(rid,) if mode=='recent' else (rid,g.owner)
        if g.file_blocked:
            params+= (json.dumps(sorted(g.file_blocked)),)
            extra+=' AND id NOT IN (SELECT value FROM json_each(?))'
        after=request.args.get('after')
        if after:
            if after in g.file_blocked:raise PermissionError()
            pivot=catalog.lookup(db,rid,after)
            extra+=' AND (modified<? OR (modified=? AND id>?))'
            params+=(pivot['modified'],pivot['modified'],after)
        rows=db.execute("SELECT id,name,directory,size,modified,version FROM file_nodes WHERE root=? AND state='available'"+
                        extra+" ORDER BY modified DESC,id LIMIT 101",params).fetchall()
        result=dict(items=[dict(r) for r in rows[:100]],next=rows[99]["id"] if len(rows)>100 else None)
        parent=rid
    else:raise ValueError()
    def label(node):
        return '文件夹 '+node['id'][:6] if node['id'] in g.file_masked else node['name']
    crumbs=[]
    while parent!=rid:
        node=catalog.lookup(db,rid,parent)
        crumbs.append(dict(id=parent,name=label(node)))
        parent=node['parent']
    favorites={r[0] for r in db.execute('SELECT file_id FROM file_favorites WHERE owner=?',(g.owner,))}
    links={}
    for link in db.execute('SELECT * FROM file_links WHERE file_id IN (SELECT value FROM json_each(?))',
                           (json.dumps([i['id'] for i in result['items']]),)):
        links.setdefault(link['file_id'],[]).append(dict(job=link['job'],part=link['part'],role=link['role']))
    for item in result['items']:
        item['name']=label(item)
        item['favorite']=item['id'] in favorites
        item['links']=links.get(item['id'],[])
    return jsonify(**result,crumbs=list(reversed(crumbs)),storage_owner=g.owner)


@core.app.post('/api/files/<rid>/<ident>/favorite')
@endpoint
def favorite(db,rid,ident):
    catalog.lookup(db,rid,ident)
    value=(request.get_json(silent=True) or {}).get('favorite')
    if type(value) is not bool:raise ValueError()
    with core.db_lock, core.DB:
        guard(core.DB,rid)
        if ident in file_links.visibility(core.DB,g.owner,rid)[0]:raise PermissionError()
        catalog.lookup(core.DB,rid,ident)
        core.DB.execute('INSERT OR IGNORE INTO file_favorites(owner,file_id) VALUES(?,?)' if value else
               'DELETE FROM file_favorites WHERE owner=? AND file_id=?',(g.owner,ident))
    return jsonify(favorite=value)


TYPES={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp',
       '.txt':'text/plain','.md':'text/plain','.srt':'text/plain','.pdf':'application/pdf',
       '.mp4':'video/mp4','.webm':'video/webm','.mp3':'audio/mpeg','.m4a':'audio/mp4','.wav':'audio/wav'}


class FileReader:
    """The response outlives Flask's request context, so keep only identity values."""
    def __init__(self,stream,db,rid,item):
        from . import media_access
        self.stream=stream
        self.rid=rid
        self.item=item
        self.device=g.device
        self.user=g.user
        self.owner=g.owner
        self.epochs=(media_access._epoch(db,'devices',g.device),media_access._epoch(db,'users',g.user))
        self.checked=0

    def authorized(self):
        from . import media_access
        with read_connection.snapshot(seconds=2) as db:
            device=db.execute('SELECT user FROM devices WHERE id=?',(self.device,)).fetchone()
            if not device or device['user']!=self.user:return False
            if self.epochs!=(media_access._epoch(db,'devices',self.device),media_access._epoch(db,'users',self.user)):return False
            root=catalog.authorized(db,self.owner,self.rid)
            if configured().get(root['path'])!=self.owner or (root['state']!='ready' and root['generation']<=1):return False
            if catalog.version(os.fstat(self.stream.fileno()))!=self.item['version']:return False
            if catalog.lookup(db,self.rid,self.item['id'])['version']!=self.item['version']:return False
            return file_links.can_read(db,self.owner,self.item['id'])

    def read(self,size=-1):
        try:
            if time.monotonic()-self.checked>=.5:
                if not self.authorized():raise PermissionError()
                self.checked=time.monotonic()
            return self.stream.read(size)
        except Exception:
            self.close()
            raise

    def close(self):self.stream.close()
    def seek(self,*args):return self.stream.seek(*args)
    def seekable(self):return True
    def tell(self):return self.stream.tell()


@core.app.get('/api/files/<rid>/<ident>/content')
@endpoint
def content(db,rid,ident):
    item=catalog.lookup(db,rid,ident)
    mime=TYPES.get(Path(item['name']).suffix.lower())
    with catalog.open_file(db,g.owner,rid,ident) as stream:
        handle=FileReader(os.fdopen(os.dup(stream.fileno()),'rb'),db,rid,item)
    try:
        response=send_file(handle,mimetype=mime or 'application/octet-stream',download_name=item['name'],
                           as_attachment=not mime or request.args.get('download')=='1',conditional=False,
                           etag=item['version'])
        response.content_length=item['size']
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Content-Security-Policy']="default-src 'none'; frame-ancestors 'self'"
        response.make_conditional(request,accept_ranges=True,complete_length=item['size'])
        return response
    except BaseException:
        handle.close()
        raise


@core.app.get('/api/files/<rid>/job/<int:jid>')
@endpoint
def locate(db,rid,jid):
    rows=db.execute('''SELECT f.id,f.parent,f.name,f.size,f.modified,f.directory,l.part,l.role FROM file_links l
        JOIN file_nodes f ON f.id=l.file_id WHERE f.root=? AND f.state='available' AND l.job=?
        ORDER BY l.part,l.role''',(rid,jid))
    favorites={r[0] for r in db.execute('SELECT file_id FROM file_favorites WHERE owner=?',(g.owner,))}
    return jsonify(items=[dict(r,favorite=r['id'] in favorites) for r in rows if r['id'] not in g.file_blocked],storage_owner=g.owner)

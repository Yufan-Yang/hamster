"""Revocable source-version media grants; no authorization decisions are cached."""
import hashlib
import hmac
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata
from urllib.parse import quote
from flask import g,has_request_context,request,Response
from werkzeug.exceptions import RequestedRangeNotSatisfiable,RequestEntityTooLarge,ServiceUnavailable
from werkzeug.http import dump_options_header
from werkzeug.wsgi import FileWrapper
from . import core,media_metadata,read_connection,thumbnail_access

MAX_GRANTS=50000
CHECK_INTERVAL=.5


def install(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS media_actor_epochs(kind TEXT NOT NULL,ident TEXT NOT NULL,epoch INTEGER NOT NULL,updated REAL NOT NULL,PRIMARY KEY(kind,ident));
    CREATE TABLE IF NOT EXISTS media_stream_grants(id TEXT PRIMARY KEY,identity TEXT NOT NULL,data TEXT NOT NULL,expires REAL NOT NULL,created REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS media_grant_identity ON media_stream_grants(identity,expires);
    CREATE INDEX IF NOT EXISTS media_grant_expiry ON media_stream_grants(expires);
    ''')
    for table,key,condition in [('devices','id','old.user IS NOT new.user OR old.id IS NOT new.id'),('users','name','old.admin IS NOT new.admin OR old.pw IS NOT new.pw OR old.name IS NOT new.name')]:
        db.execute(f'INSERT OR IGNORE INTO media_actor_epochs SELECT ?,{key},1,? FROM {table}',(table,time.time()))
        for event,row in [('INSERT','new'),('UPDATE','old'),('DELETE','old')]:
            when=' WHEN '+condition if event=='UPDATE' else ''
            db.executescript(f'''CREATE TRIGGER IF NOT EXISTS media_epoch_{table}_{event.lower()} AFTER {event} ON {table}{when} BEGIN
                INSERT INTO media_actor_epochs VALUES('{table}',{row}.{key},1,CAST(strftime('%s','now') AS REAL))
                ON CONFLICT(kind,ident) DO UPDATE SET epoch=epoch+1,updated=excluded.updated;
            END;''')
    for event,row,when in [('INSERT','new',''),('DELETE','old',''),('UPDATE','old'," WHEN old.owner IS NOT new.owner OR new.status='cancelled' AND old.status IS NOT new.status")]:
        db.executescript(f'''CREATE TRIGGER IF NOT EXISTS media_epoch_job_{event.lower()} AFTER {event} ON jobs{when} BEGIN
            INSERT INTO media_actor_epochs VALUES('jobs',CAST({row}.id AS TEXT),1,CAST(strftime('%s','now') AS REAL))
            ON CONFLICT(kind,ident) DO UPDATE SET epoch=epoch+1,updated=excluded.updated;
        END;''')


def _epoch(db,kind,ident):
    row=db.execute('SELECT epoch FROM media_actor_epochs WHERE kind=? AND ident=?',(kind,ident)).fetchone()
    return row[0] if row else 0


def _row(db,jid):
    return db.execute("SELECT id,owner,status,source,CASE WHEN json_valid(analysis) THEN CASE WHEN json_type(analysis)='object' THEN json_object('tags',json_extract(analysis,'$.tags')) ELSE analysis END ELSE analysis END analysis,files,thumb,ref FROM jobs WHERE id=?",(jid,)).fetchone()


def _paths(db,row):
    def media(value):
        try:files=json.loads(value or '[]')
        except (TypeError,ValueError):return []
        if not isinstance(files,list):return []
        return list(dict.fromkeys(path for path in files if isinstance(path,str) and Path(path).suffix.lower() in core.VIDEO_EXT|core.AUDIO_EXT))
    owned=media(row['files'])
    if row['status']=='done' and owned:return owned
    source=_row(db,row['ref']) if row['ref'] else row
    if not source or source['status']!='done':return []
    return media(source['files'])


def _share_creator_live(db,owner,epoch):
    if (owner or '').startswith('user:'):
        user=owner[5:]
        return bool(db.execute('SELECT 1 FROM users WHERE name=?',(user,)).fetchone()) and _epoch(db,'users',user)==epoch
    device=db.execute('SELECT user FROM devices WHERE id=?',(owner,)).fetchone()
    return device is not None and device['user'] is None and _epoch(db,'devices',owner)==epoch


def _view_live(entry):
    from . import web
    return any(view['owner']==entry['owner'] and view['reveal'] and view['expires']>time.time()
               and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(),entry['view'])
               for token,view in list(web.privacy_tokens.items()))


def _live(db,entry):
    if entry['expires']<=time.time():return False
    device=db.execute('SELECT user FROM devices WHERE id=?',(entry['device'],)).fetchone()
    if device is None or device['user']!=entry['user'] or _epoch(db,'devices',entry['device'])!=entry['device_epoch']:return False
    if entry['user']:
        user=db.execute('SELECT admin FROM users WHERE name=?',(entry['user'],)).fetchone()
        if not user or bool(user['admin'])!=entry['admin'] or _epoch(db,'users',entry['user'])!=entry['user_epoch']:return False
    row=_row(db,entry['jid'])
    if (not row or row['status'] not in ('done','linked') or row['owner']!=entry['record_owner']
            or _epoch(db,'jobs',str(entry['jid']))!=entry['job_epoch'] or entry['path'] not in _paths(db,row)):return False
    if entry.get('share'):
        share=db.execute('SELECT * FROM shares WHERE code=?',(entry['share'],)).fetchone()
        if (not share or share['revoked'] or share['job_id']!=entry['jid'] or share['device']!=entry['device']
                or share['claimed']!=entry['claimed'] or share['owner']!=entry['share_owner']
                or not _share_creator_live(db,share['owner'],entry['share_epoch'])):return False
        if share['owner']!=row['owner']:
            if not (share['owner'] or '').startswith('user:'):return False
            creator=db.execute('SELECT admin FROM users WHERE name=?',(share['owner'][5:],)).fetchone()
            if not creator or not creator['admin']:return False
        return True
    if not (entry['admin'] or row['owner']==entry['owner']):return False
    if entry['view']:return row['owner']==entry['owner'] and _view_live(entry)
    try:return not thumbnail_access._private(db,row,entry['owner'],entry['admin'])
    except (ValueError,TypeError):return False


def _actor(db,row):
    from . import web,transfers
    transfers.authorize(db)
    entry={'jid':row['id'],'record_owner':row['owner'],'owner':g.owner,'user':g.user,'admin':bool(g.admin),'device':g.device,
           'device_epoch':_epoch(db,'devices',g.device),'user_epoch':_epoch(db,'users',g.user) if g.user else 0,'job_epoch':_epoch(db,'jobs',str(row['id'])),'view':None}
    if (g.admin or row['owner']==g.owner) and row['status'] in ('done','linked'):
        try:private=thumbnail_access._private(db,row,g.owner,g.admin)
        except (ValueError,TypeError):raise PermissionError() from None
        if private:
            view=web.privacy_token()
            if row['owner']!=g.owner or not view or not view['reveal']:raise PermissionError()
            entry['view']=hashlib.sha256(request.headers['X-Privacy-Token'].encode()).hexdigest();entry['view_expires']=view['expires']
        return entry
    for share in db.execute('SELECT * FROM shares WHERE job_id=? AND device=? AND revoked=0 AND claimed IS NOT NULL ORDER BY created DESC',(row['id'],g.device)):
        owner=share['owner'];kind,ident=('users',owner[5:]) if (owner or '').startswith('user:') else ('devices',owner)
        candidate={**entry,'share':share['code'],'share_owner':owner,'share_epoch':_epoch(db,kind,ident),'claimed':share['claimed']}
        if owner!=row['owner']:
            creator=db.execute('SELECT admin FROM users WHERE name=?',(owner[5:],)).fetchone() if (owner or '').startswith('user:') else None
            if not creator or not creator['admin']:continue
        if _share_creator_live(db,owner,candidate['share_epoch']):return candidate
    raise PermissionError()


def _signature(ident):return hmac.new(core.app.secret_key.encode(),('media-v2:'+ident).encode(),'sha256').hexdigest()[:32]


def mint(jid,part,path,days=7):
    if not has_request_context():raise PermissionError()
    if type(days) not in (int,float) or not math.isfinite(days) or not 0<days<=7:raise ValueError('invalid_media_expiry')
    with read_connection.media_handle() as db:
        row=_row(db,jid)
        if not row:raise PermissionError()
        entry=_actor(db,row)
        if path not in _paths(db,row):raise PermissionError()
    with media_metadata.source_file(path) as source:version=source['version']
    now=time.time();entry.update(path=path,version=version,part=part,lifetime=days*86400)
    identity=hashlib.sha256(json.dumps(entry,sort_keys=True).encode()).hexdigest()
    entry['expires']=min(now+entry['lifetime'],entry.pop('view_expires',float('inf')))
    with core.db_lock:
        if not _live(core.DB,entry):raise PermissionError()
        prior=core.DB.execute('SELECT id FROM media_stream_grants WHERE identity=? AND expires>? ORDER BY created DESC LIMIT 1',(identity,now+min(60,entry['lifetime']/2))).fetchone()
        if prior:ident=prior['id']
        else:
            core.DB.execute('DELETE FROM media_stream_grants WHERE id IN (SELECT id FROM media_stream_grants WHERE expires<=? LIMIT 1000)',(now,))
            if core.DB.execute('SELECT COUNT(*) FROM media_stream_grants').fetchone()[0]>=MAX_GRANTS:core.DB.commit();raise ServiceUnavailable('播放授权暂时繁忙')
            ident=secrets.token_hex(16)
            core.DB.execute('INSERT INTO media_stream_grants VALUES(?,?,?,?,?)',(ident,identity,json.dumps(entry),entry['expires'],now));core.DB.commit()
    return 'm2.'+ident+'.'+_signature(ident),version


def resolve(jid,part):
    from . import library
    if type(part)is not int or part<0:raise PermissionError()
    token=request.args.get('t','')
    with read_connection.snapshot(seconds=2) as db:
        if token.startswith('m2.'):
            match=re.fullmatch(r'm2\.([0-9a-f]{32})\.([0-9a-f]{32})',token)
            if not match or not hmac.compare_digest(match[2],_signature(match[1])):raise PermissionError()
            saved=db.execute('SELECT data,expires FROM media_stream_grants WHERE id=?',(match[1],)).fetchone()
            if not saved or saved['expires']<=time.time():raise PermissionError()
            entry=json.loads(saved['data']);entry['_grant']=match[1]
            # An explicit login must agree with the grantee, including shared playback.
            # Cookie-less media players still use the live, revocable capability.
            if g.user and g.owner!=entry['owner']:raise PermissionError()
        else:
            # Legacy signatures never bypass current cookie permissions.
            row=_row(db,jid)
            if not row:raise PermissionError()
            entry=_actor(db,row);items=library.playable({'files':_paths(db,row)})
            if not 0<=part<len(items):raise PermissionError()
            entry.update(path=items[part]['path'],part=part,expires=time.time()+1800)
            with media_metadata.source_file(entry['path']) as source:entry['version']=source['version']
        if entry['jid']!=jid or entry['part']!=part or not _live(db,entry):raise PermissionError()
    with media_metadata.source_file(entry['path']) as source:
        if source['version']!=entry['version']:raise PermissionError()
    items=library.playable({'files':[entry['path']]})
    if not items:raise PermissionError()
    return {**items[0],'_access':entry}


def check(entry):
    try:
        with read_connection.snapshot(seconds=2) as db:
            if entry.get('_grant') and not db.execute('SELECT 1 FROM media_stream_grants WHERE id=? AND expires>?',(entry['_grant'],time.time())).fetchone():return False
            if not _live(db,entry):return False
        with media_metadata.source_file(entry['path']) as source:return source['version']==entry['version']
    except (PermissionError,ValueError,OSError,sqlite3.Error):return False


def text(path,entry):
    if not check(entry):raise PermissionError()
    with media_metadata.source_file(path) as source:
        if source['size']>8*1024*1024:raise RequestEntityTooLarge('字幕文件过大')
        with os.fdopen(os.dup(source['fd']),'rb') as file:value=file.read().decode('utf-8',errors='ignore')
        media_metadata.ensure_unchanged(source,path)
    if not check(entry):raise PermissionError()
    return value


def finish(response,entry):
    if not check(entry):response.close();return thumbnail_access.denied()
    return thumbnail_access.no_store(response)


class GuardedFile:
    def __init__(self,file,entry):self.file=file;self.entry=entry;self.checked=float('-inf')
    def read(self,size=-1):
        now=time.monotonic()
        if now-self.checked>=CHECK_INTERVAL:
            if not check(self.entry):self.close();raise PermissionError('media access revoked')
            self.checked=now
        try:return self.file.read(size)
        except OSError:self.close();raise
    def seek(self,*args):return self.file.seek(*args)
    def tell(self):return self.file.tell()
    def seekable(self):return True
    def close(self):self.file.close()


def send(path,entry,attachment=False,mime=None):
    with media_metadata.source_file(path) as source:
        if str(path)==entry['path'] and source['version']!=entry['version']:raise PermissionError()
        fd=os.dup(source['fd']);size=source['size'];etag=source['version']
    reader=GuardedFile(os.fdopen(fd,'rb'),entry)
    if not check(entry):reader.close();raise PermissionError()
    response=Response(FileWrapper(reader,65536),mimetype=mime or mimetypes.guess_type(str(path))[0] or 'application/octet-stream',direct_passthrough=True)
    response.content_length=size;response.set_etag(etag);response.headers['Accept-Ranges']='bytes'
    if attachment:
        name=''.join(c for c in Path(path).name if ord(c)>=32 and ord(c)!=127)
        values={'filename':unicodedata.normalize('NFKD',name).encode('ascii','ignore').decode() or 'media'}
        if not name.isascii():values['filename*']="UTF-8''"+quote(name,safe='')
        response.headers['Content-Disposition']=dump_options_header('attachment',values)
    try:response.make_conditional(request,accept_ranges=True,complete_length=size)
    except RequestedRangeNotSatisfiable:
        response.close();return thumbnail_access.no_store(Response('',416,headers={'Content-Range':f'bytes */{size}','Accept-Ranges':'bytes'}))
    return thumbnail_access.no_store(response)

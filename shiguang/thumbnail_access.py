"""Live thumbnail permissions and revocable private casting artwork grants."""
import json
import secrets
import threading
import time

from flask import g, request, Response
from . import core, read_connection

_grants={}
_lock=threading.Lock()


def _read(db,sql,args=()):return db.execute(sql,args).fetchall()


def _private(db,row,owner,admin=False):
    """Same manual/tag/source policy as the library, bounded to one record."""
    from . import web
    prefs=db.execute('SELECT tags,ids FROM privacy WHERE owner=?',(owner,)).fetchone()
    if prefs:
        manual=json.loads(prefs['ids'] or '[]')
        if not isinstance(manual,list):raise ValueError('invalid privacy data')
        if row['owner']==owner and row['id'] in manual:return True
        analysis=json.loads(row['analysis'] or '{}')
        if not isinstance(analysis,dict):raise ValueError('invalid metadata')
        tags=analysis.get('tags') or []
        hidden=json.loads(prefs['tags'] or '[]')
        aliases=db.execute("SELECT v FROM kv WHERE k='tag_aliases'").fetchone()
        aliases=json.loads(aliases['v']) if aliases else {}
        if not isinstance(tags,list) or not isinstance(hidden,list) or not isinstance(aliases,dict) or any(not isinstance(tag,str) for tag in tags+hidden) or any(not isinstance(value,str) for value in aliases.values()):raise ValueError('invalid privacy data')
        if (row['owner']==owner or admin) and web.hides_tags(tags,{'tags':hidden},aliases):return True
    if row['owner']!=owner and not admin:return False
    source_owner=row['owner']
    ledger=_read(db,'SELECT s.classification FROM crawl_source_jobs j LEFT JOIN crawl_sources s '
                 'ON s.owner=j.owner AND s.url_key=j.url_key WHERE j.owner=? AND j.job_id=?',(source_owner,row['id']))
    if ledger:return not any(item['classification']=='general' for item in ledger)
    if (row['source'] or '').startswith('crawl:'):
        public=db.execute("SELECT 1 FROM crawls WHERE owner=? AND ?='crawl:'||id AND source_classification='general'",(source_owner,row['source'])).fetchone()
        return not bool(public)
    return bool(db.execute("SELECT 1 FROM job_trash WHERE owner=? AND job_id=? AND json_extract(snapshot,'$.source') LIKE 'crawl:%' LIMIT 1",(source_owner,row['id'])).fetchone())


def _row(db,jid):
    return db.execute('SELECT id,owner,status,source,analysis,thumb,files FROM jobs WHERE id=?',(jid,)).fetchone()


def _creator_live(db,entry,row):
    from . import web
    user=db.execute('SELECT admin FROM users WHERE name=?',(entry['user'],)).fetchone()
    device=db.execute('SELECT user FROM devices WHERE id=?',(entry['device'],)).fetchone()
    if not user or not device or device['user']!=entry['user'] or bool(user['admin'])!=entry['admin']:return False
    if row['owner']!=entry['record_owner'] or not (entry['admin'] or row['owner']==entry['owner']):return False
    token=entry['view']
    if token:
        view=web.privacy_tokens.get(token)
        if not view or view['owner']!=entry['owner'] or not view['reveal'] or view['expires']<=time.time():return False
    elif _private(db,row,entry['owner'],entry['admin']):return False
    return True


def _grant(db,row):
    nonce=request.args.get('a','')
    if not nonce or len(nonce)>80:return None
    with _lock:entry=_grants.get(nonce)
    if not entry or entry['jid']!=row['id'] or entry['expires']<=time.time() or not _creator_live(db,entry,row):return None
    return nonce


def authorize(db,jid,allow_signed=True):
    from . import web, library, transfers
    transfers.authorize(db)
    row=_row(db,jid)
    if not row or row['status']=='cancelled':raise PermissionError()
    owned=bool(g.admin or row['owner']==g.owner)
    private=_private(db,row,g.owner,g.admin) if owned else False
    grant=_grant(db,row) if allow_signed else None
    if owned and (not private or row['owner']==g.owner and web.revealed()):
        return row,(row['owner'],private,g.owner,bool(g.admin),'owner')
    if grant:return row,(row['owner'],True,grant,'cast')
    if private:raise PermissionError()
    if allow_signed and library.token_ok(jid,0):
        owner_private=_private(db,row,row['owner']) if row['owner'] else True
        if not owner_private:return row,(row['owner'],False,'signed-public')
        # A deliberately shared private item remains available to the bound
        # recipient, without turning its media signature into a public unlock.
        shared=db.execute("SELECT code,owner FROM shares WHERE job_id=? AND device=? AND revoked=0 AND device IS NOT NULL ORDER BY created,code LIMIT 1",(jid,g.device)).fetchone()
        if shared and row['status']=='done':
            creator_admin=False
            if (shared['owner'] or '').startswith('user:'):
                creator=db.execute('SELECT admin FROM users WHERE name=?',(shared['owner'][5:],)).fetchone()
                creator_admin=bool(creator and creator['admin'])
            if shared['owner']==row['owner'] or creator_admin:return row,(row['owner'],True,shared['code'],'share')
    raise PermissionError()


def no_store(response):
    response.headers['Cache-Control']='private, no-store, max-age=0'
    response.headers['Pragma']='no-cache'
    response.headers['Expires']='0'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.vary.update(['Cookie','X-Privacy-Token'])
    return response


def denied():return no_store(Response('',status=404))


def check(jid,allow_signed=True):
    with read_connection.snapshot(seconds=2) as db:
        row,stamp=authorize(db,jid,allow_signed)
        return dict(row),stamp


def finish(response,jid,stamp,allow_signed=True):
    try:
        with core.db_lock:
            _,fresh=authorize(core.DB,jid,allow_signed)
            if fresh!=stamp:raise PermissionError()
    except (PermissionError,ValueError):
        response.close();return denied()
    return no_store(response)


def cast_url(jid,base):
    from . import web, library
    with core.db_lock:
        row,_=authorize(core.DB,jid,False)
        private=_private(core.DB,row,g.owner,g.admin)
        if not private and row['owner']:return base+'/thumb/'+str(jid)+'?t='+library.media_token(jid,0)
        token=request.headers.get('X-Privacy-Token') if private else None
        view=web.privacy_token() if private else None
        if private and (not view or not view['reveal']):raise PermissionError()
        nonce=secrets.token_urlsafe(24);now=time.time()
        entry={'jid':jid,'owner':g.owner,'record_owner':row['owner'],'user':g.user,'device':g.device,'admin':bool(g.admin),
               'view':token,'expires':min(now+1800,view['expires']) if view else now+1800}
        with _lock:
            for key in list(_grants):
                if _grants[key]['expires']<=now:_grants.pop(key,None)
            while len(_grants)>=512:_grants.pop(next(iter(_grants)))
            _grants[nonce]=entry
    return base+'/thumb/'+str(jid)+'?a='+nonce


def revoke_view(token,owner):
    from . import web
    current=web.privacy_tokens.get(token)
    if current and current['owner']==owner:web.privacy_tokens.pop(token,None)
    with _lock:
        for key in list(_grants):
            if _grants[key]['view']==token and _grants[key]['owner']==owner:_grants.pop(key,None)


def install_routes(app):
    def lock():
        from . import transfers
        try:
            with core.db_lock:transfers.authorize(core.DB)
        except PermissionError:return denied()
        revoke_view(request.headers.get('X-Privacy-Token',''),g.owner)
        return no_store(Response('',status=204))
    app.add_url_rule('/api/privacy/lock',endpoint='thumbnail_privacy_lock',view_func=lock,methods=['POST'])

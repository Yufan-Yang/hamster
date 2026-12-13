"""Scoped live transfer pages and transactional, idempotent batch controls."""
import hashlib
import json
import re
import sqlite3
import time
from urllib.parse import unquote
from flask import g,jsonify,request
from itsdangerous import URLSafeTimedSerializer,BadSignature,SignatureExpired
from . import core,read_connection
from .diagnostics import redact

class PageChanged(Exception):
    pass


FILTERS={'all':'1','active':"status IN ('downloading','processing')",'queued':"status IN ('queued','linked')",
         'retry':"status='failed' AND retry_at IS NOT NULL",'failed':"status='failed' AND retry_at IS NULL",
         'done':"status='done'",'cancelled':"status='cancelled'"}


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS transfer_requests(owner TEXT NOT NULL,request_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,results TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(owner,request_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS transfer_request_age ON transfer_requests(created)')


def context():
    from . import web
    if request.headers.get('X-Privacy-Token') and not web.privacy_token():raise PermissionError('隐私权限已失效，请重新解锁')
    expected=request.headers.get('X-Storage-Owner')
    if expected is not None and unquote(expected)!=g.owner:raise PermissionError('账号已变化，请刷新')
    private=web.revealed()
    if request.headers.get('X-Expected-Private') not in (None,str(int(private))):raise PermissionError('隐私视图已变化，请刷新')
    return private


def authorize(db):
    if g.user:
        user=db.execute('SELECT admin FROM users WHERE name=?',(g.user,)).fetchone()
        device=db.execute('SELECT user FROM devices WHERE id=?',(g.device,)).fetchone()
        if not user or not device or device['user']!=g.user or bool(user['admin'])!=g.admin:raise PermissionError('账号权限已变化，请重新登录')
    else:
        device=db.execute('SELECT user FROM devices WHERE id=?',(g.device,)).fetchone()
        if device and device['user']:raise PermissionError('账号已变化，请刷新')


def scope(db):
    from . import web
    private=context()
    for name in ('hidden_ids','privacy_job_ids','source_hidden_ids','tag_aliases'):
        g.pop(name,None)
    with read_connection.using(db):
        hidden=web.privacy_job_ids()
    where,args=('1',[]) if g.admin and not private else ('owner=?',[g.owner])
    where+=' AND id '+('IN' if private else 'NOT IN')+' (SELECT value FROM json_each(?))'
    args.append(json.dumps(sorted(hidden)))
    revisions=[tuple(row) for row in db.execute('SELECT owner,revision FROM browse_access WHERE owner IN (?,?) ORDER BY owner',(g.owner,'*' if g.admin else g.owner))]
    visibility=hashlib.sha256(json.dumps([g.owner,g.admin,private,sorted(hidden)]).encode()).hexdigest()
    stamp=hashlib.sha256(json.dumps([visibility,revisions]).encode()).hexdigest()
    return where,args,stamp,visibility


def serializer():return URLSafeTimedSerializer(core.app.secret_key,salt='transfer-pages-v1')


def reply(**values):
    response=jsonify(storage_owner=g.owner,**values);response.headers['Cache-Control']='no-store';return response


def listing():
    tab=request.args.get('state','all')
    if tab not in FILTERS:raise ValueError('未知的任务状态')
    try:limit=int(request.args.get('limit','30'))
    except ValueError:raise ValueError('分页大小无效') from None
    if not 1<=limit<=100:raise ValueError('每页最多 100 项')
    with read_connection.snapshot(seconds=2) as db:
        authorize(db);where,args,stamp,visibility=scope(db)
        cursor=request.args.get('cursor','');anchor=None
        if cursor:
            try:decoded=serializer().loads(cursor,max_age=1800)
            except (BadSignature,SignatureExpired):raise ValueError('分页已失效，请重新加载') from None
            if not isinstance(decoded,dict):raise ValueError('分页无效')
            if decoded.get('visibility')!=visibility:raise PermissionError('访问范围已变化，请重新打开传输中心')
            if decoded.get('scope')!=stamp or decoded.get('state')!=tab:raise PageChanged('任务范围已变化，请重新加载')
            anchor=decoded.get('id')
            if type(anchor)is not int or not 0<anchor<2**63:raise ValueError('分页无效')
        condition=' AND id<?' if anchor else ''
        only=request.args.get('ids','')
        if only:
            tokens=only.split(',')
            if len(tokens)>100 or any(not re.fullmatch(r'[0-9]{1,19}',value) or not 0<int(value)<2**63 for value in tokens):raise ValueError('任务标识无效')
            condition+=' AND id IN (SELECT value FROM json_each(?))'
        page_args=[*args,*([anchor] if anchor else []),*([json.dumps([int(value) for value in tokens])] if only else [])]
        columns='id,title,status,stage,progress,speed,cancel,attempts,retry_at,error,updated,created'
        rows=db.execute('SELECT '+columns+' FROM jobs WHERE '+where+' AND ('+FILTERS[tab]+')'+condition+' ORDER BY id DESC LIMIT ?',
                        (*page_args,limit+1)).fetchall()
        counts={name:db.execute('SELECT COUNT(*) FROM jobs WHERE '+where+' AND ('+sql+')',args).fetchone()[0] for name,sql in FILTERS.items()}
        more=len(rows)>limit;items=[]
        for row in rows[:limit]:
            item=dict(row)
            for key in ('title','stage','speed','error'):item[key]=redact(item[key] or '')[:1000 if key=='error' else 240]
            if not item['title'] or item['title']=='[链接]':item['title']='下载任务 #'+str(item['id'])
            item['can_retry']=item['status'] in ('failed','cancelled')
            item['can_cancel']=item['status'] in ('queued','linked','downloading','processing') or item['status']=='failed' and item['retry_at'] is not None
            items.append(item)
        next_cursor=serializer().dumps({'scope':stamp,'visibility':visibility,'state':tab,'id':items[-1]['id']}) if more else None
    with core.db_lock:
        authorize(core.DB)
        if scope(core.DB)[2]!=stamp:raise PermissionError('访问范围已变化，请重新加载')
    return reply(items=items,counts=counts,more=more,next_cursor=next_cursor,scope=stamp)


def action():
    from . import board
    request.max_content_length=32768
    body=request.get_json(silent=True) or {}
    if not isinstance(body,dict):raise ValueError('请求格式无效')
    operation=body.get('action');request_id=body.get('request_id');items=body.get('items')
    if operation not in ('retry','cancel') or not isinstance(request_id,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,80}',request_id):raise ValueError('操作标识无效')
    if not isinstance(items,list) or not 1<=len(items)<=100:raise ValueError('每次选择 1–100 项')
    if any(not isinstance(item,dict) or type(item.get('id'))is not int or not 0<item['id']<2**63 or type(item.get('version'))not in (int,float) for item in items):raise ValueError('任务或版本无效')
    if len({item['id'] for item in items})!=len(items):raise ValueError('任务不能重复')
    payload=hashlib.sha256(json.dumps([operation,items],sort_keys=True,allow_nan=False).encode()).hexdigest()
    with board.mutation() as db:
        authorize(db);where,args,stamp,visibility=scope(db)
        cached=db.execute('SELECT payload_hash,results FROM transfer_requests WHERE owner=? AND request_id=?',(g.owner,request_id)).fetchone()
        if cached:
            if cached['payload_hash']!=payload:raise ValueError('同一操作标识不能用于不同请求')
            results=json.loads(cached['results'])
            for result in results:
                if not db.execute('SELECT 1 FROM jobs WHERE id=? AND '+where,(result['id'],*args)).fetchone():result.update(ok=False,code='unavailable')
        else:
            results=[]
            for item in items:
                jid=item['id'];row=db.execute('SELECT status,retry_at,updated,cancel FROM jobs WHERE id=? AND '+where,(jid,*args)).fetchone()
                code='unavailable';ok=False
                if row and operation=='retry':
                    if row['status'] not in ('failed','cancelled'):code='state_changed'
                    elif row['updated']!=item['version']:code='version_changed'
                    else:
                        db.execute("UPDATE jobs SET status='queued',error='',progress=0,stage='',speed='',ref=NULL,attempts=0,retry_at=NULL,cancel=0,updated=? WHERE id=?",(time.time(),jid));ok=True;code='queued'
                elif row:
                    if row['status'] in ('queued','linked') or row['status']=='failed' and row['retry_at'] is not None:
                        db.execute("UPDATE jobs SET status='cancelled',retry_at=NULL,cancel=1,stage='',speed='',updated=? WHERE id=?",(time.time(),jid))
                        # Preserve other accounts' waiting references, as cancel_job does.
                        db.execute("UPDATE jobs SET ref=NULL,status='queued',progress=0,updated=? WHERE ref=? AND status='linked'",(time.time(),jid));ok=True;code='cancelled'
                    elif row['status'] in ('downloading','processing'):
                        db.execute('UPDATE jobs SET cancel=1,updated=? WHERE id=?',(time.time(),jid));ok=True;code='cancelling'
                    else:code='state_changed'
                results.append({'id':jid,'ok':ok,'code':code})
            db.execute('INSERT INTO transfer_requests VALUES(?,?,?,?,?)',(g.owner,request_id,payload,json.dumps(results),time.time()))
        # Bound receipt cleanup per request; stale retries also require the old job version.
        db.execute('DELETE FROM transfer_requests WHERE rowid IN (SELECT rowid FROM transfer_requests WHERE created<? ORDER BY created LIMIT 100)',(time.time()-30*86400,))
        # Check token expiry before committing any mutation/receipt.
        context()
    core.ring('jobs','tasks')
    return reply(results=results,replayed=bool(cached),request_id=request_id)


def install_routes(app):
    def guarded(function):
        def call():
            try:return function()
            except PageChanged as error:return reply(error=str(error),refresh_required=True),409
            except PermissionError as error:return reply(error=str(error)),403
            except ValueError as error:return reply(error=str(error)),400
            except sqlite3.OperationalError as error:
                if any(word in str(error).lower() for word in ('interrupted','locked','busy')):return reply(error='传输查询暂时繁忙，请稍后重试'),503
                raise
        call.__name__='transfer_'+function.__name__;return call
    app.add_url_rule('/api/transfers',view_func=guarded(listing),methods=['GET'])
    app.add_url_rule('/api/transfers/action',view_func=guarded(action),methods=['POST'])

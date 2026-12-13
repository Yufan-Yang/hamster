"""Durable progress deltas. Event rows contain IDs/owners only, never source URLs."""
import hashlib
import json
import os
import secrets
import threading
import time
from collections import OrderedDict

from flask import g, jsonify, request

from . import core, read_connection

PROGRESS = ('stage','progress','speed','cancel')
STRUCTURAL = ('owner','source','status','title','analysis','files','thumb','ref','url','key','device','error','advice','attempts','retry_at')


# Opaque checkpoints avoid exposing another account's global journal sequence.
# A restart/expiry is an explicit snapshot reset; the underlying journal persists.
_checkpoints = OrderedDict()
_checkpoint_lock = threading.Lock()
_instance = secrets.token_hex(16)


def checkpoint_get(token):
    with _checkpoint_lock:
        saved = _checkpoints.get(token)
        if saved and saved['expires'] > time.monotonic():
            _checkpoints.move_to_end(token)
            return saved.copy()
        _checkpoints.pop(token,None)
        return None


def checkpoint_put(values):
    token = secrets.token_hex(24)
    with _checkpoint_lock:
        _checkpoints[token] = {**values,'expires':time.monotonic()+3600}
        while len(_checkpoints)>10000:
            _checkpoints.popitem(last=False)
    return token


def install(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS job_stream_state(id INTEGER PRIMARY KEY CHECK(id=1),epoch TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS job_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT,job_id INTEGER NOT NULL,
        owner TEXT,old_owner TEXT,structural INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS job_changes_owner ON job_changes(owner,seq);
    CREATE INDEX IF NOT EXISTS job_changes_previous_owner ON job_changes(old_owner,seq);
    CREATE INDEX IF NOT EXISTS jobs_owner_status_retry ON jobs(owner,status,retry_at,id);
    ''')
    db.execute('INSERT OR IGNORE INTO job_stream_state VALUES(1,?)',(secrets.token_hex(16),))
    changed = ' OR '.join('old.'+field+' IS NOT new.'+field for field in PROGRESS+STRUCTURAL)
    structural = ' OR '.join('old.'+field+' IS NOT new.'+field for field in STRUCTURAL)
    db.executescript(f'''
    CREATE TRIGGER IF NOT EXISTS job_stream_insert AFTER INSERT ON jobs BEGIN
        INSERT INTO job_changes(job_id,owner,old_owner,structural) VALUES(new.id,new.owner,NULL,1);
    END;
    CREATE TRIGGER IF NOT EXISTS job_stream_delete AFTER DELETE ON jobs BEGIN
        INSERT INTO job_changes(job_id,owner,old_owner,structural) VALUES(old.id,NULL,old.owner,1);
    END;
    CREATE TRIGGER IF NOT EXISTS job_stream_update AFTER UPDATE ON jobs WHEN {changed} BEGIN
        INSERT INTO job_changes(job_id,owner,old_owner,structural) VALUES(new.id,new.owner,old.owner,({structural}));
    END;
    CREATE TRIGGER IF NOT EXISTS job_stream_bound AFTER INSERT ON job_changes WHEN new.seq%1024=0 BEGIN
        DELETE FROM job_changes WHERE seq<new.seq-50000;
    END;
    ''')


def scope(owner,admin,hidden):
    where, args = (['1'],[]) if admin else (['owner=?'],[owner])
    where.append("status!='cancelled'")
    if hidden:
        where.append('id NOT IN (SELECT value FROM json_each(?))')
        args.append(json.dumps(sorted(hidden)))
    return ' AND '.join(where),args


def counts(owner,admin,hidden):
    where,args=scope(owner,admin,hidden)
    rows=core.q('SELECT status,retry_at IS NOT NULL waiting,COUNT(*) n FROM jobs WHERE '+where+' GROUP BY status,waiting',args)
    active=failed=done=0
    for row in rows:
        if row['status'] in ('queued','downloading','processing','linked') or row['status']=='failed' and row['waiting']:
            active+=row['n']
        elif row['status']=='failed':
            failed+=row['n']
        elif row['status']=='done':
            done+=row['n']
    return {'active':active,'failed':failed,'done':done}


def fingerprint():
    from . import web,library_search
    hidden=web.hidden_ids()
    permission=core.q('SELECT revision FROM browse_access WHERE owner=?',('*' if g.admin else g.owner,),one=True)
    values=[g.owner,g.admin,web.revealed(),sorted(hidden),library_search.access_stamp(g.owner),permission['revision'] if permission else 0]
    return hashlib.sha256(json.dumps(values,sort_keys=True).encode()).hexdigest(),hidden


def bootstrap():
    signature,hidden = fingerprint()
    epoch = core.q('SELECT epoch FROM job_stream_state WHERE id=1',one=True)['epoch']
    seq = core.q('SELECT COALESCE(MAX(seq),0) high FROM job_changes',one=True)['high']
    return {'cursor':checkpoint_put({'epoch':epoch,'scope':signature,'seq':seq,'version':0}),
            'generation':_instance,'version':0,'task_counts':counts(g.owner,g.admin,hidden)}


def read_changes(cursor,known):
    epoch=core.q('SELECT epoch FROM job_stream_state WHERE id=1',one=True)['epoch']
    bounds=core.q('SELECT COALESCE(MIN(seq),0) low,COALESCE(MAX(seq),0) high FROM job_changes',one=True)
    signature,hidden=fingerprint()
    saved=checkpoint_get(cursor) if cursor and len(cursor)<=128 else None
    reset=(not isinstance(saved,dict) or saved.get('scope')!=signature or saved.get('epoch')!=epoch
           or type(saved.get('seq')) is not int or saved['seq']<max(0,bounds['low']-1) or saved['seq']>bounds['high'])
    where,args=scope(g.owner,g.admin,hidden)
    # Validate all submitted visible IDs every time, including unchanged records.
    visible_known={row['id'] for row in core.q('SELECT id FROM jobs WHERE '+where+' AND id IN (SELECT value FROM json_each(?))',
                                              (*args,json.dumps(known)))} if known else set()
    removed=sorted(set(known)-visible_known)
    structural=False
    structural_ids=set()
    if reset:
        active=core.q('SELECT id FROM jobs WHERE '+where+" AND (status IN ('queued','downloading','processing','linked') OR status='failed' AND retry_at IS NOT NULL) "
                      "ORDER BY CASE WHEN status IN ('downloading','processing') THEN 0 ELSE 1 END,id DESC LIMIT 200",args)
        changed=visible_known | {row['id'] for row in active}
        seq=bounds['high']
    else:
        owner_sql='1' if g.admin else '(owner=? OR old_owner=?)'
        owner_args=() if g.admin else (g.owner,g.owner)
        events=core.q('SELECT seq,job_id,structural FROM job_changes WHERE seq>? AND seq<=? AND '+owner_sql+' ORDER BY seq LIMIT 501',
                      (saved['seq'],bounds['high'],*owner_args))
        more=len(events)>500
        events=events[:500]
        seq=events[-1]['seq'] if more else bounds['high']
        changed={row['job_id'] for row in events}
        visible_changed={row['id'] for row in core.q('SELECT id FROM jobs WHERE '+where+' AND id IN (SELECT value FROM json_each(?))',
                                                    (*args,json.dumps(sorted(changed))))} if changed else set()
        structural_ids={row['job_id'] for row in events if row['structural'] and (row['job_id'] in visible_changed or row['job_id'] in removed)}
        structural=bool(structural_ids)
        changed=visible_changed
    rows=core.q('SELECT id,status,stage,progress,speed,cancel,attempts,retry_at FROM jobs WHERE '+where+
                ' AND id IN (SELECT value FROM json_each(?))',(*args,json.dumps(sorted(changed)))) if changed else []
    result={'storage_owner':g.owner,'reset':reset,'changes':[dict(row) for row in rows],'removed':removed,
            'structural':structural or bool(removed) or reset,'structural_ids':sorted(structural_ids),'task_counts':counts(g.owner,g.admin,hidden),
            'cursor':checkpoint_put({'epoch':epoch,'scope':signature,'seq':seq,'version':saved['version']+1 if not reset else 0}),
            'more':seq<bounds['high'],'version':saved['version']+1 if not reset else 0,'generation':_instance}
    return result,signature


def install_routes(app):
    @app.get('/api/jobs/changes')
    @read_connection.library_reader
    def changes():
        from . import web
        if os.environ.get('JOB_INCREMENTAL_UPDATES','1')=='0':
            return jsonify(disabled=True,storage_owner=g.owner)
        if request.headers.get('X-Privacy-Token') and not web.privacy_token():
            return jsonify(error='隐私权限已失效'),403
        text=request.args.get('known','')
        if len(text)>12000:
            return jsonify(error='进度请求过大'),400
        tokens=text.split(',') if text else []
        if len(tokens)>1000 or any(not token.isascii() or not token.isdecimal() or len(token)>16 for token in tokens):
            return jsonify(error='进度标识无效'),400
        known=sorted({int(token) for token in tokens})
        result,signature=read_changes(request.args.get('cursor',''),known)
        with read_connection.authorization_reader():
            if g.user:
                user=core.q('SELECT admin FROM users WHERE name=?',(g.user,),one=True)
                device=core.q('SELECT user FROM devices WHERE id=?',(g.device,),one=True)
                if not user or not device or device['user']!=g.user or bool(user['admin'])!=g.admin:
                    return jsonify(error='账号权限已变化，请重新登录'),403
            for name in ('hidden_ids','privacy_job_ids','source_hidden_ids','tag_aliases'):
                g.pop(name,None)
            fresh,_=fingerprint()
            if fresh!=signature:
                return jsonify(reset=True,error='访问范围已变化，请重新同步'),409
            if request.headers.get('X-Privacy-Token') and not web.privacy_token():
                return jsonify(error='隐私权限已失效'),403
        return jsonify(result),200,{'Cache-Control':'no-store'}

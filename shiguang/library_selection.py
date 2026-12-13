"""Query-bound cross-page selections, review tickets and atomic collection adds."""
import hashlib
import json
import re
import time
from flask import g, request
from itsdangerous import BadSignature, SignatureExpired
from . import core, read_connection, library_query as query, transfers


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS library_selection_requests(owner TEXT NOT NULL,request_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,visibility TEXT NOT NULL,result TEXT NOT NULL,created REAL NOT NULL,
        PRIMARY KEY(owner,request_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS library_selection_request_age ON library_selection_requests(created)')


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def ids(value):
    if not isinstance(value,list) or len(value)>50000 or any(type(ident) is not int or not 0<ident<2**63 for ident in value) or len(set(value))!=len(value):
        raise ValueError('选择范围无效，请重新选择')
    return sorted(value)


def body(extra=()):
    request.max_content_length=1048576
    value=request.get_json(silent=True)
    required={'rule','snapshot','selection','target'}
    allowed=required|set(extra)|({'confirmation','request_id'} if request.path.endswith('/commit') else set())
    if not isinstance(value,dict) or not required<=set(value) or set(value)-allowed:raise ValueError('批量选择格式无效')
    rule=query.normalize(value['rule'])
    if len(json.dumps(rule))>8192:raise ValueError('筛选条件过长')
    selection=value['selection']
    if not isinstance(selection,dict) or selection.get('mode') not in ('ids','all'):raise ValueError('请选择当前页或所有匹配项')
    key='ids' if selection['mode']=='ids' else 'exclude'
    if set(selection)!={'mode',key}:raise ValueError('选择范围无效')
    selection={'mode':selection['mode'],key:ids(selection[key])}
    if key=='ids' and not selection[key]:raise ValueError('请至少选择一项')
    target=value['target']
    if target!='later' and (type(target) is not int or not 0<target<2**63):raise ValueError('目标合集无效')
    snapshot=value['snapshot']
    if not isinstance(snapshot,str) or len(snapshot)>8192:raise ValueError('结果快照无效，请刷新')
    return {**value,'rule':rule,'selection':selection}


def load_ticket(token,kind,age):
    if not isinstance(token,str) or len(token)>16384:raise ValueError('确认已失效，请重新确认')
    try:saved=query.serializer().loads(token,max_age=age)
    except (BadSignature,SignatureExpired):raise transfers.PageChanged('确认已失效，请重新确认') from None
    if not isinstance(saved,dict) or saved.get('kind')!=kind:raise ValueError('确认格式无效')
    return saved


def target_collection(db,target):
    from . import collections
    private=transfers.context()
    if target=='later':
        row=db.execute('SELECT * FROM personal_collections WHERE owner=? AND watch_later=1',(g.owner,)).fetchone()
        return {'key':'later','id':row['id'] if row else None,'name':collections.LATER,'private':False}
    row=db.execute('SELECT * FROM personal_collections WHERE id=? AND owner=? AND watch_later=0 AND private=?',(target,g.owner,int(private))).fetchone()
    if not row:raise PermissionError('目标合集已移除或不可见，请重新选择')
    return {'key':target,'id':row['id'],'name':row['name'],'private':bool(row['private'])}


def scope(db,value):
    transfers.authorize(db)
    where,args,stamp,visibility=transfers.scope(db)
    saved=load_ticket(value['snapshot'],'snapshot',3600)
    if not saved.get('complete',True):raise transfers.PageChanged('筛选索引正在更新，请刷新后重新确认')
    expected=digest_scope(stamp,value['rule'])
    if saved.get('visibility')!=visibility:raise PermissionError('访问范围已变化，请重新选择')
    if saved.get('scope')!=expected or saved.get('revision')!=query.query_revision(db,value['rule']):
        raise transfers.PageChanged('结果已变化，请刷新后重新选择和确认')
    if not db.execute('SELECT ready FROM library_fact_state WHERE id=1').fetchone()[0]:
        raise transfers.PageChanged('筛选索引正在更新，请稍后刷新并重新确认')
    return where,args,stamp,visibility,saved


def digest_scope(stamp,rule):
    # Exactly the same encoding as library_query.listing's snapshot binding.
    return hashlib.sha256(json.dumps([stamp,rule],sort_keys=True).encode()).hexdigest()


def member_stamp(db,ident):
    return digest([tuple(row) for row in db.execute('SELECT job_id,trash_id,position FROM personal_collection_items WHERE collection_id=? ORDER BY position,job_id,trash_id',(ident,))])


def resolve(db,value,excluded_offset=None):
    where,args,stamp,visibility,saved=scope(db,value)
    condition,params=query.predicate(value['rule'],query.number(saved.get('at')))
    # Keep the listing's order when appending to a manually ordered collection.
    field=value['rule']['sort']['field'];direction=value['rule']['sort']['direction'].upper()
    column={'title':'f.title_key','author':'f.author_key'}.get(field,'f.'+field)
    text=field in ('title','author')
    nulls='('+column+' IS NULL'+(" OR "+column+"=''" if text else '')+')'
    order=nulls+' ASC,COALESCE('+column+(",'')" if text else ',0)')+' '+direction+',j.id DESC'
    rows=db.execute(query.visible_prefix(where)+
        'SELECT j.id,j.owner,f.title FROM visible v CROSS JOIN jobs j ON j.id=v.id CROSS JOIN library_facts f ON f.job_id=j.id '
        'LEFT JOIN watch w ON w.job_id=j.id AND w.owner=? WHERE ('+condition+') ORDER BY '+order,
        (*args,g.owner,*params)).fetchall()
    if len(rows)!=saved.get('total'):raise transfers.PageChanged('匹配数量已变化，请刷新后重新确认')
    matching={row['id'] for row in rows};sel=value['selection'];explicit=sel['mode']=='ids';chosen=set(sel['ids'] if explicit else sel['exclude'])
    if not chosen<=matching:raise transfers.PageChanged('选择或排除的内容已变化，请重新确认')
    selected=[row for row in rows if (row['id'] in chosen)==explicit]
    if not selected:raise ValueError('请至少保留一项')
    if any(row['owner']!=g.owner for row in selected):raise PermissionError('部分内容不属于当前账号，不能加入个人合集')
    target=target_collection(db,value['target'])
    selected_ids=[row['id'] for row in selected]
    existing=0
    if target['id']:
        existing=db.execute('SELECT COUNT(*) FROM personal_collection_items WHERE collection_id=? AND job_id IN (SELECT value FROM json_each(?))',
                            (target['id'],json.dumps(selected_ids))).fetchone()[0]
    excluded=[{'id':row['id'],'title':row['title']} for row in rows if not explicit and row['id'] in chosen]
    summary={'matched':len(rows),'selected':len(selected),'excluded':len(chosen) if not explicit else 0,
             'already_present':existing,'will_add':len(selected)-existing,'target':target,
             'excluded_preview':excluded[:20]}
    proof={'scope':stamp,'visibility':visibility,'snapshot':digest(value['snapshot']),
           'selection':digest(sel),'rule':digest(value['rule']),'ids':digest(selected_ids),'summary':digest(summary),
           'target_members':member_stamp(db,target['id'])}
    if excluded_offset is not None:summary['excluded_page']=excluded[excluded_offset:excluded_offset+20]
    return selected_ids,summary,proof


def preview():
    value=body()
    with read_connection.snapshot(seconds=2) as db:
        selected,summary,proof=resolve(db,value)
    with core.db_lock:
        _,_,stamp,visibility,_=scope(core.DB,value)
        if stamp!=proof['scope'] or visibility!=proof['visibility'] or target_collection(core.DB,value['target'])!=summary['target'] or member_stamp(core.DB,summary['target']['id'])!=proof['target_members']:
            raise transfers.PageChanged('范围或目标已变化，请重新确认')
    token=query.serializer().dumps({'kind':'selection_confirmation',**proof})
    return transfers.reply(**summary,confirmation=token,expires_in=300)



def excluded_page():
    value=body({'offset','confirmation'});offset=value.get('offset')
    if type(offset) is not int or not 0<=offset<=50000 or offset%20:raise ValueError('排除项页码无效')
    ticket=load_ticket(value.get('confirmation'),'selection_confirmation',300)
    with read_connection.snapshot(seconds=2) as db:
        _,summary,proof=resolve(db,value,excluded_offset=offset)
        if offset and offset>=summary['excluded']:raise ValueError('排除项页码超出范围')
        if any(ticket.get(key)!=item for key,item in proof.items()):raise transfers.PageChanged('确认范围已变化，请重新核对')
    with core.db_lock:
        _,_,stamp,visibility,_=scope(core.DB,value)
        if stamp!=proof['scope'] or visibility!=proof['visibility'] or target_collection(core.DB,value['target'])!=summary['target'] or member_stamp(core.DB,summary['target']['id'])!=proof['target_members']:
            raise transfers.PageChanged('范围或目标已变化，请重新确认')
    return transfers.reply(items=summary['excluded_page'],total=summary['excluded'],offset=offset,
                           next_offset=offset+20 if offset+20<summary['excluded'] else None)


def commit():
    from . import board, collections
    value=body();request_id=value.get('request_id')
    if not isinstance(request_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}',request_id):raise ValueError('操作标识无效')
    payload=digest(value)
    deadline=time.monotonic()+2
    with board.mutation() as db,read_connection.using(db):
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        try:
            transfers.authorize(db)
            _,_,_,visibility=transfers.scope(db)
            cached=db.execute('SELECT * FROM library_selection_requests WHERE owner=? AND request_id=?',(g.owner,request_id)).fetchone()
            if cached:
                if cached['payload_hash']!=payload:raise ValueError('同一操作标识不能用于不同范围')
                if cached['visibility']!=visibility:raise PermissionError('访问范围已变化，请刷新')
                target_collection(db,value['target'])
                result=json.loads(cached['result'])
            else:
                ticket=load_ticket(value.get('confirmation'),'selection_confirmation',300)
                selected,summary,proof=resolve(db,value)
                if any(ticket.get(key)!=item for key,item in proof.items()):raise transfers.PageChanged('结果、排除项或目标已变化，请重新确认')
                target=summary['target'];ident=target['id']
                if ident is None:
                    ident=db.execute('INSERT INTO personal_collections(owner,name,watch_later) VALUES(?,?,1)',(g.owner,collections.LATER)).lastrowid
                collections._append(db,ident,((jid,None) for jid in selected))
                transfers.context();transfers.authorize(db)
                if transfers.scope(db)[2]!=proof['scope']:raise PermissionError('访问范围已变化，请重新确认')
                result={'selected':len(selected),'added':summary['will_add'],'already_present':summary['already_present'],'target_id':ident}
                db.execute('INSERT INTO library_selection_requests VALUES(?,?,?,?,?,?)',(g.owner,request_id,payload,visibility,json.dumps(result),time.time()))
                db.execute('DELETE FROM library_selection_requests WHERE rowid IN (SELECT rowid FROM library_selection_requests WHERE created<? ORDER BY created LIMIT 100)',(time.time()-30*86400,))
            transfers.context();transfers.authorize(db)
        finally:db.set_progress_handler(None,0)
    with core.db_lock:transfers.authorize(core.DB);transfers.context()
    return transfers.reply(**result,replayed=bool(cached),request_id=request_id)

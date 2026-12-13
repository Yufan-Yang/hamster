"""Versioned shared query rules for views and future saved smart collections."""
import hashlib
import json
import math
import sqlite3
import time

from flask import g, request
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from . import core, read_connection, library_facts, transfers, query_cache

LIST_FIELDS={'type','source','author','tags','watch'}
FILTER_FIELDS=LIST_FIELDS|{'added','duration','size','subtitles','recent_days','q','text'}
SORT_FIELDS={'title','duration','size','added','author'}
WATCH="CASE WHEN w.done=1 THEN 'watched' WHEN COALESCE(w.pos,0)>0 THEN 'in_progress' ELSE 'unwatched' END"
SUBTITLES="EXISTS(SELECT 1 FROM seg WHERE kind='job' AND ref=COALESCE(j.ref,j.id))"


def number(value,integer=False):
    if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=2**53 or integer and type(value) is not int:
        raise ValueError('范围数值无效')
    return value


def normalize(value):
    if not isinstance(value,dict) or set(value)-{'version','filters','sort'} or type(value.get('version')) is not int or value['version']!=1:
        raise ValueError('筛选规则版本无效')
    filters=value.get('filters',{})
    if not isinstance(filters,dict) or set(filters)-FILTER_FIELDS:raise ValueError('未知筛选条件')
    result={}
    for field,item in filters.items():
        if field in LIST_FIELDS:
            if not isinstance(item,list) or len(item)>50 or any(not isinstance(token,str) or not 1<=len(token.strip())<=120 or any(ord(c)<32 for c in token) for token in item):
                raise ValueError('多选条件无效')
            tokens=sorted({token.strip().casefold() if field in ('author','tags') else token.strip() for token in item})
            if field=='type' and set(tokens)-{'video','audio','unknown'}:raise ValueError('媒体类型无效')
            if field=='watch' and set(tokens)-{'unwatched','in_progress','watched'}:raise ValueError('观看状态无效')
            if tokens:result[field]=tokens
        elif field in ('added','duration','size'):
            if not isinstance(item,dict) or not item or set(item)-{'min','max','unknown'}:raise ValueError('范围条件无效')
            bounds={key:number(item[key],field=='size') for key in ('min','max') if key in item}
            if 'min' in bounds and 'max' in bounds and bounds['min']>bounds['max']:raise ValueError('范围起点不能超过终点')
            if 'unknown' in item and type(item['unknown']) is not bool:raise ValueError('未知值标记无效')
            if item.get('unknown'):bounds['unknown']=True
            if not bounds:raise ValueError('范围条件不能为空')
            result[field]=bounds
        elif field=='subtitles':
            if type(item) is not bool:raise ValueError('字幕条件无效')
            result[field]=item
        elif field=='recent_days':
            if type(item) is not int or not 1<=item<=36500:raise ValueError('最近天数无效')
            result[field]=item
        else:
            if not isinstance(item,str) or not 1<=len(item.strip())<=256 or any(ord(c)<32 for c in item):raise ValueError('关键词无效')
            result[field]=item.strip() if field=='text' else item.strip().casefold()
    sort=value.get('sort',{'field':'added','direction':'desc'})
    if not isinstance(sort,dict) or set(sort)!={'field','direction'} or not isinstance(sort['field'],str) or sort['field'] not in SORT_FIELDS or sort['direction'] not in ('asc','desc'):
        raise ValueError('排序无效')
    return {'version':1,'filters':result,'sort':dict(sort)}



def visible_prefix(where):
    # Both listing and bulk confirmation use the same authorized source set.
    # A visible linked record may refer to a source owned by another account.
    return ('WITH visible AS MATERIALIZED (SELECT id FROM jobs WHERE '+where+
            " AND status IN ('done','linked')), source_ids AS MATERIALIZED ("
            'SELECT DISTINCT COALESCE(j.ref,j.id) id FROM visible v CROSS JOIN jobs j ON j.id=v.id) ')


def subtitle_keyword(value,like,db):
    """Choose a lookup direction from a bounded sample, never truncate matches.

    Dense hits stop at the first literal match for each video. Less dense hits
    walk the entire FTS candidate set once, verify the literal, then join source
    IDs. CROSS JOIN prevents SQLite reversing this into per-video FTS scans.
    """
    from . import search_index
    indexed=search_index.segment_condition(value,alias='s',db=db)
    if indexed:
        table=search_index.TABLES['seg'][0]
        candidates=[row[0] for row in db.execute('SELECT rowid FROM '+table+' WHERE '+table+' MATCH ? LIMIT 257',indexed[1])]
        if len(candidates)<=256:
            if not candidates:return '0',[]
            refs=[row[0] for row in db.execute("SELECT DISTINCT s.ref FROM json_each(?) hit CROSS JOIN seg s WHERE s.id=hit.value AND s.kind='job' AND s.text LIKE ? ESCAPE '\\'",(json.dumps(candidates),like))]
            return 'COALESCE(j.ref,j.id) IN (SELECT value FROM json_each(?))',[json.dumps(refs)]
        if max(candidates)-min(candidates)>len(candidates)*4:
            # The full conjunction can repeatedly intersect enormous common
            # postings even when one required trigram is selective. Probe each
            # required anchor with a bounded count; only use one by itself when
            # its *entire* candidate set is known to be small. Literal LIKE
            # remains authoritative, so this never changes substring semantics.
            selected=indexed[1][0];best=16385
            for token in selected.split(' AND '):
                count=db.execute('SELECT COUNT(*) FROM (SELECT rowid FROM '+table+' WHERE '+table+' MATCH ? LIMIT 16385)',(token,)).fetchone()[0]
                if count<best:selected=token;best=count
            return ("COALESCE(j.ref,j.id) IN (SELECT s.ref FROM (SELECT rowid FROM "+table+
                    ' WHERE '+table+' MATCH ?) hit CROSS JOIN seg s WHERE s.id=hit.rowid '
                    "AND s.kind='job' AND s.ref IN (SELECT id FROM source_ids) AND s.text LIKE ? ESCAPE '\\')",
                    [selected,like])
    return "EXISTS(SELECT 1 FROM seg s WHERE s.kind='job' AND s.ref=COALESCE(j.ref,j.id) AND s.text LIKE ? ESCAPE '\\')",[like]


def predicate(rule,at):
    terms=[];args=[]
    for field,value in rule['filters'].items():
        if field in ('type','source','author','watch'):
            column={'type':'f.kind','source':'f.source','author':'f.author_key','watch':WATCH}[field]
            terms.append(column+' IN (SELECT value FROM json_each(?))');args.append(json.dumps(value))
        elif field=='tags':
            terms.append('EXISTS(SELECT 1 FROM json_each(f.tags) WHERE value IN (SELECT value FROM json_each(?)))');args.append(json.dumps(value))
        elif field in ('added','duration','size'):
            parts=[];column='f.'+field
            if value.get('unknown'):parts.append(column+' IS NULL')
            bounds=[]
            for key,operator in [('min','>='),('max','<=')]:
                if key in value:bounds.append(column+operator+'?');args.append(value[key])
            if bounds:parts.append('('+' AND '.join(bounds)+')')
            terms.append('('+' OR '.join(parts)+')')
        elif field=='subtitles':terms.append(SUBTITLES+('' if value else '=0'))
        elif field=='recent_days':terms.append('f.added>=? AND f.added<=?');args.extend([at-value*86400,at])
        elif field=='q':terms.append('instr(f.title_key,?)>0');args.append(value)
        elif field=='text':
            from . import search_index, library_search
            db=read_connection.connection()
            job_prefilter=search_index.job_condition(value,alias='m',db=db)
            like=library_search._literal(value)
            subtitles,subtitle_args=subtitle_keyword(value,like,db)
            fields=('title','url','analysis','files','transcript')
            if job_prefilter:
                table=search_index.TABLES['jobs'][0]
                metadata_from='(SELECT rowid FROM '+table+' WHERE '+table+' MATCH ?) hit CROSS JOIN jobs m'
                metadata_where='m.id=hit.rowid AND m.id IN (SELECT id FROM source_ids)'
                metadata_args=job_prefilter[1]
            else:
                metadata_from='jobs m';metadata_where='m.id IN (SELECT id FROM source_ids)';metadata_args=()
            terms.append('(instr(f.title_key,?)>0 OR COALESCE(j.ref,j.id) IN (SELECT m.id FROM '+metadata_from+' WHERE '+metadata_where+' AND ('+
                         ' OR '.join('m.'+field+" LIKE ? ESCAPE '\\'" for field in fields)+
                         ")) OR "+subtitles+")")
            args.extend([value.casefold(),*metadata_args,*([like]*len(fields)),*subtitle_args])
    return ' AND '.join(terms) or '1',args


def serializer():return URLSafeTimedSerializer(core.app.secret_key,salt='library-query-v1')


def query_revision(db,rule):
    base=db.execute('SELECT revision FROM library_fact_state WHERE id=1').fetchone()[0]
    if 'text' not in rule['filters']:return base
    text=db.execute('SELECT revision FROM library_query_text_state WHERE id=1').fetchone()[0]
    return str(base)+':'+str(text)


def create_smart_collection():
    from . import saved_search, board
    request.max_content_length=16384
    body=request.get_json(silent=True)
    if not isinstance(body,dict) or not {'name','rule'}<=set(body) or set(body)-{'name','rule','expected_private'}:raise ValueError('合集格式无效')
    if 'expected_private' in body and type(body['expected_private']) is not bool:raise ValueError('隐私标记无效')
    owner,private=saved_search._context()
    transfers.context()
    if body.get('expected_private') and not private:raise PermissionError('隐藏内容已锁定，请重新解锁后保存')
    name=saved_search._name(body['name']);rule=normalize(body['rule'])
    encoded=json.dumps(rule,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    if len(encoded)>8192:raise ValueError('合集条件过长')
    with board.mutation() as db,read_connection.using(db):
        transfers.authorize(db);saved_search._guard(owner,private)
        row=db.execute("SELECT * FROM saved_searches WHERE owner=? AND query=? AND mode='library' AND private=?",(owner,encoded,private)).fetchone()
        created=row is None
        if created:
            if db.execute('SELECT COUNT(*) FROM saved_searches WHERE owner=?',(owner,)).fetchone()[0]>=saved_search.OWNER_LIMIT:
                raise transfers.PageChanged('常用搜索和智能合集已达容量限制')
            now=time.time()
            ident=db.execute("INSERT INTO saved_searches(owner,name,query,mode,private,created,updated) VALUES(?,?,?,'library',?,?,?)",(owner,name,encoded,private,now,now)).lastrowid
            row=db.execute('SELECT * FROM saved_searches WHERE id=?',(ident,)).fetchone()
        transfers.authorize(db);saved_search._guard(owner,private)
    with core.db_lock:
        transfers.authorize(core.DB)
        with read_connection.using(core.DB):saved_search._guard(owner,private)
    return transfers.reply(item=saved_search._item(row),created=created)


def listing():
    if request.method=='POST':
        request.max_content_length=65536
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or 'rule' not in body or set(body)-{'rule','cursor','limit'}:raise ValueError('筛选请求格式无效')
        raw=json.dumps(body['rule'],ensure_ascii=False)
        limit=body.get('limit',30);cursor=body.get('cursor','')
        if type(limit) is not int or not isinstance(cursor,str):raise ValueError('分页参数无效')
        limit=str(limit)
    else:
        raw=request.args.get('rule','{"version":1}');limit=request.args.get('limit','30');cursor=request.args.get('cursor','')
    if len(raw)>8192:raise ValueError('筛选条件过长')
    try:rule=normalize(json.loads(raw))
    except (json.JSONDecodeError,TypeError):raise ValueError('筛选规则无效') from None
    if not limit.isascii() or not limit.isdecimal() or not 1<=int(limit)<=100:raise ValueError('每页最多 100 项')
    limit=int(limit)
    if len(cursor)>4096:raise ValueError('分页标识无效')
    with read_connection.snapshot(seconds=2) as db:
        transfers.authorize(db);where,scope_args,stamp,visibility=transfers.scope(db)
        state=library_facts.state()
        revision=query_revision(db,rule)
        if not state['initialized']:return transfers.reply(error='片库筛选索引正在准备，请稍后重试',indexing=True),503
        complete=bool(state['ready'])
        scope=hashlib.sha256(json.dumps([stamp,rule],sort_keys=True).encode()).hexdigest()
        at=time.time();anchor=None
        if cursor:
            try:saved=serializer().loads(cursor,max_age=3600)
            except (BadSignature,SignatureExpired):raise ValueError('分页已失效，请重新加载') from None
            if not isinstance(saved,dict) or saved.get('kind')!='cursor':raise ValueError('分页标识无效')
            if saved.get('visibility')!=visibility:raise PermissionError('访问范围已变化，请重新加载')
            if saved.get('scope')!=scope or saved.get('revision')!=revision:raise transfers.PageChanged('筛选结果已变化，请重新加载')
            anchor=saved.get('anchor');at=number(saved.get('at'))
            if type(anchor) is not int or not 0<anchor<2**63:raise ValueError('分页标识无效')
        condition,args=predicate(rule,at)
        column={'title':'f.title_key','author':'f.author_key'}.get(rule['sort']['field'],'f.'+rule['sort']['field'])
        text=rule['sort']['field'] in ('title','author')
        nulls='('+column+' IS NULL'+(" OR "+column+"=''" if text else '')+')'
        keys=[(nulls,'ASC'),('COALESCE('+column+(",'')" if text else ',0)'),rule['sort']['direction'].upper()),('j.id','DESC')]
        # Materialize only IDs and sort keys once. Count, anchor and page reuse
        # that match set; expensive subtitle/metadata predicates are not repeated.
        match_watch='watch' in rule['filters']
        common=visible_prefix(where)+', matches AS MATERIALIZED (SELECT j.id,'+','.join(expression+' AS k'+str(i) for i,(expression,_) in enumerate(keys))
        common+=' FROM visible v CROSS JOIN jobs j ON j.id=v.id CROSS JOIN library_facts f ON f.job_id=j.id '
        if match_watch:common+='LEFT JOIN watch w ON w.job_id=j.id AND w.owner=? '
        common+='WHERE ('+condition+')) '
        params=[*scope_args,*([g.owner] if match_watch else []),*args]
        after=[]
        if anchor:
            common+=', anchor AS MATERIALIZED (SELECT * FROM matches WHERE id=?) '
            params.append(anchor)
            for i,(_,direction) in enumerate(keys):
                clause=['m.k'+str(j)+'=a.k'+str(j) for j in range(i)]
                clause.append('m.k'+str(i)+('>' if direction=='ASC' else '<')+'a.k'+str(i))
                after.append('('+' AND '.join(clause)+')')
        order=lambda alias:','.join(alias+'.k'+str(i)+' '+direction for i,(_,direction) in enumerate(keys))
        common+=', page AS MATERIALIZED (SELECT m.* FROM matches m'+(' CROSS JOIN anchor a WHERE '+' OR '.join(after) if anchor else '')+' ORDER BY '+order('m')+' LIMIT ?) '
        common+=', stats AS (SELECT COUNT(*) total,'+('EXISTS(SELECT 1 FROM anchor)' if anchor else '1')+' anchor_present FROM matches) '
        select="SELECT f.*,j.status,(j.thumb IS NOT NULL AND j.thumb!='') has_cover,"+WATCH+' watch_state,'+SUBTITLES+' subtitles,stats.total _total,stats.anchor_present _anchor_present '
        sql=common+select+'FROM stats LEFT JOIN page p ON 1 LEFT JOIN jobs j ON j.id=p.id LEFT JOIN library_facts f ON f.job_id=p.id LEFT JOIN watch w ON w.job_id=p.id AND w.owner=? ORDER BY '+order('p')
        parameters=(*params,limit+1,g.owner)
        # SQL parameters include scope/filter bounds, owner, limit and anchor;
        # state versions additionally invalidate rows after any relevant write.
        cache_key=hashlib.sha256(json.dumps([str(core.DB_PATH),stamp,revision,complete,sql,parameters],sort_keys=True).encode()).hexdigest()
        rows=query_cache.library.read(cache_key,lambda:core.q(sql,parameters))
        total=rows[0]['_total']
        if anchor and not rows[0]['_anchor_present']:raise transfers.PageChanged('分页位置已变化，请重新加载')
        rows=[row for row in rows if row['job_id'] is not None]
        more=len(rows)>limit;items=[]
        for row in rows[:limit]:
            item={key:row[key] for key in ('title','author','kind','source','added','duration','size','status','watch_state')}
            item.update(id=row['job_id'],subtitles=bool(row['subtitles']),has_cover=bool(row['has_cover']),tags=json.loads(row['tags']));items.append(item)
        payload={'scope':scope,'visibility':visibility,'revision':revision,'at':at,'complete':complete}
        next_cursor=serializer().dumps({**payload,'kind':'cursor','anchor':rows[limit-1]['job_id']}) if more else None
        snapshot=serializer().dumps({**payload,'kind':'snapshot','total':total})
    # Use fresh autocommit reads for the final permission check. Waiting on
    # the shared writer mutex would couple this read-only endpoint to downloads.
    with read_connection.snapshot(seconds=2,pin=False) as live_db:
        transfers.authorize(live_db)
        if transfers.scope(live_db)[2]!=stamp:raise PermissionError('访问范围已变化，请重新加载')
        updated=query_revision(live_db,rule)!=revision
        if updated and cursor:raise transfers.PageChanged('筛选结果已变化，请重新加载')
    return transfers.reply(items=items,total=total,more=more and complete and not updated,next_cursor=next_cursor if complete and not updated else None,rule=rule,snapshot=snapshot if complete and not updated else None,revision=revision,evaluated_at=at,access_scope=stamp,library_updated=updated,indexing=not complete)


def install_routes(app):
    def guarded(function):
        def call():
            try:return function()
            except transfers.PageChanged as error:return transfers.reply(error=str(error),refresh_required=True),409
            except PermissionError as error:return transfers.reply(error=str(error)),403
            except ValueError as error:return transfers.reply(error=str(error)),400
            except sqlite3.OperationalError as error:
                if any(word in str(error).lower() for word in ('interrupted','busy','locked')):return transfers.reply(error='筛选查询暂时繁忙，请稍后重试'),503
                raise
        return call
    app.add_url_rule('/api/library/query',view_func=guarded(listing),endpoint='library_query',methods=['GET','POST'])
    from . import library_selection
    app.add_url_rule('/api/library/selection/preview',view_func=guarded(library_selection.preview),endpoint='library_selection_preview',methods=['POST'])
    app.add_url_rule('/api/library/selection/excluded',view_func=guarded(library_selection.excluded_page),endpoint='library_selection_excluded',methods=['POST'])
    app.add_url_rule('/api/library/selection/commit',view_func=guarded(library_selection.commit),endpoint='library_selection_commit',methods=['POST'])
    app.add_url_rule('/api/library/collections',view_func=guarded(create_smart_collection),endpoint='library_smart_collection_create',methods=['POST'])

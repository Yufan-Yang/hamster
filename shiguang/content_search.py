"""Account-bound, independently revalidated citations for cross-content searches."""
import datetime
import re
from zoneinfo import ZoneInfo
import hashlib
import hmac
import json
import math
import os
import sqlite3
import stat
import threading
import time

from flask import g,jsonify,request
from . import core,read_connection,search_index,thumbnail_access,transfers


ZONE=ZoneInfo("Asia/Shanghai")
_parsers=threading.BoundedSemaphore(2)


def enabled():
    if os.environ.get('GRABBER_CONTENT_SEARCH')!='1' or not g.user:
        return False
    raw=os.environ.get('GRABBER_CONTENT_USERS')
    if raw is None:
        return True
    try:
        names=json.loads(raw)
    except ValueError:
        return False
    return isinstance(names,list) and all(isinstance(n,str) and n for n in names) and g.user in names


def authorize(db):
    from . import web
    if not enabled() or not g.user or web.revealed():raise PermissionError()
    transfers.authorize(db)
    for name in ('privacy_job_ids','source_hidden_ids','hidden_ids','note_source_rows'):
        g.pop(name,None)
    return web.privacy_job_ids()


def excerpt(value,term):
    at=value.lower().find(term.lower())
    if at<0:return None
    return ('…' if at>36 else '')+value[max(0,at-36):at+len(term)+60]+('…' if at+len(term)+60<len(value) else '')


def signature(row):
    content=json.dumps([g.owner,dict(row)],sort_keys=True,ensure_ascii=False).encode()
    return hmac.new(core.app.secret_key.encode(),b'content-source-v1:'+content,hashlib.sha256).hexdigest()


# Every branch returns a stable identifier and enough information to reject an
# edited source. SQL identifiers never come from a client.
SOURCES={
    'video':("""SELECT j.id id,0 part,0 t,j.title title,j.title body,j.files revision,j.created created
                 FROM jobs j WHERE j.owner=? AND j.status='done'""",'j.title','j.id'),
    'subtitle':("""SELECT j.id id,s.part part,s.t t,j.title title,s.text body,j.files revision,s.id cue
                    FROM seg s JOIN jobs j ON j.id=s.ref WHERE j.owner=? AND j.status='done'
                    AND s.kind='job' AND s.src IN ('字幕','译文') AND s.t>=0 AND s.part>=0""",'s.text','s.id'),
    'book':("""SELECT b.id id,c.idx part,0 t,b.title title,c.text body,b.version revision,b.created created
                FROM books b JOIN book_ch c ON b.id=c.book WHERE b.owner=? AND b.status='ready'
                AND c.idx>=0 AND c.idx<b.chapters""",'c.text','b.id'),
    'note':("""SELECT id,0 part,0 t,'随记' title,text body,updated revision,created,source_position anchor
                FROM notes WHERE owner=?""",'text','id')
}


def proof_for(row,kind,hidden):
    if kind in ('video','subtitle'):
        if row['id'] in hidden or not isinstance(row['t'],(float,int)) or not math.isfinite(row['t']):return False
        from . import library
        items=library.playable({'files':json.loads(row['revision'] or '[]')})
        if type(row['part']) is not int or not 0<=row['part']<len(items):return False
        from . import media_metadata
        try:
            with media_metadata.source_file(items[row['part']]['path']) as source:
                return signature(dict(row,media_version=source['version']))
        except (OSError,media_metadata.MediaMetadataError):return False
    if kind=='book':
        try:
            pack=(core.BOOKS_DIR/f"{row['id']}.pack.json.gz").lstat()
        except OSError:return False
        if not stat.S_ISREG(pack.st_mode) or not pack.st_size:return False
        return signature(dict(row,pack=[pack.st_dev,pack.st_ino,pack.st_size,pack.st_mtime_ns]))
    if kind=='note' and row['anchor']:
        from . import note_sources
        try:ref=note_sources.parse(json.loads(row['anchor']))
        except (TypeError,ValueError):return False
        if ref['kind']=='film' and ref['id'] in hidden:return False
        if not note_sources.display(ref,g.owner):return False
    return signature(row)


def date_span(term):
    """Recognize complete local calendar dates/months without guessing ambiguous numbers."""
    match=re.fullmatch(r'(\d{4})(?:年(\d{1,2})月(?:(\d{1,2})日)?|-(\d{1,2})(?:-(\d{1,2}))?)',term)
    if not match:return None
    year=int(match[1])
    month=int(match[2] or match[4])
    day=match[3] or match[5]
    try:
        start=datetime.datetime(year,month,int(day or 1),tzinfo=ZONE)
        end=start+datetime.timedelta(days=1) if day else start.replace(year=year+int(month==12),month=month%12+1)
        return start.timestamp(),end.timestamp()
    except (ValueError,OverflowError):return None


def find(db,term,hidden):
    hits=[]
    span=date_span(term)
    words=list(dict.fromkeys(term.split()))
    if len(words)>8:words=[term]
    for kind,(sql,column,ident) in SOURCES.items():
        args=[g.owner]
        if kind=='subtitle':
            condition=search_index.segment_condition(max(words,key=len),alias='s',db=db)
            if condition:
                sql+=' AND '+condition[0]
                args.extend(condition[1])
        if kind in ('video','subtitle') and hidden:
            sql+=' AND j.id NOT IN (SELECT value FROM json_each(?))'
            args.append(json.dumps(sorted(hidden)))
        predicate=' AND '.join(f'instr(lower({column}),lower(?))>0' for _ in words)
        args.extend(words)
        if span and kind!='subtitle':
            created={'book':'b.created','video':'j.created','note':'created'}[kind]
            predicate=f'({predicate}) OR ({created}>=? AND {created}<?)'
            args.extend(span)
        sql+=f' AND ({predicate}) ORDER BY {ident} DESC LIMIT 80'
        seen={}
        for row in db.execute(sql,args):
            if seen.get(row['id'],0)>=3:continue
            proof=proof_for(row,kind,hidden)
            if not proof:continue
            text=excerpt(row['body'] or '',term)
            label=''
            if not text and span:
                label='添加日期 · '+datetime.datetime.fromtimestamp(row['created'],ZONE).strftime('%Y-%m-%d')
                text=(row['body'] or '')[:100]
            elif not text and len(words)>1:
                label='同时包含 · '+'、'.join(words)
                text=' … '.join(dict.fromkeys(excerpt(row['body'],word) for word in words))
            if not text:continue
            seen[row['id']]=seen.get(row['id'],0)+1
            rank=(0 if row['body'].lower()==term.lower() else 1 if kind=='video' else 2,
                  seen[row['id']],len(text),-row['id'])
            hits.append((rank,dict(kind=kind,id=row['id'],part=row['part'],seconds=row['t'],
                                   cue=row['cue'] if kind=='subtitle' else 0,title=row['title'] or '未命名',
                                   text=text,reason=label,match='' if span and label else words[0] if label else term,
                                   proof=proof)))
    return [hit for _,hit in sorted(hits,key=lambda pair:pair[0])[:30]]


def resolve(db,hit,hidden):
    if not isinstance(hit,dict) or not isinstance(hit.get('kind'),str) or hit['kind'] not in SOURCES:
        raise PermissionError()
    kind=hit['kind']
    if any(type(hit.get(k))!=int or not 0<=hit[k]<2**63 for k in ('id','part','cue')):raise PermissionError()
    sql,_,ident=SOURCES[kind]
    args=[g.owner,hit['cue'] if kind=='subtitle' else hit['id']]
    sql+=f' AND {ident}=?'
    if kind=='book':
        sql+=' AND c.idx=?'
        args.append(hit['part'])
    row=db.execute(sql,args).fetchone()
    proof=row and proof_for(row,kind,hidden)
    if (not proof or row['id']!=hit['id'] or row['part']!=hit['part']
            or not isinstance(hit.get('proof'),str) or not hmac.compare_digest(proof.encode(),hit['proof'].encode())):
        raise PermissionError()
    if 'recommendation' in hit and not any(item['proof']==hit['proof'] and item['recommendation']==hit['recommendation']
                                           for item in recommendations(db,hidden)):
        raise PermissionError()
    return dict(kind=kind,id=row['id'],part=row['part'],seconds=row['t'],version=row['revision'] if kind=='book' else None)


@core.app.post('/api/content-search')
def content_search():
    body=request.get_json(silent=True)
    if not isinstance(body,dict):return thumbnail_access.denied()
    try:
        with read_connection.snapshot(seconds=4) as db:
            hidden=authorize(db)
            if 'source' in body:
                result=dict(source=resolve(db,body['source'],hidden))
            else:
                term=body.get('q')
                if not isinstance(term,str) or not 1<=len(term.strip())<=128 or any(ord(c)<32 for c in term):
                    return jsonify(error='请输入 1 至 128 个字符'),400
                result=dict(hits=find(db,term.strip(),hidden))
        # A lock, source edit or deletion during the scan invalidates the previous snapshot.
        with read_connection.snapshot(seconds=3) as db:
            hidden=authorize(db)
            g.pop('note_source_rows',None)
            if 'source' in body:resolve(db,body['source'],hidden)
            else:
                for hit in result['hits']:resolve(db,hit,hidden)
        return thumbnail_access.no_store(jsonify(storage_owner=g.owner,**result))
    except (ValueError,OSError,TypeError):return thumbnail_access.denied()
    except sqlite3.OperationalError:return jsonify(error='检索繁忙，请缩短查询范围后重试'),503


@core.app.post('/api/content-search/validate')
def validate_content_sources():
    """Recheck visible citations without repeating the search or calling a model."""
    request.max_content_length=32768
    body=request.get_json(silent=True)
    items=body.get('items') if isinstance(body,dict) else None
    if not isinstance(items,list) or not 1<=len(items)<=50:
        return thumbnail_access.denied()
    try:
        with read_connection.snapshot(seconds=3) as db:
            hidden=authorize(db)
            live=None
            for hit in items:
                if not isinstance(hit,dict):raise PermissionError()
                source=dict(hit)
                if 'recommendation' in source:
                    if live is None:
                        live={h['proof']:h['recommendation'] for h in recommendations(db,hidden)}
                    proof=source.get('proof')
                    if not isinstance(proof,str) or proof not in live or live[proof]!=source.pop('recommendation'):
                        raise PermissionError()
                resolve(db,source,hidden)
        return thumbnail_access.no_store(jsonify(storage_owner=g.owner,valid=True))
    except (ValueError,TypeError,OSError,sqlite3.OperationalError):
        return thumbnail_access.denied()


@core.app.post('/api/content-search/related')
def related_content():
    """Send only the explicit query to the configured parser, never library excerpts."""
    from . import llm
    body=request.get_json(silent=True)
    term=body.get('q') if isinstance(body,dict) else None
    if not isinstance(term,str) or not 1<=len(term.strip())<=128 or any(ord(c)<32 for c in term):
        return jsonify(error='关键词无效'),400
    try:
        with read_connection.snapshot() as db:authorize(db)
        if not core.LLM_API_KEY or os.environ.get('GRABBER_CONTENT_SEMANTIC')!='1':
            return thumbnail_access.no_store(jsonify(storage_owner=g.owner,hits=[],offline=True))
        if not _parsers.acquire(blocking=False):
            return jsonify(error='语义检索繁忙'),503
        try:
            parsed=llm.parse_query(term.strip(),'',time.strftime('%Y-%m-%d'))
            words=list(dict.fromkeys(w.strip() for w in parsed['keywords'] if isinstance(w,str)
                                      and 1<=len(w.strip())<=64 and w.strip().lower()!=term.strip().lower()
                                      and not any(ord(c)<32 for c in w)))[:4]
        except Exception:
            return thumbnail_access.no_store(jsonify(storage_owner=g.owner,hits=[],offline=True))
        finally:
            _parsers.release()
        matches={}
        with read_connection.snapshot(seconds=5) as db:
            hidden=authorize(db)
            for word in words:
                for hit in find(db,word,hidden):
                    matches.setdefault(hit['proof'],dict(hit,matched=[]))['matched'].append(word)
        hits=sorted(matches.values(),key=lambda hit:-len(hit['matched']))[:20]
        with read_connection.snapshot(seconds=3) as db:
            hidden=authorize(db)
            for hit in hits:resolve(db,hit,hidden)
        return thumbnail_access.no_store(jsonify(storage_owner=g.owner,hits=hits,offline=False))
    except (ValueError,OSError,TypeError):return thumbnail_access.denied()
    except sqlite3.OperationalError:return jsonify(error='语义检索繁忙'),503


def install(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS content_preferences(
        owner TEXT PRIMARY KEY,personalized INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS content_feedback(
        owner TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(owner,kind,value));
    """)


def preferences(db):
    setting=db.execute('SELECT personalized FROM content_preferences WHERE owner=?',(g.owner,)).fetchone()
    return bool(setting and setting[0])


def recommendations(db,hidden):
    if not preferences(db):return []
    rejected=set()
    muted=set()
    for item in db.execute('SELECT kind,value FROM content_feedback WHERE owner=?',(g.owner,)):
        (muted if item['kind']=='source' else rejected).add(item['value'])
    seeds={}
    def metadata(row):
        data=json.loads(row['analysis'] or '{}')
        tags=data.get('tags') or []
        return str(data.get('creator') or '').strip(),[t for t in tags if isinstance(t,str) and 0<len(t.strip())<=64]
    for row in db.execute("""SELECT j.id,j.analysis FROM watch w JOIN jobs j ON j.id=w.job_id
        WHERE w.owner=? AND j.owner=? AND j.status='done' AND (w.pos>0 OR w.done=1)
        ORDER BY w.updated DESC LIMIT 40""",(g.owner,g.owner)):
        if row['id'] in hidden or str(row['id']) in rejected:continue
        creator,tags=metadata(row)
        if creator in muted:continue
        for tag in tags:seeds.setdefault(tag,row['id'])
    if not seeds:return []
    found=[]
    for item in db.execute("""SELECT j.id,j.analysis FROM jobs j WHERE j.owner=? AND j.status='done'
        AND NOT EXISTS (SELECT 1 FROM watch WHERE owner=? AND job_id=j.id AND (pos>0 OR done=1))
        ORDER BY j.id DESC LIMIT 500""",(g.owner,g.owner)):
        if item['id'] in hidden or str(item['id']) in rejected:continue
        creator,tags=metadata(item)
        shared=sorted(set(tags).intersection(seeds))
        if not shared or creator in muted:continue
        row=db.execute(SOURCES['video'][0]+' AND j.id=?',(g.owner,item['id'])).fetchone()
        proof=proof_for(row,'video',hidden)
        if not proof:continue
        origin=seeds[shared[0]]
        reason='与最近观看内容共有标签「'+'、'.join(shared[:3])+'」'
        explanation=signature(dict(proof=proof,creator=creator,origin=origin,tags=shared))
        found.append((len(shared),dict(kind='video',id=row['id'],part=0,cue=0,seconds=0,
                    title=row['title'] or '未命名',text=reason,creator=creator,proof=proof,recommendation=explanation)))
        if len(found)>=30:break
    return [item for _,item in sorted(found,key=lambda x:-x[0])[:8]]


@core.app.post('/api/content-search/preferences')
def content_preferences():
    from . import board
    body=request.get_json(silent=True)
    if not isinstance(body,dict):return thumbnail_access.denied()
    action=body.get('action','list')
    try:
        if action!='list':
            with board.mutation() as db,read_connection.using(db):
                hidden=authorize(db)
                if action in ('on','off'):
                    db.execute('INSERT OR REPLACE INTO content_preferences VALUES(?,?)',(g.owner,int(action=='on')))
                elif action=='reset':
                    db.execute('DELETE FROM content_feedback WHERE owner=?',(g.owner,))
                elif action in ('source','dismiss'):
                    hit=next((h for h in recommendations(db,hidden) if h['recommendation']==body.get('recommendation')),None)
                    if not hit:raise PermissionError()
                    value=hit['creator'] if action=='source' else str(hit['id'])
                    if not value:raise PermissionError()
                    db.execute('INSERT OR IGNORE INTO content_feedback VALUES(?,?,?)',(g.owner,action,value))
                else:raise PermissionError()
        with read_connection.snapshot(seconds=3) as db:
            hidden=authorize(db)
            hits=recommendations(db,hidden)
        with read_connection.snapshot(seconds=3) as db:
            hidden=authorize(db)
            live={h['recommendation'] for h in recommendations(db,hidden)}
            return thumbnail_access.no_store(jsonify(storage_owner=g.owner,personalized=preferences(db),
                hits=[h for h in hits if h['recommendation'] in live]))
    except (TypeError,ValueError,OSError):return thumbnail_access.denied()

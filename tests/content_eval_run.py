"""Synthetic retrieval regression. The expected answers are NOT human-reviewed."""
import csv,datetime,gzip,hashlib,json,os,shutil,statistics,subprocess,sys,tempfile,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance_fixture import prepare
DATA=Path(__file__).with_name('content_eval')


def load(name):
    with (DATA/(name+'.tsv')).open(encoding='utf8') as f:return list(csv.DictReader(f,delimiter='\t'))


def run(output):
    os.environ.update(GRABBER_CONTENT_SEARCH='1',GRABBER_CONTENT_SEMANTIC='0')
    questions=load('queries')
    assert len(questions)>=50 and len(set(q['query'] for q in questions))==len(questions)
    report=dict(scope='synthetic, not human-labelled; Flask client, authenticated; model disabled',model_calls=0,
                model_cost=0,hashes={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in DATA.glob('*.tsv')},rows=[])
    def save():Path(output).write_text(json.dumps(report,ensure_ascii=False,indent=2))
    with tempfile.TemporaryDirectory() as tmp:
        core,_=prepare(tmp,300,1000)
        from shiguang import search_index,browse_index,library_facts
        seed=core.MEDIA/'sample.mp4'
        subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                        '-t','20','-c:v','libx264','-threads','1',str(seed)],check=True)
        core.BOOKS_DIR.mkdir(exist_ok=True)
        owner='user:performance-qa'
        mapping={}
        records={}
        with core.db_lock,core.DB as db:
            for i,row in enumerate(load('library')):
                key=row['key']
                created=datetime.datetime.fromisoformat(row['date']+'T12:00:00+08:00').timestamp()
                path=core.MEDIA/(key+'.mp4')
                shutil.copyfile(seed,path)
                t=3+i
                path.with_suffix('.srt').write_text(f"1\n00:00:{t:02d},000 --> 00:00:{t+2:02d},000\n{row['cue']}\n")
                jid=db.execute("""INSERT INTO jobs(owner,url,title,status,analysis,files,created,updated)
                    VALUES(?,?,?,'done',?,?,?,?)""",(owner,'https://example.test/qa/'+key,row['title'],
                    json.dumps(dict(title=row['title'],library='Videos')),json.dumps([str(path)]),created,created)).lastrowid
                db.execute("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,?,'字幕',?)",(jid,t,row['cue']))
                bid=db.execute("""INSERT INTO books(owner,title,view,fmt,chapters,status,created,updated)
                    VALUES(?,?,'flow','txt',1,'ready',?,?)""",(owner,'工作手册 '+key,created,created)).lastrowid
                db.execute("INSERT INTO book_ch(book,idx,title,text,chars) VALUES(?,0,'第一章',?,?)",
                           (bid,row['chapter'],len(row['chapter'])))
                pack=dict(id=bid,v=1,view='flow',lang='zh',toc=[dict(t='第一章',ch=0,lv=0)],
                          chapters=[dict(t='第一章',h='<p>'+row['chapter']+'</p>',n=len(row['chapter']))],res=[])
                (core.BOOKS_DIR/f'{bid}.pack.json.gz').write_bytes(gzip.compress(json.dumps(pack).encode()))
                nid=db.execute('INSERT INTO notes(owner,text,created,updated) VALUES(?,?,?,?)',
                               (owner,row['note'],created,created)).lastrowid
                for kind,ident in [('video',jid),('subtitle',jid),('book',bid),('note',nid)]:
                    mapping[kind,ident]=key+'.'+kind
                records[key]=dict(row,t=t)
        for name in search_index.TABLES:
            while not search_index.status()[name]['ready']:search_index.build_batch(core.DB,name,1000)
        while not browse_index.state()['ready']:browse_index.build_batch()
        while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
        c=core.app.test_client()
        assert c.post('/api/login',json={'name':'performance-qa','password':'disposable-qa-password'}).status_code==200
        def label(kind,ident):return mapping.get((kind,ident),'distractor')
        def verify(hit):
            reply=c.post('/api/content-search',json={'source':hit})
            if reply.status_code!=200:return False
            ref=reply.json['source']
            kind,ident=ref['kind'],ref['id']
            key=label(kind,ident).split('.')[0]
            if key not in records:return False
            original=records[key]
            if kind in ('subtitle','video'):
                with c.get(f'/play/{ident}/0',headers={'Range':'bytes=0-255'}) as stream:
                    if stream.status_code!=206 or len(stream.data)!=256:return False
                if kind=='subtitle':
                    report.setdefault('time_errors',[]).append(abs(ref['seconds']-original['t']))
                    return ref['part']==0 and original['cue']==hit['text'] and abs(ref['seconds']-original['t'])<=5
                return hit['title']==original['title']
            if kind=='book':
                pack=c.get(f'/api/books/{ident}/pack').json
                return original['chapter'] in pack['chapters'][ref['part']]['h']
            return any(n['id']==ident and n['text']==original['note'] for n in c.get('/api/notes').json['notes'])
        for i,q in enumerate(questions):
            result=dict(q)
            labels=set(q['expected'].split(','))
            for mode in (['old','new'] if i%2 else ['new','old']):
                start=time.perf_counter()
                if mode=='new':resp=c.post('/api/content-search',json=dict(q=q['query']))
                else:resp=c.get('/api/jobs',query_string=dict(q=q['query'],mode='exact',compact=1,limit=5))
                result[mode+'_ms']=round((time.perf_counter()-start)*1000,3)
                assert resp.status_code==200,(q,resp.status_code,resp.data[:100])
                if mode=='old':
                    top=[label('subtitle' if v.get('hits') else 'video',v['id']) for v in resp.json['jobs'][:5]]
                else:
                    hits=resp.json['hits']
                    top=[label(h['kind'],h['id']) for h in hits[:5]]
                    result['valid']=[verify(hit) for hit in hits]
                result[mode]=top
                result[mode+'_hit']=bool(labels.intersection(top))
                result[mode+'_all']=labels.issubset(top)
            report['rows'].append(result)
            save()
        rows=report['rows']
        report['metrics']={m:dict(top5=sum(r[m+'_hit'] for r in rows),all_targets=sum(r[m+'_all'] for r in rows),
             median_ms=statistics.median(r[m+'_ms'] for r in rows),by_group={g:sum(r[m+'_hit'] for r in rows if r['group']==g)
             for g in sorted(set(r['group'] for r in rows))}) for m in ['old','new']}
        valid=[v for r in rows for v in r['valid']]
        report.update(valid=sum(valid),citations=len(valid))
        save()
        print(report['metrics'],report['valid'],report['citations'])
        print('misses',[r['query'] for r in rows if not r['new_hit']])
        core.DB.close()


if __name__=='__main__':run(sys.argv[1])

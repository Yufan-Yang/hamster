"""Synthetic library shared by isolated performance servers. No production state."""
import json
import os
from pathlib import Path
import time


def prepare(root, jobs=3000, segments=100000, other_owner_fraction=.1, shared_reference=False):
    if not .1 <= other_owner_fraction <= .5:
        raise ValueError('invalid synthetic owner fraction')
    root = Path(root)
    os.environ.update(DB_PATH=str(root/'test.db'),STATE_DIR=str(root/'state'),MEDIA_ROOT=str(root/'media'),
                      GRABBER_PASSWORD='',LLM_API_KEY='',TELEGRAM_BOT_TOKEN='',PLEX_TOKEN='',COMPUTE_TOKEN='qa-only')
    from werkzeug.security import generate_password_hash
    from shiguang import core, web, browse_index, search_index
    core.MEDIA.mkdir()
    core.init_db()
    web.setup_app()
    now = time.time()
    password_hash=generate_password_hash('disposable-qa-password')
    for name,admin in [('performance-qa',False),('other',False),('performance-admin',True)]:
        core.q('INSERT INTO users(name,pw,admin,created) VALUES(?,?,?,?)',(name,password_hash,int(admin),now))
    rows = []
    for i in range(jobs):
        if i < jobs*2//3:
            group = i%200
            title = f'Series {group:03} episode {i//200+1}'
            analysis = {'library':'TV','show':f'Series {group:03}','title':title,'creator':f'Author {i%20}'}
        else:
            letters, value = '', i
            while value:
                letters = chr(65+value%26)+letters
                value //= 26
            title = 'Standalone clip '+letters
            analysis = {'library':'Videos','title':title,'creator':f'Author {i%20}'}
        foreign = (i%10)*10+(i//10)%10 < round(other_owner_fraction*100)
        rows.append(('user:other' if foreign else 'user:performance-qa',f'https://example.test/{i}',
                     title,json.dumps(analysis),now-i,now-i))
    with core.db_lock:
        core.DB.executemany("INSERT INTO jobs(owner,url,title,status,analysis,created,updated) VALUES(?,?,?,'done',?,?,?)",rows)
        core.DB.executemany("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,?,'subtitle',?)",
                            ((i%jobs+1,float(i//jobs),f'Synthetic transcript sentence {i%100}') for i in range(segments)))
        eligible = list(core.DB.execute("SELECT id FROM jobs WHERE owner='user:performance-qa' ORDER BY id LIMIT 100"))
        core.DB.executemany("INSERT INTO watch(owner,job_id,pos,dur,updated) VALUES('user:performance-qa',?,10,60,?)",
                            ((r['id'],now) for r in eligible))
        core.DB.commit()
    shared_id=None
    if shared_reference:
        source=core.q("SELECT id FROM jobs WHERE owner='user:other' ORDER BY id LIMIT 1",one=True)['id']
        core.q("INSERT INTO jobs(owner,url,title,status,ref,analysis,source,created,updated) VALUES('user:performance-qa','https://example.test/granted-shared','Shared synthetic reference','linked',?,?,'qa:shared',?,?)",(source,json.dumps({'title':'Shared synthetic reference'}),now,now))
        shared_id=core.q('SELECT MAX(id) FROM jobs',one=True)[0]
    seed_ownership={row['owner']:row['n'] for row in core.q('SELECT owner,COUNT(*) n FROM jobs GROUP BY owner')}
    started = time.monotonic()
    while not browse_index.state()['ready']:
        browse_index.build_batch()
        if time.monotonic()-started > 120:
            raise RuntimeError('projection initialization exceeded 120 seconds')
    return core, {'jobs':jobs,'segments':segments,'watch_records':len(eligible),'seed':1,
                  'other_owner_fraction':seed_ownership.get('user:other',0)/sum(seed_ownership.values()),'seed_ownership':seed_ownership,
                  'accounts':[{'name':'performance-qa','admin':False},{'name':'other','admin':False},{'name':'performance-admin','admin':True}],
                  'shared_reference_id':shared_id,'browse_index':{**browse_index.state(),'build_seconds':time.monotonic()-started},
                  'search_index':search_index.status()}

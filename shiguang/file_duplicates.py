"""Content-only suggestions. No destructive action is triggered by a digest."""
import contextlib
import hashlib
import json
import os
import threading
from flask import g,jsonify,request
from . import core,file_browser,file_index,file_links,read_connection,thumbnail_access


def install(db):
    db.executescript("""
    CREATE INDEX IF NOT EXISTS files_size ON file_nodes(root,state,directory,size);
    CREATE TABLE IF NOT EXISTS file_digests(
        id TEXT PRIMARY KEY,version TEXT NOT NULL,sha TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS files_digest ON file_digests(sha,id);
    CREATE TRIGGER IF NOT EXISTS file_digest_removed AFTER DELETE ON file_nodes
    BEGIN DELETE FROM file_digests WHERE id=old.id; END;
    """)


def enabled():
    return 'duplicates' in os.environ.get('GRABBER_FILE_OPERATIONS','').split(',')


def scan(owner,rid,progress):
    with read_connection.snapshot() as db:
        root=file_index.authorized(db,owner,rid)
        if file_browser.configured().get(root['path'])!=owner:raise PermissionError()
        hidden,_=file_links.visibility(db,owner,rid)
        rows=db.execute("""WITH visible AS (
            SELECT id,size,version FROM file_nodes WHERE root=? AND state='available' AND directory=0
            AND id NOT IN (SELECT value FROM json_each(?)))
            SELECT id,version FROM visible WHERE size IN
              (SELECT size FROM visible GROUP BY size HAVING count(*)>1) ORDER BY size,id""",
            (rid,json.dumps(sorted(hidden)))).fetchall()
    progress.update(total=len(rows),checked=0,skipped=0)
    for row in rows:
        if not enabled():raise PermissionError()
        try:
            with contextlib.ExitStack() as stack:
                with read_connection.snapshot() as db:
                    root=file_index.authorized(db,owner,rid)
                    if file_browser.configured().get(root['path'])!=owner:raise PermissionError()
                    if not file_links.can_read(db,owner,row['id']):raise PermissionError()
                    stream=stack.enter_context(file_index.open_file(db,owner,rid,row['id']))
                    if file_index.version(os.fstat(stream.fileno()))!=row['version']:raise PermissionError()
                    cached=db.execute('SELECT sha FROM file_digests WHERE id=? AND version=?',
                                      (row['id'],row['version'])).fetchone()
                if not cached:
                    hasher=hashlib.sha256()
                    while data:=stream.read(1024*1024):
                        if not enabled():raise PermissionError()
                        hasher.update(data)
                    if file_index.version(os.fstat(stream.fileno()))!=row['version']:raise PermissionError()
            if not cached:
                with core.db_lock,core.DB:
                    core.DB.execute('INSERT OR REPLACE INTO file_digests VALUES(?,?,?)',
                                    (row['id'],row['version'],hasher.hexdigest()))
            progress['checked']+=1
        except OSError:
            progress['skipped']+=1


_running={}
_lock=threading.Lock()


def worker(owner,rid,progress):
    try:
        scan(owner,rid,progress)
        progress['state']='done'
    except Exception:
        core.app.logger.exception('file duplicate check failed')
        progress['state']='failed'


@core.app.route('/api/files/<rid>/duplicates',methods=['GET','POST'])
@file_browser.endpoint
def duplicate_suggestions(db,rid):
    if not enabled():raise PermissionError()
    key=(g.owner,rid)
    with _lock:
        progress=_running.get(key,dict(state='idle'))
        if request.method=='POST' and progress['state']!='running':
            progress=_running[key]=dict(state='running',checked=0,skipped=0)
            threading.Thread(target=worker,args=(*key,progress),daemon=True,name='file-digests').start()
        status=dict(progress)
    if status['state']!='done':return jsonify(status=status,groups=[])
    after=request.args.get('after','')
    rows=db.execute("""WITH visible AS (
        SELECT f.id,f.name,f.parent,f.size,f.version,d.sha FROM file_nodes f
        JOIN file_digests d ON d.id=f.id AND d.version=f.version WHERE f.root=? AND f.state='available'
        AND f.directory=0 AND d.sha>? AND f.id NOT IN (SELECT value FROM json_each(?)))
        SELECT * FROM visible WHERE sha IN (SELECT sha FROM visible GROUP BY sha,size
        HAVING count(*)>1 ORDER BY sha LIMIT 21) ORDER BY sha,id""",
        (rid,after,json.dumps(sorted(g.file_blocked))))
    groups={}
    for row in rows:
        group=groups.setdefault(row['sha'],dict(sha=row['sha'],size=row['size'],count=0,items=[]))
        if len(groups)>20:break
        if len(group['items'])<20:
            try:
                with file_index.open_file(db,g.owner,rid,row['id']):pass
            except OSError:continue
            group['items'].append(dict(id=row['id'],name=row['name'],parent=row['parent']))
        group['count']+=1
    values=list(groups.values())
    return thumbnail_access.no_store(jsonify(status=status,groups=[v for v in values[:20] if len(v['items'])>1],
                                              next=values[19]['sha'] if len(values)>20 else None))

"""Reconcile explicit file roots with job references outside request handlers."""
import json
import os
from pathlib import Path
from . import core, thumbnail_access


def install(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS file_link_queue(job INTEGER PRIMARY KEY,revision INTEGER NOT NULL);
    CREATE TRIGGER IF NOT EXISTS file_job_added AFTER INSERT ON jobs
    WHEN (instr(new.files,'/Files/') OR instr(new.thumb,'/Files/'))
      AND EXISTS(SELECT 1 FROM file_roots WHERE enabled=1)
    BEGIN
        INSERT INTO file_link_queue VALUES(new.id,1)
        ON CONFLICT(job) DO UPDATE SET revision=revision+1;
    END;
    CREATE TRIGGER IF NOT EXISTS file_job_changed AFTER UPDATE OF files,thumb,ref ON jobs
    WHEN (new.files IS NOT old.files OR new.thumb IS NOT old.thumb OR new.ref IS NOT old.ref)
      AND (instr(new.files,'/Files/') OR instr(new.thumb,'/Files/') OR instr(old.files,'/Files/') OR instr(old.thumb,'/Files/'))
      AND EXISTS(SELECT 1 FROM file_roots WHERE enabled=1)
    BEGIN
        INSERT INTO file_link_queue VALUES(new.id,1)
        ON CONFLICT(job) DO UPDATE SET revision=revision+1;
    END;
    CREATE TRIGGER IF NOT EXISTS file_job_removed AFTER DELETE ON jobs
    BEGIN
        UPDATE file_nodes SET state='review' WHERE id IN (SELECT file_id FROM file_links WHERE job=old.id);
        DELETE FROM file_links WHERE job=old.id;
        DELETE FROM file_link_queue WHERE job=old.id;
    END;
    CREATE TABLE IF NOT EXISTS file_changed_roots(root TEXT PRIMARY KEY);
    CREATE TRIGGER IF NOT EXISTS file_node_new AFTER INSERT ON file_nodes
    BEGIN
        INSERT OR IGNORE INTO file_changed_roots VALUES(new.root);
    END;
    CREATE TRIGGER IF NOT EXISTS file_root_scanned AFTER UPDATE OF state ON file_roots
    WHEN new.state='ready' AND old.state!='ready' AND
      (new.generation=1 OR EXISTS(SELECT 1 FROM file_changed_roots WHERE root=new.id))
    BEGIN
        DELETE FROM file_changed_roots WHERE root=new.id;
        INSERT INTO file_link_queue SELECT id,1 FROM jobs WHERE instr(files,'/Files/') OR instr(thumb,'/Files/')
        ON CONFLICT(job) DO UPDATE SET revision=revision+1;
    END;
    """)


def references(row,roots,db):
    paths=json.loads(row['files'] or '[]')
    if not isinstance(paths,list):raise ValueError('invalid media references')
    media=[Path(p) for p in paths if isinstance(p,str) and Path(p).suffix.lower() in core.VIDEO_EXT|core.AUDIO_EXT]
    links=set()
    for root in roots:
        base=Path(root['path'])
        def locate(path):
            configured=Path(os.path.abspath(core.MEDIA))
            path=Path(os.path.abspath(path))
            if path.is_relative_to(configured):
                path=core.MEDIA.resolve()/path.relative_to(configured)
            if not path.is_relative_to(base):return None
            return db.execute("SELECT id,parent FROM file_nodes WHERE root=? AND rel=? AND directory=0",
                              (root['id'],str(path.relative_to(base)))).fetchone()
        for n,path in enumerate(media):
            node=locate(path)
            if not node:continue
            links.add((node['id'],row['id'],n,'media'))
            prefix=path.stem+'.'
            for side in db.execute("SELECT id,name FROM file_nodes WHERE root=? AND parent=? AND directory=0 AND name>=? AND name<?",
                                   (root['id'],node['parent'],prefix,path.stem+'/')):
                ext=Path(side['name']).suffix.lower()
                if ext in core.SUB_EXT:links.add((side['id'],row['id'],n,'subtitle'))
                elif ext in ('.jpg','.jpeg','.png','.webp'):links.add((side['id'],row['id'],n,'cover'))
        if row['thumb']:
            thumb=locate(Path(row['thumb']))
            if thumb:links.add((thumb['id'],row['id'],0,'cover'))
    return links


def reconcile(db,limit=100):
    roots=db.execute("SELECT id,path FROM file_roots WHERE enabled=1").fetchall()
    work=db.execute("""SELECT j.id,j.files,j.thumb,q.revision FROM file_link_queue q
                       JOIN jobs j ON j.id=q.job ORDER BY q.job LIMIT ?""",(limit,)).fetchall()
    pending=[(row,references(row,roots,db)) for row in work]
    with db:
        for row,links in pending:
            changed=db.execute('DELETE FROM file_link_queue WHERE job=? AND revision=?',(row['id'],row['revision']))
            if not changed.rowcount:continue
            old={r[0] for r in db.execute('SELECT file_id FROM file_links WHERE job=?',(row['id'],))}
            db.execute('DELETE FROM file_links WHERE job=?',(row['id'],))
            db.executemany('INSERT INTO file_links VALUES(?,?,?,?)',links)
            for ident in old-{link[0] for link in links}:
                db.execute("UPDATE file_nodes SET state='review' WHERE id=?",(ident,))
    return len(pending)


def private_job(db,owner,jid):
    row=thumbnail_access._row(db,jid)
    return (not row or row['owner']!=owner or row['status']!='done'
            or thumbnail_access._private(db,row,owner))


def can_read(db,owner,ident):
    if db.execute('SELECT 1 FROM file_link_queue LIMIT 1').fetchone():return False
    return not any(private_job(db,owner,r[0]) for r in
                   db.execute('SELECT DISTINCT job FROM file_links WHERE file_id=?',(ident,)))


def visibility(db,owner,rid):
    """Conceal private-only branches, retaining a neutral label for shared ancestors."""
    if db.execute('SELECT 1 FROM file_link_queue LIMIT 1').fetchone():raise PermissionError()
    jobs=db.execute("""SELECT DISTINCT l.job FROM file_links l JOIN file_nodes f ON f.id=l.file_id
                       WHERE f.root=? AND f.state='available'""",(rid,))
    private=[r[0] for r in jobs if private_job(db,owner,r[0])]
    if not private:return set(),set()
    rows=db.execute("""WITH RECURSIVE ancestors(id,parent,directory,depth) AS (
          SELECT f.id,f.parent,f.directory,0 FROM file_nodes f JOIN file_links l ON f.id=l.file_id
          WHERE f.root=? AND f.state='available' AND l.job IN (SELECT value FROM json_each(?))
          UNION SELECT f.id,f.parent,f.directory,a.depth+1 FROM file_nodes f JOIN ancestors a ON f.id=a.parent)
        SELECT id,parent,directory,max(depth) FROM ancestors GROUP BY id ORDER BY max(depth)""",
        (rid,json.dumps(private))).fetchall()
    hidden=set()
    masked=set()
    hidden_count={}
    for ident,parent,folder,_ in rows:
        if folder:
            count=db.execute("SELECT count(*) FROM file_nodes WHERE root=? AND parent=? AND state='available'",
                             (rid,ident)).fetchone()[0]
            if count>hidden_count.get(ident,0):
                masked.add(ident)
                continue
        hidden.add(ident)
        hidden_count[parent]=hidden_count.get(parent,0)+1
    return hidden,masked

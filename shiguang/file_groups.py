"""Plan and replay no-replace moves for a media part and its sidecars."""
import json
import os
from pathlib import Path
import stat
import time

from . import core, file_index as catalog, file_links, housekeeping


def validate(db,root,plan):
    jid=plan['job']
    row=db.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone()
    if (not row or row['owner']!=root['owner'] or row['status']!='done' or row['ref']
            or row['files']!=plan['files'] or row['thumb']!=plan['thumb']
            or file_links.private_job(db,root['owner'],jid)):
        raise PermissionError()
    if (db.execute('SELECT 1 FROM jobs WHERE ref=? LIMIT 1',(jid,)).fetchone()
            or db.execute('SELECT 1 FROM shares WHERE job_id=? AND revoked=0 LIMIT 1',(jid,)).fetchone()
            or housekeeping._referenced_elsewhere(list(plan['paths']),jid,db)):
        raise ValueError('共享文件暂不可移动')
    for ident in plan['members']:
        if db.execute('SELECT 1 FROM file_links WHERE file_id=? AND (job!=? OR part!=?)',
                      (ident,jid,plan['part'])).fetchone():
            raise ValueError('存在其他分集引用')


def attach(db,root,plan,node,links,destination=None):
    from .file_operations import entry,parent
    if len(links)!=1 or links[0]['role']!='media':
        raise ValueError('请从对应的视频文件操作')
    jid,part=links[0]['job'],links[0]['part']
    row=db.execute('SELECT files,thumb FROM jobs WHERE id=?',(jid,)).fetchone()
    old=Path(node['name'])
    new=Path(plan['name'])
    if new.suffix!=old.suffix:raise ValueError('请保留原视频扩展名')
    members={node['id']:dict(plan)}
    paths={}
    destination=destination or root
    target_base=Path(destination['path'])
    base=Path(root['path'])
    def aliases(rel):
        yield str(base/rel)
        yield str(core.MEDIA/base.relative_to(core.MEDIA.resolve())/rel)
    for path in aliases(node['rel']):
        paths[path]=str(target_base/plan['rel'])
    with parent(db,root,plan['source']) as (src,_),parent(db,destination,plan['parent']) as (dst,rel):
        sides=db.execute("""SELECT DISTINCT f.* FROM file_nodes f JOIN file_links l ON l.file_id=f.id
            WHERE l.job=? AND l.part=? AND l.role IN ('subtitle','cover')""",(jid,part))
        for side in sides:
            if side['parent']!=node['parent'] or side['state']!='available':raise ValueError('附属文件目录需要核对')
            name=side['name']
            if name.startswith(old.stem+'.'):
                name=new.stem+name[len(old.stem):]
            if name==side['name'] and plan['parent']==side['parent']:continue
            target=str(Path(rel)/name)
            if (not catalog.allowed(name) or entry(dst,name) or db.execute(
                    'SELECT 1 FROM file_nodes WHERE root=? AND rel=?',(destination['id'],target)).fetchone()):
                raise ValueError('字幕或封面目标冲突')
            st=entry(src,side['name'])
            if not st or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or catalog.version(st)!=side['version']:
                raise ValueError('附属文件已变化')
            members[side['id']]=dict(old=side['name'],name=name,rel=target,dev=st.st_dev,ino=st.st_ino,
                                    size=st.st_size,modified=st.st_mtime_ns,version=side['version'])
            for path in aliases(side['rel']):paths[path]=str(target_base/target)
        if len({m['name'] for m in members.values()})!=len(members):raise ValueError('目标重名')
        for fd,stem,field in ((src,old.stem,'old'),(dst,new.stem,'name')):
            expected={m[field] for m in members.values()}
            for candidate in os.listdir(fd):
                if (candidate.startswith(stem+'.') and Path(candidate).suffix.lower() in housekeeping.ATTACHMENTS
                        and candidate not in expected):
                    raise ValueError('目录中有未关联的字幕或封面，请先核对')
    if not any(f in paths and paths[f]==str(target_base/plan['rel']) for f in json.loads(row['files'])):
        raise ValueError('视频路径已变化')
    plan.update(job=jid,part=part,files=row['files'],thumb=row['thumb'],members=members,paths=paths)
    validate(db,root,plan)


def publish(db,root,plan,src,dst,hook):
    from .file_operations import entry,no_replace
    validate(db,root,plan)
    states=[]
    for ident,m in plan['members'].items():
        old=entry(src,m['old'])
        new=entry(dst,m['name'])
        if old:
            if new or catalog.version(old)!=m['version']:raise ValueError('文件或目标已变化')
        elif not new or (new.st_dev,new.st_ino,new.st_size,new.st_mtime_ns)!=tuple(m[k] for k in ('dev','ino','size','modified')):
            raise ValueError('无法确认已发布文件')
        states.append((ident,m,bool(old)))
    for ident,m,pending in states:
        if pending:
            no_replace(src,m['old'],dst,m['name'])
            os.fsync(dst)
            os.fsync(src)
            hook('published')
        st=entry(dst,m['name'])
        if not st or (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)!=tuple(m[k] for k in ('dev','ino','size','modified')):
            raise ValueError('文件需要人工核对')
        db.execute('UPDATE file_nodes SET name=?,rel=?,parent=?,version=? WHERE id=?',
                   (m['name'],m['rel'],plan['parent'],catalog.version(st),ident))
    relink(db,plan)


def relink(db,plan):
    paths=plan['paths']
    db.execute('UPDATE jobs SET files=?,thumb=?,updated=? WHERE id=?',
               (json.dumps([paths.get(x,x) for x in json.loads(plan['files'])]),paths.get(plan['thumb'],plan['thumb']),
                time.time(),plan['job']))
    db.execute('DELETE FROM file_link_queue WHERE job=?',(plan['job'],))

"""Bound watch decoration to visible cards, preserving off-page resume and ownership."""
import json
from unittest.mock import patch
import crawl_home_search as fixture
from shiguang import core,web

case=fixture.HomeSearchTests()
try:
 case.setUp()
 ids=[case.job('user:alice',f'entry {i}') for i in range(120)]
 core.DB.executemany("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,0,100,1,1)",[(100000+i,)for i in range(20000)])
 core.DB.commit()
 core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,17,100,0,9999999999)",(ids[0],))
 core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:bob',?,77,100,0,9999999999)",(ids[0],))
 original=web.q
 counts=[]
 def traced(sql,*args,**kwargs):
  result=original(sql,*args,**kwargs)
  if sql.startswith('SELECT * FROM watch'):
   counts.append(len(result))
  return result
 with patch.object(web,'q',traced):
  response=case.alice.get('/api/jobs?compact=1&limit=30')
 assert response.status_code==200
 jobs=response.get_json()['jobs']
 resumed=next(j for j in jobs if j['id']==ids[0])
 assert resumed['watch']['pos']==17
 assert counts and max(counts)<=len(jobs) and max(counts)==1,counts
 print(json.dumps(dict(history_rows=20002,watch_rows_returned=counts,off_page_resume=True,other_owner_excluded=True)))
finally:
 case.doCleanups()

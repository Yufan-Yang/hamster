"""Compare full legacy response with 100 distinct synthetic files, including grant reuse."""
import hashlib
import json
from pathlib import Path
import sqlite3
import statistics
import time
from unittest.mock import patch
import crawl_home_search as fixture
from shiguang import core


def run():
    case=fixture.HomeSearchTests()
    try:
        case.setUp()
        media=case.path/'media'
        media.mkdir()
        with patch.object(core,'MEDIA',media):
            for i in range(100):
                jid=case.job('user:alice',f'entry {i}')
                path=media/f'part-{i}.mp4'
                path.write_bytes(bytes(range(256))*4)
                core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(path)]),jid))
            report={'count':100,'times':[],'connections':[],'timing':[],
                    'source':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in Path('shiguang').glob('*.py')}}
            previous = None
            for _ in range(8):
                with patch.object(sqlite3,'connect',wraps=sqlite3.connect) as connect:
                    start=time.perf_counter()
                    response=case.alice.get('/api/jobs?limit=100')
                    elapsed=(time.perf_counter()-start)*1000
                assert response.status_code==200
                jobs=response.json['jobs']
                assert len(jobs)==100 and all(len(row['media'])==1 for row in jobs)
                tokens=[row['media'][0]['src'] for row in jobs]
                assert len(set(tokens))==100
                if report['times']:
                    assert previous==tokens
                previous=tokens
                report['times'].append(elapsed)
                report['connections'].append(connect.call_count)
                report['timing'].append(response.headers['Server-Timing'])
            report['warm_median_ms']=statistics.median(report['times'][1:])
            report['cold_ms']=report['times'][0]
            print(json.dumps(report))
    finally:
        case.doCleanups()


if __name__=='__main__':
    run()

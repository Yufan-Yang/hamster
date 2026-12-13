"""Trace synthetic player opens. Row counts mean rows fetched, not SQLite pages visited."""
from collections import defaultdict
from pathlib import Path
import hashlib
import json
import statistics
import time
from unittest.mock import patch
import crawl_home_search as fixture
from shiguang import core, web


def run():
    case = fixture.HomeSearchTests()
    try:
        case.setUp()
        core.DB.executemany("""INSERT INTO jobs(owner,url,key,status,title,analysis,files,created,updated)
                            VALUES(?,?,?,'done','lesson',?,'[]',?,?)""",
                            [('user:bob' if i % 3 == 0 else 'user:alice', f'https://example.test/{i}', str(i),
                              json.dumps({'library':'Videos','folder':str(i % 13)}), i, i) for i in range(3000)])
        core.DB.commit()
        jid = core.DB.execute("SELECT id FROM jobs WHERE owner='user:alice' ORDER BY id DESC LIMIT 1").fetchone()[0]
        target = f'/api/jobs?only=1&ids={jid}'
        report = {'sqlite':core.sqlite3.sqlite_version, 'jobs':3000,
                  'scope':'Flask test client, synthetic detail without media; trace counts web.q only',
                  'web_sha256':hashlib.sha256(Path(web.__file__).read_bytes()).hexdigest()}
        for label, path in [('regular',target), ('detail',target+'&detail=1')]:
            queries = []
            q = web.q
            def trace(sql, args=(), one=False):
                start = time.perf_counter()
                value = q(sql, args, one)
                elapsed = (time.perf_counter()-start)*1000
                if sql.lstrip().upper().startswith(('SELECT','WITH')):
                    plan = core.DB.execute('EXPLAIN QUERY PLAN '+sql,args).fetchall()
                    queries.append(dict(statement=hashlib.sha256(sql.encode()).hexdigest()[:16],
                                        plan=[row[3] for row in plan],rows=int(value is not None) if one else len(value),
                                        elapsed_ms=elapsed))
                return value
            with patch.object(web,'q',trace):
                response = case.alice.get(path)
                assert response.status_code == 200 and response.json['jobs'][0]['id'] == jid
            report[label] = dict(bytes=len(response.data),timing=response.headers['Server-Timing'],
                                 queries=queries,rows=sum(q['rows'] for q in queries))
        timings = defaultdict(list)
        for i in range(105):
            order = ('regular','detail')
            for label in order if i%2 else reversed(order):
                start = time.perf_counter()
                response = case.alice.get(target + ('&detail=1' if label=='detail' else ''))
                elapsed = (time.perf_counter()-start)*1000
                assert response.status_code==200
                if label=='regular':
                    full=response.json['jobs']
                else:
                    detail=response.json['jobs']
                if i>=5:
                    timings[label].append(elapsed)
            assert full==detail
        for name,values in timings.items():
            report[name].update(samples_ms=values,p50=statistics.median(values),
                                p95=sorted(values)[94],maximum=max(values))
        print(json.dumps(report,indent=2))
    finally:
        case.doCleanups()


if __name__=='__main__':
    run()

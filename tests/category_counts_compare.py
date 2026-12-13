"""Time only the visible-category aggregation on a disposable 3,000-job database."""
import json
import math
import time
from flask import g
import crawl_home_search as fixture
from shiguang import core, web


def previous():
    scope, args = web.scope_sql()
    hidden = web.hidden_ids()
    counts = {}
    for row in core.q(f"SELECT id, {web.CATEGORY_SQL} cat FROM jobs WHERE {scope} AND status IN ('done', 'linked')", args):
        if row['id'] not in hidden:
            counts[row['cat']] = counts.get(row['cat'], 0) + 1
    return counts


def compare():
    case = fixture.HomeSearchTests()
    try:
        case.setUp()
        core.DB.executemany("""INSERT INTO jobs(owner,url,key,status,title,analysis,files,created,updated)
                            VALUES(?,?,?,'done','lesson',?,'[]',?,?)""",
                            [('user:bob' if i % 3 == 0 else 'user:alice', f'https://example.test/{i}', str(i),
                              json.dumps({'library':'Videos','folder':str(i % 13)}),i,i) for i in range(3000)])
        core.DB.commit()
        with core.app.test_request_context('/api/jobs'):
            g.owner = 'user:alice'
            for admin in (False, True):
                g.admin = admin
                for n in (0, 600):
                    g.hidden_ids = set(range(1, n + 1))
                    expected = previous()
                    values = {'old': [], 'new': []}
                    for i in range(105):
                        pair = [('old', previous), ('new', web.category_counts)]
                        for name, fn in pair if i % 2 else reversed(pair):
                            start = time.perf_counter()
                            result = fn()
                            elapsed = 1000 * (time.perf_counter() - start)
                            assert result == expected
                            if i >= 5:
                                values[name].append(elapsed)
                    print(json.dumps(dict(admin=admin, hidden=n, total=sum(expected.values()),
                                          elapsed_ms=values, p95_ms={k:sorted(v)[math.ceil(.95*len(v))-1] for k,v in values.items()})))
    finally:
        case.doCleanups()


if __name__ == '__main__':
    compare()

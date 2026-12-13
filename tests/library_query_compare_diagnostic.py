#!/usr/bin/env python3
"""Compare captured old/new scoped SQL on a preserved synthetic database only."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import time

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--db',type=Path,required=True)
parser.add_argument('--before',type=Path,required=True)
parser.add_argument('--after',type=Path,required=True)
parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
path=args.db.resolve()
assert path.name=='test.db' and path.parent.name.startswith('shiguang-query-') and path.is_relative_to('/mnt/disk1')
before=json.loads(args.before.read_text());after=json.loads(args.after.read_text())
assert set(before['cases'])==set(after['cases'])
report={'scope':'read-only equality of old and new captured SQL counts and ordered first page on synthetic backup; not HTTP performance acceptance',
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'before_sha256':hashlib.sha256(args.before.read_bytes()).hexdigest(),
        'after_sha256':hashlib.sha256(args.after.read_bytes()).hexdigest(),'cases':{}}
db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('PRAGMA cache_size=-2048')
def run(statement):
    assert statement['sql'].startswith('WITH visible AS')
    started=time.monotonic()
    db.set_progress_handler(lambda:int(time.monotonic()-started>10),1000)
    rows=db.execute(statement['sql'],statement['params']).fetchall()
    return rows,time.monotonic()-started
try:
    for name,old in before['cases'].items():
        count=next(item for item in old['statements'] if item['kind']=='count')
        page=next(item for item in old['statements'] if item['kind']=='page')
        combined=next(item for item in after['cases'][name]['statements'] if item['kind']=='combined')
        old_count,t_count=run(count);old_page,t_page=run(page);new,t_new=run(combined)
        expected_count=old_count[0][0];expected_ids=[row['job_id'] for row in old_page]
        actual_count=new[0]['_total'];actual_ids=[row['job_id'] for row in new if row['job_id'] is not None]
        result={'old_total':expected_count,'new_total':actual_count,'old_page_ids':expected_ids,'new_page_ids':actual_ids,
                'old_count_seconds':t_count,'old_page_seconds':t_page,'new_combined_seconds':t_new,
                'equal':expected_count==actual_count and expected_ids==actual_ids}
        report['cases'][name]=result
        args.output.write_text(json.dumps(report,indent=2)+'\n')
        print(name,result['equal'],expected_count,round(t_count+t_page,3),round(t_new,3),flush=True)
    report['passed']=all(item['equal'] for item in report['cases'].values())
except BaseException as error:
    report['passed']=False;report['error']=repr(error);raise
finally:
    db.close();args.output.write_text(json.dumps(report,indent=2)+'\n')
assert report['passed']

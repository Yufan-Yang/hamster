#!/usr/bin/env python3
"""Normal API selection of a complete expanded synthetic library, not loaded DOM."""
import argparse
import hashlib
import http.cookiejar
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
import urllib.request
import uuid

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url',required=True);parser.add_argument('--source-manifest',type=Path,required=True)
parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
address=urlsplit(args.url)
assert address.scheme=='http' and address.hostname in ('127.0.0.1','localhost') and not address.query and not address.fragment and not address.username
opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
report={'scope':'expanded synthetic library all-matches add with exclusions, receipt replay and sampled destination order; not full per-item order audit or browser timing',
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'requests':[],'checks':{}}
args.output.parent.mkdir(parents=True,exist_ok=True)
target=None
def call(path,data=None):
    started=time.monotonic()
    request=urllib.request.Request(args.url.rstrip('/')+path,data=json.dumps(data).encode() if data is not None else None,headers={'Content-Type':'application/json'})
    try:
        with opener.open(request,timeout=60) as response:
            payload=json.loads(response.read());report['requests'].append({'path':path,'status':response.status,'seconds':time.monotonic()-started});return payload
    except urllib.error.HTTPError as error:
        report['requests'].append({'path':path,'status':error.code,'seconds':time.monotonic()-started,'response':error.read().decode()});raise
try:
    fixture=call('/api/performance_fixture/status')
    assert fixture.get('load_fixture') is True and fixture['jobs']==30000 and fixture['segments']==1000000
    manifest=json.loads(args.source_manifest.read_text())
    assert all(fixture['source_sha256'].get(name)==item['candidate_sha256'] for name,item in manifest['files'].items())
    report['server_pid']=fixture['pid'];report['source_manifest_sha256']=hashlib.sha256(args.source_manifest.read_bytes()).hexdigest()
    call('/api/login',{'name':'performance-qa','password':'disposable-qa-password'})
    target=call('/api/collections',{'name':'Expanded QA '+uuid.uuid4().hex})['item']['id']
    listing=call('/api/library/query',{'rule':{'version':1,'sort':{'field':'added','direction':'desc'}},'limit':30})
    assert listing['total']>26000 and len(listing['items'])==30 and listing['snapshot'] and not listing['indexing']
    excluded=[item['id'] for item in listing['items'][:20]];selected=listing['total']-len(excluded)
    value={'rule':listing['rule'],'snapshot':listing['snapshot'],'selection':{'mode':'all','exclude':excluded},'target':target}
    review=call('/api/library/selection/preview',value)
    assert (review['matched'],review['selected'],review['excluded'],review['will_add'])==(listing['total'],selected,20,selected)
    commit={**value,'confirmation':review['confirmation'],'request_id':'expanded-selection-'+uuid.uuid4().hex}
    result=call('/api/library/selection/commit',commit)
    assert result['added']==selected and result['selected']==selected and not result['replayed']
    replay=call('/api/library/selection/commit',commit)
    assert replay['replayed'] and replay['added']==selected and replay['target_id']==target
    first=call('/api/collections/'+str(target)+'?limit=100')
    assert first['total']==selected and not set(excluded)&{item['id'] for item in first['items']}
    assert [item['id'] for item in first['items'][:10]]==[item['id'] for item in listing['items'][20:]]
    last=call('/api/collections/'+str(target)+'?limit=100&offset='+str(selected-100))
    assert len(last['items'])==100 and not last['more'] and last['total']==selected
    assert not set(excluded)&{item['id'] for item in last['items']}
    review_again=call('/api/library/selection/preview',value)
    assert review_again['already_present']==selected and review_again['will_add']==0
    report['checks']={'all_matching_not_just_loaded_page':True,'excluded_and_sampled_order':True,'receipt_replay_no_duplicate_members':True,'first_and_last_destination_pages':True}
    report.update(matched=listing['total'],selected=selected,excluded=excluded,passed=True)
except BaseException as error:
    report.update(passed=False,error=repr(error));raise
finally:
    if target is not None:
        try:call('/api/collections/'+str(target)+'/delete',{});report['cleanup']=True
        except Exception as error:report['cleanup']=False;report['cleanup_error']=repr(error);report['passed']=False
    args.output.write_text(json.dumps(report,indent=2)+'\n')
assert report['passed']

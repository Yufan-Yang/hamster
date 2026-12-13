#!/usr/bin/env python3
"""Normal A/B/admin login, privacy lock and revoked-device checks on a disposable fixture."""
import argparse,hashlib,json
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--url',required=True);parser.add_argument('--source-manifest',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
address=urlsplit(args.url)
if address.scheme!='http' or address.hostname not in ('127.0.0.1','localhost') or address.query or address.fragment or address.username:parser.error('only a loopback disposable fixture')
url=args.url.rstrip('/');args.output.parent.mkdir(parents=True,exist_ok=True)
report={'scope':'normal API logins on a disposable synthetic fixture; restores privacy and disposes sessions; no forged production sessions',
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'checks':{},'counts':{}}
rule={'version':1,'filters':{},'sort':{'field':'added','direction':'desc'}}
with sync_playwright() as pw:
    contexts=[];hidden_id=None;clients={}
    try:
        probe=pw.request.new_context(base_url=url);contexts.append(probe)
        response=probe.get('/api/performance_fixture/status');assert response.ok;fixture=response.json();assert fixture.get('load_fixture') is True
        assert {item['name'] for item in fixture['accounts']}=={'performance-qa','other','performance-admin'}
        manifest=json.loads(args.source_manifest.read_text())
        for name,item in manifest['files'].items():assert fixture['source_sha256'].get(name)==item['candidate_sha256'],name
        report['server_pid']=fixture['pid'];report['server_sources']=fixture['source_sha256'];report['fixture_harness_sha256']=fixture['harness_sha256']
        expected={'performance-qa':fixture['seed_ownership']['user:performance-qa']+1,'other':fixture['seed_ownership']['user:other']}
        expected['performance-admin']=sum(fixture['seed_ownership'].values())+1
        def login(name):
            client=pw.request.new_context(base_url=url);contexts.append(client)
            assert client.post('/api/login',data={'name':name,'password':'disposable-qa-password'}).ok
            return client
        def listing(client,headers=None,filters=None):
            response=client.post('/api/library/query',data={'rule':{**rule,'filters':filters or {}},'limit':30},headers=headers)
            assert response.ok,(response.status,response.json())
            return response.json()
        first={}
        for name in ('performance-qa','other','performance-admin'):
            client=login(name);clients[name]=client;result=listing(client)
            assert result['storage_owner']=='user:'+name and result['total']==expected[name],(name,result['total'],expected[name])
            assert not result['indexing'];first[name]=result;report['counts'][name]=result['total']
        a,b=clients['performance-qa'],clients['other'];a_id=first['performance-qa']['items'][0]['id'];b_id=first['other']['items'][0]['id']
        assert not {item['id'] for item in first['performance-qa']['items']}&{item['id'] for item in first['other']['items']}
        assert a.get(f'/api/jobs?only=1&ids={b_id}').json()['jobs']==[]
        assert b.get(f'/api/jobs?only=1&ids={a_id}').json()['jobs']==[]
        report['checks']['normal_and_admin_counts_and_cross_owner_denials']=True
        if fixture.get('shared_reference_id'):
            shared=listing(a,filters={'source':['qa:shared']});assert shared['total']==1 and shared['items'][0]['id']==fixture['shared_reference_id']
            assert listing(b,filters={'source':['qa:shared']})['total']==0
            report['checks']['owned_reference_visible_without_foreign_record_access']=True
        token=a.post('/api/privacy/unlock',data={'password':'disposable-qa-password'}).json()['token'];headers={'X-Privacy-Token':token}
        assert a.post('/api/privacy/ids',headers=headers,data={'ids':[a_id],'hidden':True}).ok;hidden_id=a_id
        assert listing(a)['total']==expected['performance-qa']-1
        assert a.get(f'/api/jobs?only=1&ids={a_id}').json()['jobs']==[]
        assert a.post('/api/privacy',headers=headers,data={'reveal':True}).ok
        private=listing(a,headers=headers);assert private['total']==1 and private['items'][0]['id']==a_id
        assert a.post('/api/privacy/lock',headers=headers).status==204
        denied=a.post('/api/library/query',headers=headers,data={'rule':rule});assert denied.status==403
        assert not denied.json().get('items')
        # Restore the fixture before timing: this is an actual password unlock,
        # never a manually minted session or production signing key.
        restore=a.post('/api/privacy/unlock',data={'password':'disposable-qa-password'}).json()['token'];restore_headers={'X-Privacy-Token':restore}
        assert a.post('/api/privacy/ids',headers=restore_headers,data={'ids':[a_id],'hidden':False}).ok
        assert a.post('/api/privacy/lock',headers=restore_headers).status==204;hidden_id=None
        assert listing(a)['total']==expected['performance-qa'];assert listing(b)['total']==expected['other']
        report['checks']['private_reveal_lock_old_token_denial_and_restored_fixture']=True
        secondary=login('performance-qa')
        device=next(cookie['value'] for cookie in secondary.storage_state()['cookies'] if cookie['name']=='grabber_device')
        assert a.post('/api/devices/'+device+'/remove').ok
        denied=secondary.post('/api/library/query',headers={'X-Storage-Owner':'user:performance-qa'},data={'rule':rule})
        assert denied.status in (403,409) and not denied.json().get('items')
        assert listing(a)['total']==expected['performance-qa']
        report['checks']['device_revocation_rejects_stale_account_scope']=True
        switch=login('performance-qa');assert switch.post('/api/login',data={'name':'other','password':'disposable-qa-password'}).ok
        denied=switch.post('/api/library/query',headers={'X-Storage-Owner':'user:performance-qa'},data={'rule':rule});assert denied.status in (403,409)
        assert listing(switch)['storage_owner']=='user:other' and listing(switch)['total']==expected['other']
        report['checks']['account_switch_rejects_former_scope']=True
        report['passed']=True
    except BaseException as error:report['failure']=repr(error);report['passed']=False;raise
    finally:
        if hidden_id is not None and 'performance-qa' in clients:
            try:
                cleanup=clients['performance-qa'];token=cleanup.post('/api/privacy/unlock',data={'password':'disposable-qa-password'}).json()['token'];headers={'X-Privacy-Token':token}
                assert cleanup.post('/api/privacy/ids',headers=headers,data={'ids':[hidden_id],'hidden':False}).ok
                assert cleanup.post('/api/privacy/lock',headers=headers).status==204
                report['cleanup_restored_privacy']=True
            except Exception as error:report['cleanup_error']=repr(error);report['passed']=False
        for context in contexts:context.dispose()
        report['harness_unchanged_during_run']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()==report['harness_sha256'];report['passed']=report.get('passed',False) and report['harness_unchanged_during_run'];args.output.write_text(json.dumps(report,indent=2)+'\n')
assert report['passed']

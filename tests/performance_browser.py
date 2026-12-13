#!/usr/bin/env python3
"""Isolated real-browser timing fault injection and repeatable API baseline.

No production database, credentials, media, or external requests are used.
"""
import argparse
import json
import hashlib
import re
import logging
import math
import os
import platform
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import threading
import time
from unittest.mock import patch

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--navigations', type=int, default=0)
parser.add_argument('--samples', type=int, default=100)
parser.add_argument('--segments', type=int, default=100000)
parser.add_argument('--jobs', type=int, default=3000)
parser.add_argument('--browse-cursor', action='store_true')
parser.add_argument('--deferred-metadata', action='store_true')
parser.add_argument('--dataset', choices=('mixed', 'large-series'), default='mixed')
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
if not 0 <= args.navigations <= 1000 or not 5 <= args.samples <= 1000 or not 10 <= args.jobs <= 30000 or not 0 <= args.segments <= 1000000:
    parser.error('invalid sample count or dataset size')
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
from werkzeug.security import generate_password_hash

with tempfile.TemporaryDirectory(prefix='shiguang-performance-') as temp:
    root = Path(temp)
    os.environ.update(DB_PATH=str(root / 'test.db'), STATE_DIR=str(root / 'state'), MEDIA_ROOT=str(root / 'media'),
                      GRABBER_PASSWORD='', LLM_API_KEY='', TELEGRAM_BOT_TOKEN='', PLEX_TOKEN='', COMPUTE_TOKEN='qa-only')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from shiguang import core, web
    core.MEDIA.mkdir()
    core.init_db()
    web.setup_app()
    core.q('INSERT INTO users(name,pw,admin,created) VALUES(?,?,0,?)',
           ('performance-qa', generate_password_hash('disposable-qa-password'), time.time()))
    now = time.time()
    rows = []
    for i in range(args.jobs):
        title = f'Lesson {i}'
        analysis = {'library': 'Videos', 'title': title, 'creator': f'Author {i%20}'}
        if args.dataset == 'mixed':
            if i < args.jobs*2//3:
                group = i % 200
                title = f'Series {group:03} episode {i//200+1}'
                analysis.update(library='TV', show=f'Series {group:03}', title=title)
            else:
                # Avoid accidental series inference from numbered standalone titles.
                letters, value = '', i
                while value:
                    letters = chr(65 + value % 26) + letters
                    value //= 26
                title = 'Standalone clip ' + letters
                analysis['title'] = title
        rows.append(('user:other' if i % 10 == 0 else 'user:performance-qa', f'https://example.test/{i}',
                     title, json.dumps(analysis), now-i, now-i))
    with core.db_lock:
        core.DB.executemany("INSERT INTO jobs(owner,url,title,status,analysis,created,updated) VALUES(?,?,?,'done',?,?,?)", rows)
        core.DB.executemany("INSERT INTO seg(kind,ref,part,t,src,text) VALUES('job',?,0,?,'subtitle',?)",
                            ((i % args.jobs + 1, float(i//args.jobs), f'Synthetic transcript sentence {i%100}') for i in range(args.segments)))
        eligible = list(core.DB.execute("SELECT id FROM jobs WHERE owner='user:performance-qa' ORDER BY id LIMIT 100"))
        core.DB.executemany("INSERT INTO watch(owner,job_id,pos,dur,updated) VALUES('user:performance-qa',?,10,60,?)",
                            ((row['id'], now) for row in eligible))
        core.DB.commit()
    if args.browse_cursor:
        from shiguang import browse_index
        index_started = time.monotonic()
        for _ in range(args.jobs+1):
            browse_index.build_batch()
            if browse_index.state()['ready']:
                break
        assert browse_index.state()['ready']
        index_seconds = time.monotonic()-index_started
    faults = {'delay': 0, 'metadata_delay': 0}
    from flask import request
    @core.app.before_request
    def injected_delay():
        if request.path == '/api/jobs' and faults['delay']:
            time.sleep(faults['delay'])
        if request.path == '/api/library/metadata' and faults['metadata_delay']:
            time.sleep(faults['metadata_delay'])
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    samples = []
    class Capture(logging.Handler):
        def emit(self, record):
            if record.msg.startswith('client_timing'):
                samples.append({'id': record.args[0], 'outcome': record.args[1], 'points': record.args[2]})
    handler = Capture()
    core.app.logger.addHandler(handler)
    core.app.logger.setLevel(logging.WARNING)
    server = make_server('127.0.0.1', 0, core.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_port}'
    report = {'schema': 1, 'runtime': {'os': platform.system(), 'architecture': platform.machine(), 'python': platform.python_version(), 'sqlite': __import__('sqlite3').sqlite_version, 'cpu_count': os.cpu_count()}, 'environment': 'isolated synthetic metadata, no media playback or worker load', 'fault_navigation_cache':'disabled by Playwright routing',
              'api_request_mode': 'deferred-first-30' if args.deferred_metadata else 'legacy-grouped-100', 'jobs': args.jobs, 'segments': args.segments, 'watch_records': len(eligible), 'dataset': args.dataset, 'samples_per_group': args.samples, 'faults': [], 'api': {},
              'source_sha256': {str(p.relative_to(Path(__file__).resolve().parents[1])): hashlib.sha256(p.read_bytes()).hexdigest() for p in [Path(__file__).resolve().parents[1]/name for name in ('index.html','shiguang/core.py','shiguang/web.py','shiguang/performance.py','shiguang/read_connection.py','shiguang/browse_index.py','shiguang/main.py')] if p.is_file()}}
    from shiguang import search_index
    report['index_state'] = search_index.status()
    if args.browse_cursor:
        report['browse_index'] = {**browse_index.state(), 'build_seconds':index_seconds}
    report['database_bytes'] = (root / 'test.db').stat().st_size
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM') or shutil.which('chromium'),
                                          headless=True, args=['--no-sandbox', '--disable-gpu'])
            report['browser'] = {'engine': 'chromium', 'version': browser.version, 'viewport': {'width':390,'height':844}, 'headless':True}
            context = browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
            from urllib.parse import urlsplit
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).hostname == '127.0.0.1' else route.abort())
            page.goto(url)
            page.unroute_all(behavior='wait')
            result = context.request.post(url+'/api/login', data={'name': 'performance-qa', 'password': 'disposable-qa-password'})
            assert result.ok, result.text()
            # Login endpoint requires JSON; verify actual account instead of assuming 200 means authenticated.
            assert context.request.get(url+'/api/account').json().get('user') == 'performance-qa'
            scenarios = ['normal', 'api_delay', 'static_delay', 'main_thread', 'api_error', 'slow_timeout']
            if args.deferred_metadata:
                scenarios.append('metadata_delay')
            for scenario in scenarios:
                samples.clear()
                faults['delay'] = 11 if scenario == 'slow_timeout' else 0
                faults['metadata_delay'] = 11 if scenario == 'metadata_delay' else 0
                if scenario == 'main_thread':
                    context.add_init_script("if(new URL(location.href).searchParams.get('qa_main_thread')==='1') document.addEventListener('DOMContentLoaded',()=>{const until=performance.now()+2000;while(performance.now()<until){}},{once:true});")
                def delay(route):
                    if urlsplit(route.request.url).hostname != '127.0.0.1':
                        route.abort()
                        return
                    if scenario == 'api_error' and urlsplit(route.request.url).path == '/api/jobs':
                        route.fulfill(status=503, content_type='application/json', body='{}')
                        return
                    if scenario == 'api_delay' and urlsplit(route.request.url).path == '/api/jobs':
                        time.sleep(2)
                    if scenario == 'static_delay' and urlsplit(route.request.url).path == '/static/health_monitor.js':
                        time.sleep(2)
                    route.continue_()
                page.route('**/*', delay)
                page.goto(url+('?qa_main_thread=1' if scenario == 'main_thread' else ''), wait_until='domcontentloaded')
                if scenario == 'slow_timeout':
                    page.wait_for_function('workspaceSlow', timeout=5000)
                    assert page.locator('#workspaceRetry').is_enabled()
                page.wait_for_function("workspaceError && !workspaceLoading" if scenario in ("api_error", "slow_timeout") else "workspaceLoaded && !workspaceLoading", timeout=30000)
                deadline = time.monotonic()+5
                while not samples and time.monotonic()<deadline:
                    page.wait_for_timeout(50)
                assert samples, scenario
                observation = samples[-1]
                assert observation['outcome'] == ('error' if scenario in ('api_error', 'slow_timeout') else 'ready'), observation
                p = observation['points']
                if scenario == 'api_delay':
                    assert p['headers']-p['started'] >= 1900, p
                if scenario == 'static_delay':
                    assert p['script_wait_ms'] >= 1900, p
                if scenario == 'main_thread':
                    assert p['longtask_ms'] >= 1900, p
                    assert p['dependencies_ready']-p['script_ready'] >= 1900, p
                if scenario == 'metadata_delay':
                    assert page.evaluate('state.metadata_pending') is True
                    assert p['painted']-p['started'] < 10000, p
                if scenario == 'normal':
                    image = args.output.with_suffix('.normal-390.png')
                    image.parent.mkdir(parents=True,exist_ok=True)
                    page.screenshot(path=str(image))
                    report['normal_screenshot'] = str(image)
                    if not page.evaluate('document.documentElement.scrollWidth <= innerWidth+1'):
                        report['layout_overflow'] = page.evaluate("[...document.querySelectorAll('body *')].map(e=>({tag:e.tagName,id:e.id,classes:e.className,left:e.getBoundingClientRect().left,right:e.getBoundingClientRect().right})).filter(e=>e.right>innerWidth+1||e.left < -1).slice(0,40)")
                        raise AssertionError('horizontal overflow; see report layout_overflow')
                if args.browse_cursor and scenario == 'normal':
                    assert page.evaluate('state.pagination_mode') == 'cursor'
                    first_ids = page.evaluate('state.jobs.filter(j=>!j.resume_only).map(j=>j.id)')
                    if page.evaluate('state.more'):
                        page.locator('#more').click()
                        page.wait_for_function('libraryPages.count === 2 && !workspaceLoading')
                        all_ids = page.evaluate('state.jobs.filter(j=>!j.resume_only).map(j=>j.id)')
                        assert len(all_ids) > len(first_ids) and len(all_ids) == len(set(all_ids))
                    summary = page.locator('details.series[data-revision]').first
                    if summary.count():
                        summary.locator('summary').click()
                        summary.locator('.series-grid .card').first.wait_for()
                        assert summary.locator('.series-grid .card').count() <= 30
                        report['summary_expansion_pass'] = True
                    report['cursor_append_pass'] = True
                report['faults'].append({'scenario': scenario, **observation})
                page.unroute_all(behavior='wait')
                print('PASS', scenario, flush=True)
            assert not errors, errors
            faults['delay'] = 0
            faults['metadata_delay'] = 0
            page.wait_for_timeout(12000 if args.deferred_metadata else 1500)
            page.unroute_all(behavior='wait')
            page.close()
            # Alternate group order across three rounds to reduce thermal/order bias.
            values_by_group = {False: [], True: []}
            phases_by_group = {False: {}, True: {}}
            for round_index in range(3):
                count = args.samples // 3 + int(round_index < args.samples % 3)
                for enabled in ((False, True) if round_index % 2 == 0 else (True, False)):
                    core.app.config['PERFORMANCE_TIMING'] = enabled
                    for i in range(count+5):
                        started = time.perf_counter()
                        r = context.request.get(url + ('/api/jobs?compact=1&grouped=1&defer_metadata=1&limit=30'+('&browse=1' if args.browse_cursor else '') if args.deferred_metadata else '/api/jobs?compact=1&grouped=1'))
                        elapsed = (time.perf_counter()-started)*1000
                        assert r.ok and len(r.json()['jobs']) > 0
                        if i >= 5:
                            values_by_group[enabled].append(elapsed)
                            for name, value in re.findall(r'(\w+);dur=([\d.]+)', r.headers.get('server-timing', '')):
                                phases_by_group[enabled].setdefault(name, []).append(float(value))
                        r.dispose()
            for enabled, values in values_by_group.items():
                report['api']['timing_on' if enabled else 'timing_off'] = {
                    'p50_ms': statistics.median(values), 'p95_ms': sorted(values)[math.ceil(.95*len(values))-1],
                    'max_ms': max(values), 'samples_ms': values, 'errors': 0,
                    'phase_p95_ms': {name: sorted(v)[math.ceil(.95*len(v))-1] for name,v in phases_by_group[enabled].items()}}
            if args.navigations:
                # No routes in this context: Playwright routing disables the HTTP cache.
                warm = browser.new_context(storage_state=context.storage_state(),service_workers='block',
                                            viewport={'width':390,'height':844})
                warm_page = warm.new_page()
                external = []
                server_ids = set()
                request_ids = set()
                warm_page.on('request',lambda req: external.append(urlsplit(req.url).hostname) if urlsplit(req.url).hostname != '127.0.0.1' else None)
                def remember_id(response):
                    if urlsplit(response.url).path == '/api/jobs':
                        server_ids.add(response.headers.get('x-request-id'))
                warm_page.on('response',remember_id)
                warm_page.on('request',lambda req: request_ids.add(req.headers.get('x-request-id')) if urlsplit(req.url).path == '/api/jobs' else None)
                navigations = []
                for i in range(args.navigations+5):
                    samples.clear(); server_ids.clear(); request_ids.clear()
                    warm_page.goto(url,wait_until='domcontentloaded')
                    warm_page.wait_for_function('workspaceLoaded && !workspaceLoading')
                    deadline = time.monotonic()+5
                    while not any(item['id'] in request_ids for item in samples) and time.monotonic()<deadline:
                        warm_page.wait_for_timeout(20)
                    observation = next((item for item in reversed(samples) if item['outcome']=='ready' and item['id'] in request_ids),None)
                    assert observation, samples
                    observation['server_correlated'] = observation['id'] in server_ids
                    if i >= 5:
                        navigations.append(observation)
                assert not external, 'non-local browser requests'
                def stats(values):
                    return {'p50_ms':statistics.median(values),'p95_ms':sorted(values)[math.ceil(.95*len(values))-1],'max_ms':max(values)}
                report['warm_navigation'] = {
                    'samples':navigations,'count':len(navigations),'correlation_rate':sum(x['server_correlated'] for x in navigations)/len(navigations),
                    'first_cards':stats([x['points']['painted'] for x in navigations]),
                    'shell':stats([x['points']['shell_ready'] for x in navigations]),
                    'external_requests':len(external),'cache':'enabled, five warmups, routing disabled'}
                warm.close()
            on = report['api']['timing_on']['p95_ms']
            off = report['api']['timing_off']['p95_ms']
            report['timing_overhead_ratio'] = on / off - 1
            report['timing_overhead_pass'] = on <= off * 1.05
            browser.close()
    finally:
        server.shutdown()
        core.DB.close()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2))
        print('report', args.output, flush=True)

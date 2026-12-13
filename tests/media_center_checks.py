#!/usr/bin/env python3
"""Run independent upgrade regressions and retain exact outcomes without inflated totals."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--native-suite',default='tests/native_series.py',help='Explicit source-matched native series suite; retained in evidence')
args=parser.parse_args()
root=Path(__file__).resolve().parents[1]
python_suites=['performance_timing','page_observation','library_metadata','library_reader','library_watch_projection','library_query_identity','browse_index','library_cursor','job_stream','query_cache',
               'resource_budget','transfers','workspace_shell','library_query','library_selection','media_metadata','media_metadata_probe','media_probe_jobs','media_access','playback_cache','saved_search','personal_collections','download_diagnostics','download_capacity','download_fallback','player_series','native_series','download_retry_api']
python_suites.extend(['playback_hls_regression','similar_evidence','compat_video','video_preview_check','file_browser_api','file_index',
                      'file_mutations','file_history','file_groups_check','file_transfer_check','file_upload_check',
                      'file_recycle_check','file_duplicates_check','content_search_check'])
node_suites=['playback_progress_ui','performance_timing_ui','library_metadata_ui','library_deadline_ui','library_cursor_ui','job_progress_ui','workspace_shell_ui','library_views_ui','saved_search_ui','personal_collections_ui','private_assets_ui','library_selection_ui']
commands=[[sys.executable,args.native_suite if name=='native_series' else 'tests/'+name+'.py'] for name in python_suites]+[['node','tests/'+name+'.js'] for name in node_suites]
for command in commands:
    if command[1] == 'tests/download_fallback.py':
        command.append('--local-http')
commands.append([sys.executable,'tests/library_asset_privacy.py','--output',str(args.output.with_name(args.output.stem+'-asset-details.json'))])
def source_hashes():
    handler=root/'tests/mac/compat_video.py'
    if not handler.is_file():handler=root/'mac/compat_video.py'
    return {str(path.relative_to(root)):hashlib.sha256(path.read_bytes()).hexdigest() for path in
            [root/'index.html',root/'pi/observe_page.py',handler,*sorted((root/'shiguang').glob('*.py')),
             *sorted((root/'static').glob('*.js')),*sorted((root/'static').glob('*.css'))]}
def test_hashes():return {command[1]:hashlib.sha256((root/command[1]).read_bytes()).hexdigest() for command in commands}
before_source=source_hashes();before_tests=test_hashes()
before_fixture=hashlib.sha256((root/'tests/crawl_home_search.py').read_bytes()).hexdigest()
before_runner=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
def run(command):
    started=time.monotonic()
    try:
        # Constants such as cookies/wakeup paths are bound at import time. Set
        # them before importing the app, not just when each DB fixture starts.
        with tempfile.TemporaryDirectory(prefix='media-center-check-') as folder:
            env={**os.environ,'STATE_DIR':str(Path(folder)/'state'),'DB_PATH':str(Path(folder)/'db'),
                 'MEDIA_ROOT':str(Path(folder)/'media'),'GRABBER_PASSWORD':'','COMPUTE_TOKEN':'qa-only'}
            process=subprocess.run(command,cwd=root,env=env,capture_output=True,text=True,timeout=180)
        return {'suite':command[1],'exit_code':process.returncode,'seconds':round(time.monotonic()-started,3),
                'output':(process.stdout+process.stderr)[-6000:]}
    except subprocess.TimeoutExpired:
        return {'suite':command[1],'exit_code':124,'seconds':180,'output':'timeout'}
with ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(run,commands))
stable=before_source==source_hashes() and before_tests==test_hashes() and before_fixture==hashlib.sha256((root/'tests/crawl_home_search.py').read_bytes()).hexdigest() and before_runner==hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
report={'schema':1,'time':time.time(),'scope':'local automated regression; suites share inherited base tests; skipped media integrations remain untested',
        'isolation':'per-suite temporary STATE_DIR, DB_PATH and MEDIA_ROOT set before imports',
        'source_sha256':before_source,'test_sha256':before_tests,'fixture_sha256':before_fixture,
        'runner_sha256':before_runner,'sources_unchanged_during_run':stable,
        'suites':results,'passed':stable and all(r['exit_code']==0 for r in results)}
args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,indent=2)+'\n')
for result in results:
    print(result['suite'],result['exit_code'],result['seconds'])
    if result['exit_code']:print(result['output'])
sys.exit(0 if report['passed'] else 1)

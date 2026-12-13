#!/usr/bin/env python3
"""Loopback-only disposable Pi fixture for a separate real browser client."""
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import signal
import sys
import tempfile
import threading

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port',type=int,default=18793)
parser.add_argument('--jobs',type=int,default=3000)
parser.add_argument('--segments',type=int,default=100000)
parser.add_argument('--ready',type=Path,required=True)
args=parser.parse_args()
if not 1024 <= args.port <= 65535 or not 10 <= args.jobs <= 30000 or not 0 <= args.segments <= 1000000:
    parser.error('invalid fixture size or port')
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from performance_fixture import prepare
from flask import jsonify
from werkzeug.serving import make_server
with tempfile.TemporaryDirectory(prefix='shiguang-performance-server-') as temp:
    core, fixture=prepare(temp,args.jobs,args.segments)
    fixture.update(fixture=True,pid=os.getpid(),port=args.port,runtime={'os':platform.system(),'architecture':platform.machine(),
                    'python':platform.python_version(),'sqlite':__import__('sqlite3').sqlite_version,'cpu_count':os.cpu_count()},
                    source_sha256={name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in
                    ('index.html','shiguang/core.py','shiguang/web.py','shiguang/performance.py','shiguang/read_connection.py','shiguang/browse_index.py')})
    @core.app.get('/api/performance_fixture/status')
    def status():
        return jsonify(fixture)
    @core.app.post('/api/performance_fixture/shutdown')
    def shutdown():
        threading.Thread(target=server.shutdown,daemon=True).start()
        return '',204
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server=make_server('127.0.0.1',args.port,core.app,threaded=True)
    def terminate(*_):
        threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,terminate)
    signal.signal(signal.SIGINT,terminate)
    args.ready.write_text(json.dumps(fixture,indent=2))
    print(json.dumps({'ready':True,'port':args.port,'pid':os.getpid()}),flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        core.DB.close()
        args.ready.unlink(missing_ok=True)

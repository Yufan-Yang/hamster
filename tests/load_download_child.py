#!/usr/bin/env python3
"""Bounded disposable download process used only by load_environment.py."""
import json
import os
from pathlib import Path
import shutil
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import core,download,pipeline
job_id=int(sys.argv[1]);source=sys.argv[2];root=Path(sys.argv[3]);duration=float(sys.argv[4])
core.DB=core.db()
result={'completed':0,'bytes':0,'errors':0,'verified_seconds':0,'started':time.time(),'finished':False}
end=time.monotonic()+duration
root.mkdir(parents=True,exist_ok=True)
def publish():
    temporary=root/'stats.new';temporary.write_text(json.dumps(result));temporary.replace(root/'stats.json')
try:
    # A temporary reduction in capacity leaves the job queued, as in worker_loop.
    # Keep the original deadline and report zero completed bytes as a failed gate.
    result['admission_waits']=0
    while True:
        if (root/'stop').exists() or time.monotonic()>=end:
            raise TimeoutError('fixture stopped before capacity was available')
        if pipeline._claim_job(job_id):
            break
        result['admission_waits']+=1
        publish()
        time.sleep(min(1,max(0,end-time.monotonic())))
    result['admitted']=time.time()
    publish()
    while time.monotonic()<end and not (root/'stop').exists():
        work=root/'work';shutil.rmtree(work,ignore_errors=True);work.mkdir()
        core.update(job_id,progress=0,speed='')
        download.fast_stream_download(job_id,source+'/sample.m3u8',work,source+'/fixture')
        media=list(work.glob('video.*'))
        if len(media)!=1:raise RuntimeError('missing fixture video')
        info=core.ffprobe(media[0]);streams=info.get('streams',[])
        if {s.get('codec_type') for s in streams}!={'video','audio'}:raise RuntimeError('invalid fixture stream types')
        video=next(s for s in streams if s['codec_type']=='video')
        if (video.get('width'),video.get('height'))!=(1920,1080):raise RuntimeError('fixture must stay 1080p')
        seconds=float(info.get('format',{}).get('duration',0))
        if seconds<10:raise RuntimeError('truncated fixture video')
        result['completed']+=1;result['bytes']+=media[0].stat().st_size;result['verified_seconds']+=seconds
        publish()
    core.update(job_id,status='done',progress=100,stage='',speed='')
except BaseException as error:
    result['errors']+=1;result['error_type']=type(error).__name__
    core.update(job_id,status='failed',error='Synthetic load download failed',stage='',speed='')
    raise
finally:
    result['finished']=True;result['ended']=time.time();publish();core.DB.close()

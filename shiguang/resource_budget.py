"""Conservative, shared admission budget; never interrupts a running download.

Opt in with RESOURCE_BUDGET=1 after the concurrency benchmark. Missing/stale
samples restore the configured hard cap; at least one task can always advance.
"""
import os
from pathlib import Path
import sqlite3
import threading
import time


def enabled():
    return os.environ.get('RESOURCE_BUDGET','0')=='1'


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS resource_budget(
        id INTEGER PRIMARY KEY CHECK(id=1),capacity INTEGER NOT NULL,
        high_windows INTEGER NOT NULL,low_windows INTEGER NOT NULL,sampled REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS resource_work_slots(
        lane TEXT PRIMARY KEY, next_at REAL NOT NULL)''')


def transition(previous, sample, maximum):
    maximum=max(1,maximum)
    limit=min(maximum,max(1,previous.get('capacity',maximum)))
    high,low=previous.get('high_windows',0),previous.get('low_windows',0)
    minimum=max(128*1024,sample['total_kib']*.05)
    overloaded=(sample['available_kib']<minimum or sample['iowait']>=.20 or sample['busy']>=.90)
    healthy=(sample['available_kib']>=minimum*1.5 and sample['iowait']<.10 and sample['busy']<.70)
    high=high+1 if overloaded else 0
    low=low+1 if healthy else 0
    if high>=3:
        limit=max(1,limit-1);high=0;low=0
    elif low>=6:
        limit=min(maximum,limit+1);high=0;low=0
    return {'capacity':limit,'high_windows':high,'low_windows':low,'sampled':sample['time']}


def record(sample):
    from . import core
    if not enabled():return
    with core.db_lock:
        db=core.DB
        db.execute('BEGIN IMMEDIATE')
        try:
            row=db.execute('SELECT * FROM resource_budget WHERE id=1').fetchone()
            old=dict(row) if row else {}
            # Multiple worker services may sample: count one window every five seconds.
            elapsed=sample['time']-old.get('sampled',0)
            if 0<=elapsed<4.5:
                db.rollback();return
            if elapsed>30 or elapsed<0:
                old.update(high_windows=0,low_windows=0)
            result=transition(old,sample,core.DOWNLOAD_WORKERS)
            db.execute('INSERT OR REPLACE INTO resource_budget VALUES(1,?,?,?,?)',
                       (result['capacity'],result['high_windows'],result['low_windows'],result['sampled']))
            db.commit()
        except BaseException:
            db.rollback();raise
    if result['capacity']!=old.get('capacity',core.DOWNLOAD_WORKERS):
        print('resource_budget capacity='+str(result['capacity']),flush=True)
        core.ring('jobs','tasks')


def capacity():
    from . import core
    maximum=max(1,core.DOWNLOAD_WORKERS)
    if not enabled():return maximum
    try:
        row=core.q('SELECT capacity,sampled FROM resource_budget WHERE id=1',one=True)
    except sqlite3.OperationalError:
        return maximum
    if not row or not 0<=time.time()-row['sampled']<=30:return maximum
    return min(maximum,max(1,row['capacity']))


def throttled():
    from . import core
    return enabled() and capacity()<max(1,core.DOWNLOAD_WORKERS)


def defer_nonurgent(lane):
    """Under pressure admit one bounded unit per lane per minute across workers.

    A reduced download admission cap can persist between high and low thresholds.
    It must not prevent indexes from ever becoming usable. Each caller performs
    one existing bounded batch (or one task/probe), then checks again.
    """
    if lane not in {'browse', 'search', 'probe', 'media-task'}:
        raise ValueError('unknown resource lane')
    if not throttled():
        return False
    from . import core
    now = time.time()
    admitted = core._write('''INSERT INTO resource_work_slots(lane,next_at) VALUES(?,?)
        ON CONFLICT(lane) DO UPDATE SET next_at=excluded.next_at
        WHERE resource_work_slots.next_at<=? OR resource_work_slots.next_at>?''',
        (lane, now + 60, now, now + 120))
    return not bool(admitted)


def counters():
    ticks=list(map(int,Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    memory={line.split(':')[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()
            if line.startswith(('MemAvailable:','MemTotal:'))}
    return sum(ticks),ticks[3],ticks[4],memory


def start_background(stop_event=None):
    if not enabled() or not Path('/proc/stat').exists():return None
    stop=stop_event or threading.Event()
    def loop():
        previous=None
        while not stop.is_set():
            try:
                current=counters()
                if previous:
                    total=max(1,current[0]-previous[0])
                    record({'time':time.time(),'busy':max(0,min(1,1-(current[1]-previous[1]+current[2]-previous[2])/total)),
                            'iowait':max(0,min(1,(current[2]-previous[2])/total)),
                            'available_kib':current[3]['MemAvailable'],'total_kib':current[3]['MemTotal']})
                previous=current
            except (OSError,ValueError,sqlite3.Error):
                # Unavailable sampling must not stop task execution or log private paths.
                print('resource_budget sample=unavailable',flush=True)
            stop.wait(5)
    thread=threading.Thread(target=loop,name='resource-budget',daemon=True);thread.start();return thread

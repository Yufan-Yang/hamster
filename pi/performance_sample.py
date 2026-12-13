#!/usr/bin/env python3
"""Bounded Linux resource sampling. Does not inspect process arguments or paths."""
import argparse
import json
from pathlib import Path
import time
import sqlite3
from contextlib import closing


def sample(db_path=None):
    cpu = next(line for line in Path('/proc/stat').read_text().splitlines() if line.startswith('cpu '))
    values = list(map(int, cpu.split()[1:]))
    memory = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, value = line.split(':', 1)
        if key in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'):
            memory[key] = int(value.split()[0])
    result = {'time': time.time(), 'cpu_ticks': sum(values[:8]), 'idle_ticks': values[3],
            'iowait_ticks': values[4], 'memory_kib': memory, 'load': list(map(float, Path('/proc/loadavg').read_text().split()[:3]))}
    if db_path:
        try:
            with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
                db.execute('PRAGMA query_only=ON')
                db.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
                deadline = time.monotonic() + .2
                result['jobs'] = dict(db.execute("SELECT status,count(*) FROM jobs WHERE status IN ('queued','downloading','processing') GROUP BY status"))
                result['tasks'] = dict(db.execute("SELECT state,count(*) FROM tasks WHERE state IN ('queued','running') GROUP BY state"))
                row = db.execute('SELECT MAX(seen) FROM workers').fetchone()
                result['heartbeat_age_seconds'] = max(0, time.time() - row[0]) if row and row[0] else None
        except sqlite3.Error:
            result['database_sample'] = 'unavailable'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='Optional local SQLite path, opened read-only for counts only')
    parser.add_argument('--seconds', type=int, default=60)
    parser.add_argument('--interval', type=float, default=5)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 86400 or not 0.5 <= args.interval <= 60:
        parser.error('invalid duration or interval')
    end = time.monotonic() + args.seconds
    while True:
        print(json.dumps(sample(args.db)), flush=True)
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(args.interval, remaining))


if __name__ == '__main__':
    main()

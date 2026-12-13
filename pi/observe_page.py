"""Read one deployment cohort's journalctl -o json from stdin. Never promote a build.

Use --start and --end Unix seconds from the actual observation interval.
Only use a latency profile on a controlled cohort with known network/cache/load.
Only counts delivered beacons. Correlate with request failures and synthetic probes.
"""
import argparse
from collections import Counter, defaultdict
import json
import math
import re
import sys

BEACON = re.compile(r"\bclient_timing id=([a-f0-9]{32}) outcome=([a-z_]+) points=\{([^{}]*)\}$")
POINT = re.compile(r"'(initial|painted|shell_ready|timeout_ms|finished_ms)': ([0-9]+(?:\.[0-9]+)?)(?=,|$)")
LIMITS = {'warm-idle': (500,1000), 'warm-loaded': (1000,2000),
          'cold-idle': (None,3000), 'cold-loaded': (None,5000),
          'unclassified': (None,None)}
SUCCESS = {'ready','empty'}


def metrics(values):
    values=sorted(values)
    if not values:
        return {'count':0}
    return dict(count=len(values),p50=values[math.ceil(.5*len(values))-1],
                p95=values[math.ceil(.95*len(values))-1],maximum=values[-1])


def observe(lines,start,end,profile):
    if not 0 < end-start <= 7*86400:
        raise ValueError('invalid observation period')
    limits=dict(zip(('shell_ms','first_ms'),LIMITS[profile]))
    groups=defaultdict(list)
    excluded=Counter()
    seen=set()
    alerts=[]
    for line in lines:
        try:
            entry=json.loads(line)
            at=int(entry['__REALTIME_TIMESTAMP'])/1_000_000
            msg=entry['MESSAGE']
            if not isinstance(msg,str):
                raise ValueError()
        except (ValueError,KeyError,TypeError,OverflowError):
            excluded['invalid_record']+=1
            continue
        if not start<=at<end or 'client_timing id=' not in msg:
            continue
        match=BEACON.search(msg)
        if not match:
            excluded['malformed']+=1
            continue
        trace,outcome,raw=match.groups()
        points={k:float(v) for k,v in POINT.findall(raw)}
        if points.get('initial') not in (0,1):
            excluded['unmarked']+=1
            continue
        if points['initial']==0:
            excluded['later_interaction']+=1
            continue
        if trace in seen:
            excluded['duplicate']+=1
            continue
        seen.add(trace)
        if outcome=='hidden':
            excluded['hidden']+=1
            continue
        if outcome not in SUCCESS|{'error','cancelled','permission','paint_timeout'}:
            excluded['unknown_outcome']+=1
            continue
        bucket=int((at-start)//300)
        first=points.get('painted') if outcome in SUCCESS else points.get('finished_ms')
        if 'timeout_ms' in points:
            first=max(first or 0,points['timeout_ms'],10000)
        shell=points.get('shell_ready')
        if any(t is not None and not 0<=t<=86400000 for t in (first,shell)):
            excluded['invalid_duration']+=1
            continue
        if first is not None and first>10000:
            alerts.append(dict(window=bucket,reason='over_10s',trace=trace,ms=first))
        groups[bucket].append((outcome,shell,first))
    windows=[]
    previous=set()
    for index in range(math.ceil((end-start)/300)):
        rows=groups[index]
        counts=Counter(row[0] for row in rows)
        # Unknown cancellation intent is kept as a potential failure, never silently discarded.
        failures=sum(n for outcome,n in counts.items() if outcome not in SUCCESS)
        count=len(rows)
        complete=start+300*(index+1)<=end
        result=dict(window=index,complete=complete,events=count,outcomes=dict(counts),
                    potential_failures=failures,error_percent=100*failures/count if count else None)
        if count>=100 and failures*100>count:
            alerts.append(dict(window=index,reason='failure_rate_over_1pct'))
        result['failure_sample_sufficient']=complete and count>=100
        slow=set()
        for pos,(name,limit) in enumerate(limits.items(),1):
            result[name]=stats=metrics(row[pos] for row in rows if row[pos] is not None)
            stats['target_ms']=limit
            stats['sample_sufficient']=bool(complete and limit and stats['count']>=20)
            if stats['sample_sufficient'] and stats['p95']>limit:
                slow.add(name)
        for metric in sorted(previous & slow):
            alerts.append(dict(window=index,reason='two_slow_windows',metric=metric))
        previous=slow
        windows.append(result)
    issues=[]
    full=[w for w in windows if w['complete']]
    if len(full)<2:
        issues.append('need_two_complete_windows')
    if any(not w['failure_sample_sufficient'] for w in full):
        issues.append('failure_rate_sample_shortfall')
    if profile=='unclassified':
        issues.append('unclassified_network_or_load')
    if any(w[name]['count']!=w['events'] or not w[name]['sample_sufficient']
           for w in full for name,limit in limits.items() if limit):
        issues.append('latency_sample_shortfall')
    if any(excluded[key] for key in ('invalid_record','malformed','unknown_outcome','invalid_duration','unmarked')):
        issues.append('unattributed_samples')
    return dict(start=start,end=end,profile=profile,limits_ms=limits,excluded=dict(excluded),issues=issues,
                windows=windows,alerts=alerts,events=sum(w['events'] for w in windows),
                scope='Delivered initial foreground samples only. No automatic release decision.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start',type=int,required=True)
    parser.add_argument('--end',type=int,required=True)
    parser.add_argument('--profile',choices=LIMITS,default='unclassified')
    args=parser.parse_args()
    report=observe(sys.stdin,args.start,args.end,args.profile)
    print(json.dumps(report,indent=2,allow_nan=False))
    if report['alerts']:
        sys.exit(1)
    if report['issues']:
        sys.exit(2)

"""Release observation boundaries using actual format from the timing endpoint."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pi.observe_page import observe
from performance_timing import fixtures,core


def event(seq,at,ms=1000,shell=500,outcome='ready',initial=1,**extra):
    points=dict(shell_ready=shell,finished_ms=ms,**extra)
    if initial is not None:
        points['initial']=initial
    if outcome=='ready':
        points['painted']=ms
    msg=f'client_timing id={seq:032x} outcome={outcome} points={points}'
    return json.dumps({'__REALTIME_TIMESTAMP':str(at*1000000),'MESSAGE':msg})


class Windows(unittest.TestCase):
    def test_two_consecutive_complete_windows_minimum_20(self):
        for n,end,at,expected in [(20,600,300,True),(19,600,300,False),
                                  (20,599,300,False),(20,900,600,False)]:
            events=[event(i,0,1001) for i in range(20)]+[event(i+20,at,1001) for i in range(n)]
            report=observe(events,0,end,'warm-idle')
            self.assertEqual(bool(report['alerts']),expected)
            if expected:
                self.assertEqual(report['alerts'],[dict(window=1,reason='two_slow_windows',metric='first_ms')])
            self.assertFalse(observe(events,0,end,'warm-loaded')['alerts'])

    def test_exact_quantile_and_strict_bounds(self):
        events=[event(i,i,ms=10000 if i==19 else 1000) for i in range(20)]
        report=observe(events,0,300,'warm-idle')
        self.assertEqual(report['windows'][0]['first_ms']['p95'],1000)
        self.assertFalse(report['alerts'])
        self.assertEqual(observe([event(1,5,10001)],0,6,'unclassified')['alerts'][0]['reason'],'over_10s')

    def test_failure_threshold_and_timeouts(self):
        for n,failed,expected in [(99,2,False),(100,1,False),(100,2,True)]:
            events=[event(i,i,outcome='cancelled' if i<failed else 'ready') for i in range(n)]
            self.assertEqual(bool(observe(events,0,300,'warm-idle')['alerts']),expected)
        report=observe([event(1,2,9000,outcome='error',timeout_ms=9850)],0,300,'cold-idle')
        self.assertEqual(report['windows'][0]['first_ms']['p95'],10000)
        self.assertEqual(report['windows'][0]['potential_failures'],1)

    def test_missing_and_unclassified_evidence_stays_inconclusive(self):
        self.assertTrue(observe([],0,300,'warm-idle')['issues'])
        rows=[event(i,i*3) for i in range(200)]
        self.assertTrue(observe(rows,0,600,'unclassified')['issues'])
        self.assertFalse(observe(rows,0,600,'warm-idle')['issues'])
        self.assertTrue(observe(rows[:-1],0,600,'warm-idle')['issues'])

    def test_unmarked_hidden_duplicate_and_non_initial(self):
        events=[event(1,1),event(1,2),event(2,3,50000,initial=0),event(3,4,50000,initial=None),
                event(4,5,50000,outcome='hidden'),event(5,300,30000),'not-json']
        report=observe(events,0,300,'warm-loaded')
        self.assertEqual(report['events'],1)
        self.assertEqual(report['excluded'],dict(duplicate=1,later_interaction=1,unmarked=1,hidden=1,invalid_record=1))
        self.assertFalse(report['alerts'])


class Endpoint(unittest.TestCase):
    client=fixtures.HomeSearchTests.client
    job=fixtures.HomeSearchTests.job
    collection=fixtures.HomeSearchTests.collection

    def setUp(self):
        fixtures.HomeSearchTests.setUp(self)

    def test_actual_endpoint_to_report(self):
        with patch.object(core.app.logger,'warning') as log:
            response=self.alice.post('/api/performance/client',json=dict(
                id='a'*32,initial=1,painted=10300,finished_ms=10301,shell_ready=360,
                outcome='ready',secret='never-emit'))
        self.assertEqual(response.status_code,204)
        fmt,*values=log.call_args.args
        line=json.dumps(dict(MESSAGE=fmt%tuple(values),__REALTIME_TIMESTAMP='300000000',other='never-emit'))
        report=observe([line],0,600,'warm-loaded')
        self.assertEqual(report['alerts'],[dict(reason='over_10s',trace='a'*32,ms=10300,window=1)])
        self.assertNotIn('never-emit',json.dumps(report))


if __name__=='__main__':
    unittest.main()

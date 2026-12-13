"""Admission hysteresis and stale sampler recovery without stopping active work."""
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('budget_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,resource_budget,board,pipeline

class BudgetTests(fixtures.HomeSearchTests):
    def sample(self,now,busy=.95):return {'time':now,'busy':busy,'iowait':0,'available_kib':2000000,'total_kib':4000000}

    def test_three_high_windows_reduce_and_six_low_recover_one_step(self):
        previous={}
        for now in (1000,1005):
            previous=resource_budget.transition(previous,self.sample(now),4)
            self.assertEqual(previous['capacity'],4)
        previous=resource_budget.transition(previous,self.sample(1010),4)
        self.assertEqual(previous['capacity'],3)
        for now in range(1015,1040,5):
            previous=resource_budget.transition(previous,self.sample(now,.5),4)
            self.assertEqual(previous['capacity'],3)
        previous=resource_budget.transition(previous,self.sample(1040,.5),4)
        self.assertEqual(previous['capacity'],4)
        for now in range(1050,1200,5):previous=resource_budget.transition(previous,self.sample(now),4)
        self.assertEqual(previous['capacity'],1,'overload can never halt every download')

    def test_shared_windows_deduplicated_and_stale_sampler_fails_open_to_hard_cap(self):
        with patch.dict(os.environ,RESOURCE_BUDGET='1'),patch.object(core,'DOWNLOAD_WORKERS',4):
            for now in (1000,1000,1000,1005,1005,1010):resource_budget.record(self.sample(now))
            with patch.object(resource_budget.time,'time',return_value=1010):self.assertEqual(resource_budget.capacity(),3)
            with patch.object(resource_budget.time,'time',return_value=1041):self.assertEqual(resource_budget.capacity(),4)
            resource_budget.record(self.sample(1045))
            self.assertEqual(core.q('SELECT high_windows FROM resource_budget',one=True)['high_windows'],1)
            with patch.dict(os.environ,RESOURCE_BUDGET='0'):self.assertEqual(resource_budget.capacity(),4)

    def test_pressure_blocks_new_claims_but_does_not_change_active_jobs(self):
        ids=[self.job('user:alice','Item '+str(i)) for i in range(4)]
        core.q("UPDATE jobs SET status='queued'")
        with patch.object(resource_budget,'capacity',return_value=1):
            self.assertTrue(pipeline._claim_job(ids[0]))
            self.assertFalse(pipeline._claim_job(ids[1]))
        self.assertEqual(core.q("SELECT COUNT(*) n FROM jobs WHERE status='downloading'",one=True)['n'],1)
        with patch.object(resource_budget,'capacity',return_value=2):self.assertTrue(pipeline._claim_job(ids[1]))

    def test_nonurgent_local_index_pauses_but_remote_and_urgent_work_still_claims(self):
        with patch.dict(board.TASK_KINDS,{'index_subs':{}}):
            tid=board.publish('index_subs','job:1:0',10,payload={})
            with patch.object(resource_budget,'defer_nonurgent',return_value=True):
                self.assertIsNone(board.claim_task('pi',['index_subs']))
                remote=board.claim_task('test-mac',['index_subs'])
                self.assertEqual(remote['id'],tid)
                urgent=board.publish('index_subs','job:2:0',50,payload={})
                self.assertEqual(board.claim_task('pi',['index_subs'])['id'],urgent)

    def test_reduced_capacity_allows_bounded_progress_in_every_lane(self):
        with patch.object(resource_budget,'throttled',return_value=True):
            for lane in ('browse','search','probe','media-task'):
                with patch.object(resource_budget.time,'time',return_value=1000):
                    self.assertFalse(resource_budget.defer_nonurgent(lane))
                    self.assertTrue(resource_budget.defer_nonurgent(lane))
                with patch.object(resource_budget.time,'time',return_value=1059.9):
                    self.assertTrue(resource_budget.defer_nonurgent(lane))
                with patch.object(resource_budget.time,'time',return_value=1060):
                    self.assertFalse(resource_budget.defer_nonurgent(lane))
                    self.assertTrue(resource_budget.defer_nonurgent(lane))
            # Clock correction cannot leave a permit stuck far in the future.
            with patch.object(resource_budget.time,'time',return_value=500):
                self.assertFalse(resource_budget.defer_nonurgent('browse'))
        with patch.object(resource_budget,'throttled',return_value=False):
            for _ in range(3):self.assertFalse(resource_budget.defer_nonurgent('browse'))

    def test_shared_lane_only_admits_one_of_simultaneous_workers(self):
        from concurrent.futures import ThreadPoolExecutor
        with patch.object(resource_budget,'throttled',return_value=True), patch.object(resource_budget.time,'time',return_value=1000):
            with ThreadPoolExecutor(max_workers=8) as pool:
                deferred=list(pool.map(lambda _:resource_budget.defer_nonurgent('browse'),range(16)))
        self.assertEqual(deferred.count(False),1)

    def test_independent_processes_share_the_same_permit(self):
        import sqlite3
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path=str(Path(folder)/'budget.db')
            with sqlite3.connect(path) as db:resource_budget.install(db)
            script='''import sqlite3,sys
from shiguang import core,resource_budget
core.DB=sqlite3.connect(sys.argv[1],timeout=10)
resource_budget.throttled=lambda:True
resource_budget.time.time=lambda:1000
print(int(resource_budget.defer_nonurgent('browse')))
'''
            processes=[subprocess.Popen([sys.executable,'-c',script,path],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(8)]
            results=[]
            for process in processes:
                out,error=process.communicate(timeout=20)
                self.assertEqual(process.returncode,0,error)
                results.append(int(out.strip()))
            self.assertEqual(results.count(0),1)

if __name__=='__main__':unittest.main()

"""Single-flight bounds, expiry, isolation, ownership and failure recovery."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang.query_cache import QueryCache


class CacheTests(unittest.TestCase):
    def test_concurrent_equal_keys_compute_once_and_copy_results(self):
        cache=QueryCache();barrier=threading.Barrier(8);calls=[]
        def read():
            barrier.wait();return cache.read('scope',lambda:(calls.append(1) or [{'id':1}]))
        with ThreadPoolExecutor(max_workers=8) as pool:rows=list(pool.map(lambda _:read(),range(8)))
        self.assertEqual(len(calls),1)
        rows[0][0]['id']=999
        self.assertTrue(all(result==[{'id':1}] for result in rows[1:]))
        self.assertEqual(cache.read('scope',lambda:self.fail('cached')),[{'id':1}])

    def test_other_keys_do_not_wait_for_inflight_query(self):
        cache=QueryCache();started=threading.Event();finish=threading.Event()
        def load():started.set();finish.wait(3);return [{'id':1}]
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(cache.read,'a',load)
            try:
                self.assertTrue(started.wait(1));self.assertEqual(cache.read('b',lambda:[{'id':2}]),[{'id':2}])
            finally:finish.set()
            self.assertEqual(future.result(),[{'id':1}])

    def test_wait_timeout_does_not_cancel_leader_or_start_another_query(self):
        cache=QueryCache();started=threading.Event();finish=threading.Event()
        def load():started.set();finish.wait(3);return [{'id':1}]
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(cache.read,'a',load)
            try:
                self.assertTrue(started.wait(1))
                with self.assertRaises(sqlite3.OperationalError):cache.read('a',lambda:self.fail('duplicate'),wait=.001)
            finally:finish.set()
            self.assertEqual(future.result(),[{'id':1}])

    def test_failed_leader_does_not_poison_cache_or_leave_pending_flight(self):
        cache=QueryCache()
        def fail():raise RuntimeError('synthetic failure')
        with self.assertRaises(RuntimeError):cache.read('a',fail)
        self.assertEqual(cache.pending,{})
        self.assertEqual(cache.read('a',lambda:[{'id':2}]),[{'id':2}])

    def test_entry_and_byte_limits_evict_without_leaking_counter(self):
        cache=QueryCache(entries=2,bytes_limit=70)
        for key in range(10):
            cache.read(key,lambda:[{'id':'x'*8}])
            self.assertLessEqual(len(cache.ready),2);self.assertLessEqual(cache.bytes,70)
        self.assertEqual(cache.bytes,sum(item[2] for item in cache.ready.values()))
        calls=[]
        for _ in range(2):cache.read('large',lambda:(calls.append(1) or [{'id':'x'*100}]))
        self.assertEqual(len(calls),2);self.assertNotIn('large',cache.ready)

    def test_expiration_recomputes_and_removes_bytes(self):
        cache=QueryCache(ttl=1);clock=[0]
        with patch('shiguang.query_cache.time.monotonic',side_effect=lambda:clock[0]):
            cache.read('a',lambda:[{'id':1}]);clock[0]=2
            self.assertEqual(cache.read('a',lambda:[{'id':2}]),[{'id':2}])
        self.assertEqual(cache.bytes,sum(item[2] for item in cache.ready.values()))

    def test_flight_limit_rejects_new_key_but_preserves_active_leader(self):
        cache=QueryCache(flights=1);started=threading.Event();finish=threading.Event()
        def load():started.set();finish.wait(3);return [{'id':1}]
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(cache.read,'a',load)
            try:
                self.assertTrue(started.wait(1))
                with self.assertRaises(sqlite3.OperationalError):cache.read('b',lambda:self.fail('unbounded flight'))
            finally:finish.set()
            self.assertEqual(future.result(),[{'id':1}])


if __name__=='__main__':unittest.main(verbosity=2)

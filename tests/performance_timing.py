"""Request correlation, sensitive-data exclusion, and disabled timing."""
import importlib.util
from pathlib import Path
import unittest
import threading
import time
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('timing_fixtures', Path(__file__).with_name('crawl_home_search.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from shiguang import core, performance


class TimingTests(fixtures.HomeSearchTests):
    def test_correlation_and_database_metrics(self):
        trace = 'a' * 32
        r = self.alice.get('/api/jobs?compact=1', headers={'X-Request-ID': trace})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['X-Request-ID'], trace)
        for name in ('app', 'db_wait', 'db_execute', 'db_fetch'):
            self.assertIn(name + ';dur=', r.headers['Server-Timing'])

    def test_untrusted_identifier_replaced(self):
        r = self.alice.get('/api/jobs', headers={'X-Request-ID': 'private-secret'})
        self.assertRegex(r.headers['X-Request-ID'], r'^[a-f0-9]{32}$')

    def test_actual_database_wait_is_separated_from_execution(self):
        from flask import g
        acquired = threading.Event()
        def hold():
            with core.db_lock:
                acquired.set()
                time.sleep(.05)
        thread = threading.Thread(target=hold)
        thread.start()
        acquired.wait(1)
        try:
            with core.app.test_request_context('/'):
                g.performance = {}
                self.assertEqual(core.q('SELECT 1 n', one=True)['n'], 1)
                self.assertGreater(g.performance['db_wait'], 20)
                self.assertLess(g.performance['db_execute'], g.performance['db_wait'])
                self.assertEqual(g.performance['queries'], 1)
        finally:
            thread.join()

    def test_phase_exception_still_records_duration(self):
        from flask import g
        @performance.timed('privacy')
        def broken():
            raise ValueError('not logged')
        with core.app.test_request_context('/'):
            g.performance = {}
            with self.assertRaises(ValueError):
                broken()
            self.assertGreaterEqual(g.performance['privacy'], 0)
            self.assertFalse(g.performance_active)

    def test_client_metrics_whitelist(self):
        with patch.object(core.app.logger, 'warning') as log:
            response = self.alice.post('/api/performance/client', json={
                'id': 'b' * 32, 'outcome': 'ready', 'started': 1, 'painted': 20,
                'secret': 'never-log-this', 'headers': float('inf')})
        self.assertEqual(response.status_code, 204)
        self.assertNotIn('never-log-this', str(log.call_args_list))
        self.assertNotIn('inf', str(log.call_args_list))
        self.assertEqual(self.alice.post('/api/performance/client', json={'id': 'invalid'}).status_code, 400)

    def test_initial_marker_and_duration_are_strictly_numeric(self):
        for marker in (0, 1, True, 'sensitive-marker', 2, None):
            with patch.object(core.app.logger, 'warning') as log:
                response=self.alice.post('/api/performance/client',json={
                    'id':'a'*32,'outcome':'error','initial':marker,'finished_ms':10123.45,'timeout_ms':10123})
                self.assertEqual(response.status_code,204)
                points=log.call_args.args[-1]
                self.assertEqual('initial' in points,type(marker) is int and marker in (0,1))
                self.assertEqual(points['finished_ms'],10123.45)
                self.assertEqual(points['timeout_ms'],10123)
                self.assertNotIn('sensitive-marker',str(log.call_args_list))

    def test_old_beacons_cannot_log_query_secrets(self):
        with patch.object(core.app.logger, 'warning') as log:
            response = self.alice.post('/api/timings', json={
                'host': 'private-host', 'listed': 12, 'extra': 'private-title',
                'fetches': ['/api/jobs?q=secret&cursor=private-token 100+20ms 4KB', '/play/private-file 100+20ms 4KB']})
        self.assertEqual(response.status_code, 204)
        saved = str(log.call_args_list)
        for forbidden in ('private-host', 'private-title', 'private-token', 'secret', 'private-file'):
            self.assertNotIn(forbidden, saved)
        self.assertIn('/api/jobs', saved)
        self.assertIn('duration_ms', saved)

    def test_disabled_has_no_headers(self):
        with patch.dict(core.app.config, PERFORMANCE_TIMING=False):
            r = self.alice.get('/api/jobs')
        self.assertNotIn('Server-Timing', r.headers)
        with patch.dict(core.app.config, PERFORMANCE_TIMING=False), patch.object(core.app.logger, 'warning') as log:
            r = self.alice.post('/api/performance/client', json={'id': 'b'*32, 'outcome':'ready'})
        self.assertEqual(r.status_code, 204)
        log.assert_not_called()

    def test_slow_logging_omits_query_parameters(self):
        with patch.object(performance.time, 'perf_counter', side_effect=lambda: 1), patch.object(core.app.logger, 'warning') as log:
            # Force the final request duration without adding any diagnostic endpoint.
            from flask import g
            def delayed(response):
                g.performance_started = -2
                return response
            core.app.after_request_funcs.setdefault(None, []).append(delayed)
            try:
                self.alice.get('/api/jobs?q=private-secret')
            finally:
                core.app.after_request_funcs[None].remove(delayed)
        self.assertTrue(log.called)
        self.assertNotIn('private-secret', str(log.call_args_list))


if __name__ == '__main__':
    unittest.main()

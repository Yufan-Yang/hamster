"""Measure the final check with a controlled 100ms writer-lock hold on each request."""
from contextlib import contextmanager
import json
import threading
import time
from unittest.mock import patch
import crawl_home_search as fixture
from shiguang import core, read_connection


def compare():
    case = fixture.HomeSearchTests()
    readings = {'previous': [], 'candidate': []}
    methods = {'previous': read_connection.live, 'candidate': read_connection.authorization_reader}
    try:
        case.setUp()
        job = case.job('user:alice', 'Visible')
        for turn in range(20):
            for name in (list(methods) if turn % 2 else reversed(methods)):
                @contextmanager
                def measure():
                    acquired = threading.Event()

                    def writer():
                        with core.db_lock:
                            acquired.set()
                            time.sleep(.1)

                    thread = threading.Thread(target=writer)
                    thread.start()
                    try:
                        assert acquired.wait(2)
                        start = time.monotonic()
                        with methods[name]():
                            yield
                        readings[name].append(1000 * (time.monotonic() - start))
                    finally:
                        thread.join()

                with patch.object(read_connection, 'authorization_reader', measure):
                    response = case.alice.get('/api/jobs?compact=1&defer_metadata=1')
                assert response.status_code == 200
                assert [item['id'] for item in response.json['jobs']] == [job]
        assert all(len(v) == 20 for v in readings.values())
        print(json.dumps(dict(hold_ms=100, elapsed_ms=readings,
                              p95_ms={name: sorted(v)[18] for name, v in readings.items()})))
    finally:
        case.doCleanups()


if __name__ == '__main__':
    compare()

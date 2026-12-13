"""Request timings without query text, filenames, or authentication data."""
import re
import os
import math
from functools import wraps
import secrets
import time

from flask import g, has_request_context, request


def enabled():
    return has_request_context() and hasattr(g, 'performance')


def database_sample(wait, execute, fetch):
    if has_request_context() and hasattr(g, 'performance'):
        values = g.performance
        for name, elapsed in (('db_wait', wait), ('db_execute', execute), ('db_fetch', fetch)):
            values[name] = values.get(name, 0) + elapsed * 1000
        values['queries'] = values.get('queries', 0) + 1


def timed(name):
    """Measure inclusive phase time, excluding recursive calls of the same phase."""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            if not has_request_context() or not hasattr(g, 'performance'):
                return function(*args, **kwargs)
            active = g.setdefault('performance_active', set())
            if name in active:
                return function(*args, **kwargs)
            active.add(name)
            started = time.perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                g.performance[name] = g.performance.get(name, 0) + (time.perf_counter()-started)*1000
                active.remove(name)
        return wrapped
    return decorate


def navigation_sample(payload):
    """Accept old page beacons without retaining addresses, search terms or tokens."""
    if not isinstance(payload, dict):
        return {}
    result = {}
    for key in ('redirect', 'dns', 'connect', 'wait', 'download', 'response_end', 'dom_ready', 'listed'):
        value = payload.get(key)
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 86400000:
            result[key] = round(value, 2)
    result['fetches'] = []
    fetches = payload.get('fetches')
    if isinstance(fetches, list):
        for item in fetches[:30]:
            if not isinstance(item, str):
                continue
            match = re.fullmatch(r'(/api/(?:jobs|live)|/static/pixel\.woff2)(?:\?[^ ]*)? (\d+)\+(\d+)ms (\d+)KB', item[:4096])
            if match:
                result['fetches'].append({'route': match[1], 'started_ms': int(match[2]),
                                          'duration_ms': int(match[3]), 'transfer_kib': int(match[4])})
    return result


def install(app):
    app.config.setdefault('PERFORMANCE_TIMING', os.environ.get('PERFORMANCE_TIMING', '1') != '0')
    @app.post('/api/performance/client')
    def client_sample():
        if not app.config.get('PERFORMANCE_TIMING', True):
            return '', 204
        if request.content_length is None or request.content_length > 4096:
            return '', 413
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return '', 400
        trace = payload.get('id', '')
        if not isinstance(trace, str) or not re.fullmatch(r'[a-f0-9]{32}', trace):
            return '', 400
        allowed = ('started', 'headers', 'parsed', 'painted', 'script_ready', 'dependencies_ready', 'shell_ready', 'longtask_ms', 'script_wait_ms', 'finished_ms', 'timeout_ms')
        points = {}
        if type(payload.get('initial')) is int and payload['initial'] in (0, 1):
            points['initial'] = payload['initial']
        for name in allowed:
            value = payload.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 86400000:
                points[name] = round(value, 2)
        outcome = payload.get('outcome')
        if outcome not in ('ready', 'empty', 'error', 'hidden', 'cancelled', 'permission', 'paint_timeout'):
            return '', 400
        app.logger.warning('client_timing id=%s outcome=%s points=%s', trace, outcome, points)
        return '', 204

    @app.before_request
    def start():
        if not app.config.get('PERFORMANCE_TIMING', True):
            return
        supplied = request.headers.get('X-Request-ID', '')
        g.performance_id = supplied if re.fullmatch(r'[a-f0-9]{32}', supplied) else secrets.token_hex(16)
        g.performance_started = time.perf_counter()
        g.performance = {}

    @app.after_request
    def finish(response):
        if not hasattr(g, 'performance'):
            return response
        elapsed = (time.perf_counter() - g.performance_started) * 1000
        values = {**g.performance, 'app': elapsed}
        response.headers['X-Request-ID'] = g.performance_id
        response.headers['Server-Timing'] = ', '.join(
            f'{name};dur={values.get(name, 0):.2f}' for name in ('app', 'db_wait', 'db_execute', 'db_fetch', 'privacy', 'grouping', 'serialize'))
        if elapsed >= 1000 or response.status_code >= 400:
            # Route templates intentionally omit path parameters and query strings.
            app.logger.warning('request_timing id=%s route=%s status=%s ms=%.2f queries=%s bytes=%s phases=%s',
                               g.performance_id, request.url_rule.rule if request.url_rule else 'unmatched',
                               response.status_code, elapsed, values.get('queries', 0), response.content_length, values)
        return response

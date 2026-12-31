"""Contract of the shared FlareSolverr-compatible solver, on loopback only.

Reply shapes and messages come from GoAndBypassCloudflare v3.0.12.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from runpy import run_path
import threading
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from booksys_core import browser as transport
from booksys_core.browser import Solver
from booksys_core.browser_outcomes import BrowserOutcome
from booksys_core.errors import CollectionError
from booksys_core.parsing import DEFAULT_CATEGORY

ITEM = '/bandes-dessinees/1-{}'
SITE = 'https://www7.bookys-ebooks.com'


def page(name='new'):
    return (f'<html><head><title>BD</title></head><body><h1>BD</h1><div class="bys-items-container">'
            f'<a class="bys-item" href="{ITEM.format(name)}">{name}</a></div></body></html>')


def failure(message):
    return 500, {'status': 'error', 'message': 'Error: ' + message, 'version': '3.0.12'}


class FakeSolver:
    """Fake solver with the response cache rule of the pinned version."""

    def __init__(self):
        self.pool = {'total': 1, 'available': 1, 'busy': 0, 'restarting': 0}
        self.health = {'status': 'ok', 'started_at_ms': 1, 'uptime_seconds': 2}
        self.reply = None
        self.solution = {}
        self.cached = None
        self.received = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def send(self, status, value):
                body = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.send(200, owner.pool if self.path == '/browsers' else owner.health)

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.received.append((payload, self.headers.get('X-Request-ID')))
                if owner.reply is not None:
                    return self.send(*owner.reply)
                html = owner.cached if owner.cached and not payload.get('waitInSeconds') else page()
                self.send(200, {'status': 'ok', 'message': '', 'solution': {
                    'url': payload['url'], 'status': 200, 'headers': {}, 'response': html,
                    'cookies': [], 'userAgent': 'UA', **owner.solution}})

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class CommonSolverTests(unittest.TestCase):
    def setUp(self):
        self.solver = FakeSolver()
        self.addCleanup(self.solver.close)
        environment = patch.dict(os.environ, {'BOOKSYS_SOLVER_HOST': '127.0.0.1'})
        environment.start()
        self.addCleanup(environment.stop)
        self.client = Solver(f'http://127.0.0.1:{self.solver.server.server_port}/v1', delay=0)

    def outcome(self, url=DEFAULT_CATEGORY):
        with self.assertRaises(BrowserOutcome) as caught:
            self.client(url)
        value = caught.exception.outcome
        return value.code, value.origin, value.retry_after_state, value.retry_after_seconds

    def test_success_sends_the_standard_request_and_logs_the_same_id(self):
        with patch.object(transport, 'emit') as emit:
            self.assertIn('bys-items-container', self.client.fetch_html('ref', DEFAULT_CATEGORY, 'cycle:ref:0'))
        payload, request_id = self.solver.received[0]
        self.assertEqual(payload, {'cmd': 'request.get', 'url': DEFAULT_CATEGORY,
                                   'maxTimeout': self.client.timeout * 1000, 'waitInSeconds': 1})
        self.assertEqual(request_id, 'cycle:ref:0')
        self.assertEqual((emit.call_args.kwargs['request_id'], emit.call_args.kwargs['code']),
                         ('cycle:ref:0', 'completed'))

    def test_old_cached_category_page_is_not_served(self):
        self.solver.cached = page('old')
        html = self.client(DEFAULT_CATEGORY)
        self.assertIn(ITEM.format('new'), html)
        self.assertNotIn(ITEM.format('old'), html)

    def test_remote_429_without_delay_then_direct_429_with_delay(self):
        self.solver.solution = {'status': 429, 'response': '<h1>Slow down</h1>',
                                'cookies': [{'name': 'a', 'value': 'b'}]}
        self.assertEqual(self.outcome(), ('remote_rate_limited', 'remote', 'absent', None))
        headers = Message()
        headers['Retry-After'] = '1200'
        refused = HTTPError(DEFAULT_CATEGORY, 429, 'Too Many Requests', headers, io.BytesIO())
        with patch.object(transport, 'urlopen', side_effect=refused) as opener:
            self.assertEqual(self.outcome(), ('remote_rate_limited', 'remote', 'valid', 1200))
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(len(self.solver.received), 1)

    def test_busy_pool_is_local_and_sends_no_site_request(self):
        for pool in ({'total': 1, 'available': 0, 'busy': 1}, {'total': 1, 'available': 0, 'restarting': 1}):
            self.solver.pool = pool
            self.assertEqual(self.outcome()[:2], ('browser_busy', 'local'))
        self.assertEqual(self.solver.received, [])

    def test_unreadable_pool_does_not_stop_the_read(self):
        self.solver.pool = b'Error 404: Not Found'
        self.assertIn('bys-items-container', self.client(DEFAULT_CATEGORY))

    def test_failures_keep_distinct_codes(self):
        prefix = 'Error solving the challenge. '
        for reply, expected in (
                (failure(prefix + 'Timeout after 120.0 seconds.'), ('browser_timeout', 'local')),
                ((504, b'Gateway Timeout'), ('browser_timeout', 'local')),
                (failure(prefix + 'Failed to solve Cloudflare challenge'), ('invalid_content', 'remote')),
                (failure(prefix + 'Cloudflare has blocked this request. Probably your IP is banned'),
                 ('remote_http_failure', 'remote')),
                (failure(prefix + 'no live browser available'), ('unknown_browser_failure', 'unknown')),
                ((500, b'not json'), ('unknown_browser_failure', 'unknown')),
                ((500, []), ('unknown_browser_failure', 'unknown')),
                ((200, []), ('unknown_browser_failure', 'unknown')),
                ((200, b'not json'), ('unknown_browser_failure', 'unknown'))):
            with self.subTest(reply=reply):
                self.solver.reply = reply
                self.assertEqual(self.outcome()[:2], expected)

    def test_client_side_timeout_is_a_timeout(self):
        for error in (TimeoutError(), URLError(TimeoutError())):
            with patch.object(transport, 'urlopen', side_effect=error):
                self.assertEqual(self.outcome()[:2], ('browser_timeout', 'local'))

    def test_remote_error_challenge_and_foreign_page_are_refused(self):
        for solution, expected in (
                ({'status': 503}, ('remote_http_failure', 'remote')),
                ({'response': '<title>Just a moment...</title><h1>x</h1>'}, ('invalid_content', 'remote')),
                ({'response': None}, ('invalid_content', 'remote')),
                ({'url': 'https://other.example/bandes-dessinees/new'}, ('unknown_browser_failure', 'unknown'))):
            with self.subTest(solution=solution):
                self.solver.solution = solution
                self.assertEqual(self.outcome()[:2], expected)
                self.assertFalse(self.client.session.get('cookies'))

    def test_other_sites_are_refused_before_any_request(self):
        with self.assertRaises(CollectionError):
            self.client('https://other.example/')
        self.assertEqual(self.solver.received, [])

    def test_recovery_needs_health_and_one_valid_catalogue(self):
        self.assertTrue(self.client.check_session().startswith('solver-session:'))
        self.solver.solution = {'response': '<h1>Empty</h1>'}
        with self.assertRaises(BrowserOutcome):
            self.client.check_session()
        self.solver.received.clear()
        self.solver.health = b'OK'
        with self.assertRaises(BrowserOutcome) as caught:
            self.client.check_session()
        self.assertEqual(caught.exception.outcome.code, 'cleanup_failed')
        self.assertEqual(self.solver.received, [])


class EndpointTests(unittest.TestCase):
    def test_solver_budget_uses_the_new_setting_then_the_legacy_setting(self):
        cases = (
            ({}, 120),
            ({"BOOKSYS_BYPARR_BUDGET": "300"}, 300),
            ({"BOOKSYS_SOLVER_BUDGET": "180", "BOOKSYS_BYPARR_BUDGET": "300"}, 180),
        )
        for environment, expected in cases:
            with self.subTest(environment=environment), patch.dict(os.environ, environment, clear=True):
                client_type = run_path(transport.__file__)["Solver"]
                self.assertEqual(client_type("http://127.0.0.1:8191/v1").timeout, expected)

    def test_invalid_budget_refuses_startup(self):
        for name in ("BOOKSYS_SOLVER_BUDGET", "BOOKSYS_BYPARR_BUDGET"):
            for value in ("0", "-1", "invalid", "1.5"):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}, clear=True):
                    with self.assertRaisesRegex(ValueError, "BOOKSYS_SOLVER_BUDGET must be a positive integer"):
                        run_path(transport.__file__)

    def test_only_the_named_host_joins_the_local_ones(self):
        cases = (
            ('', 'http://127.0.0.1:8191/v1', True),
            ('', 'http://byparr:8191/v1', False),
            ('', 'http://solver:8191/v1', False),
            ('solver', 'http://solver:8191/v1', True),
            ('solver', 'http://other:8191/v1', False),
            ('solver', 'http://byparr:8191/v1', False),
            ('solver.example.org', 'https://solver.example.org/v1', True),
            ('solver.example.org', 'http://solver.example.org/v1', False),
            ('solver.example.org', 'https://user:secret@solver.example.org/v1', False),
        )
        for host, endpoint, allowed in cases:
            with self.subTest(host=host, endpoint=endpoint), \
                    patch.dict(os.environ, {'BOOKSYS_SOLVER_HOST': host}):
                if allowed:
                    self.assertEqual(Solver(endpoint).endpoint, endpoint)
                else:
                    with self.assertRaises(CollectionError):
                        Solver(endpoint)


if __name__ == '__main__':
    unittest.main()

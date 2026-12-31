"""Shared solver transport for Bookys pages."""
from __future__ import annotations
from http.cookies import CookieError, SimpleCookie
import json
import os
import re
import time
import uuid
from typing import Any
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from booksys_core.errors import BrowserError, CollectionError
from booksys_core.parsing import DEFAULT_CATEGORY, document, site_url
from booksys_core.browser_outcomes import BrowserOutcome, Outcome, retry_after
from booksys_core.diagnostics import emit

try:
    SOLVER_BUDGET = int(os.environ.get('BOOKSYS_SOLVER_BUDGET', os.environ.get('BOOKSYS_BYPARR_BUDGET', '120')))
    if SOLVER_BUDGET <= 0:
        raise ValueError
except ValueError:
    raise ValueError('BOOKSYS_SOLVER_BUDGET must be a positive integer') from None

class Solver:
    def __init__(self, endpoint: str, delay: float = 2, timeout: int = SOLVER_BUDGET):
        address = urlsplit(endpoint)
        host = address.hostname or ''
        named = bool(host) and host == os.environ.get('BOOKSYS_SOLVER_HOST', '').strip().lower()
        clear = host in {"localhost", "127.0.0.1", "::1"} or named and '.' not in host
        if (not (address.scheme == "http" and clear or address.scheme == "https" and named)
                or address.username or address.password):
            raise CollectionError("The solver must use loopback or the configured host")
        self.endpoint, self.delay, self.timeout = endpoint, delay, timeout
        self.last_request = 0.0
        self.session: dict[str, Any] = {}

    def __call__(self, url: str) -> str:
        return self.fetch_html(url, url, str(uuid.uuid4()))

    def check_session(self) -> str:
        """Qualify the retained service and one Bookys catalogue read, sequentially."""
        from booksys_core.parsing import catalogue
        from booksys_core.values import digest
        def health() -> dict[str, Any]:
            try:
                with urlopen(self.endpoint.rsplit('/', 1)[0]+'/health', timeout=5) as response:
                    value = json.loads(response.read(8193))
                if value.get('status') != 'ok' or type(value.get('started_at_ms')) is not int:
                    raise ValueError('Unqualified solver health')
                return {k: value[k] for k in ('status', 'started_at_ms')}
            except (OSError, ValueError, TypeError, AttributeError):
                raise BrowserOutcome(Outcome('cleanup_failed', 'local')) from None
        before = health()
        html = self._fetch_solver(DEFAULT_CATEGORY, str(uuid.uuid4()))
        try:
            items, _ = catalogue(html, DEFAULT_CATEGORY)
            if not items:
                raise CollectionError('Empty recovery catalogue')
        except CollectionError:
            raise BrowserOutcome(Outcome('invalid_content', 'remote')) from None
        after = health()
        return 'solver-session:' + digest({'before': before, 'after': after, 'items': len(items)})

    def fetch_html(self, source_ref: str, url: str, request_id: str) -> str:
        site_url(url, DEFAULT_CATEGORY)
        if self.session.get('cookies') and self.session.get('userAgent'):
            time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
            try:
                headers = {'User-Agent': self.session['userAgent'],
                           'Cookie': '; '.join(c['name'] + '=' + c['value'] for c in self.session['cookies'])}
                with urlopen(Request(url, headers=headers), timeout=30) as response:
                    raw = response.read(16 * 1024**2 + 1)
                    final_url = site_url(response.geturl(), url)
                    if response.status != 200 or len(raw) > 16 * 1024**2:
                        raise CollectionError('Invalid HTTP response')
                    html: str = raw.decode(response.headers.get_content_charset() or 'utf-8')
                    document(html)
                    if any(marker in html.lower() for marker in ('just a moment', 'cf-challenge', 'challenge-platform')):
                        raise CollectionError('Cloudflare challenge')
                    cookies = {c['name']: c for c in self.session['cookies']}
                    for header in response.headers.get_all('Set-Cookie', []):
                        parsed = SimpleCookie()
                        parsed.load(header)
                        for name, morsel in parsed.items():
                            cookies[name] = {**cookies.get(name, {'name': name,
                                             'domain': urlsplit(final_url).hostname, 'path': '/'}),
                                             'value': morsel.value}
                    self.session['cookies'] = list(cookies.values())
                return html
            except (OSError, ValueError, LookupError, CollectionError, CookieError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                    if exc.code == 429:
                        # The common solver hides Retry-After; this read shows it.
                        state, wait = retry_after(exc.headers.get('Retry-After'), received_at=time.time())
                        raise BrowserOutcome(Outcome('remote_rate_limited', 'remote', state, wait)) from None
            finally:
                self.last_request = time.monotonic()
        return self._fetch_solver(url, request_id)

    def _fetch_solver(self, url: str, request_id: str) -> str:
        """Read one page through the shared solver and log the correlated result."""
        time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        started, reason = time.monotonic(), 'unexpected_exception'
        try:
            html = self._solve_common(url, request_id)
            reason = 'none'
            return html
        except BrowserOutcome as exc:
            reason = exc.outcome.code
            raise
        except (OSError, ValueError, CollectionError) as exc:
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
            reason = 'browser_timeout' if timed_out else 'unknown_browser_failure'
            raise BrowserOutcome(Outcome(reason, 'local' if timed_out else 'unknown')) from None
        finally:
            self.last_request = time.monotonic()
            emit(service='collector', stage='solver', code='completed' if reason == 'none' else 'failed',
                 reason=reason, request_id=request_id,
                 duration_ms=max(0, int((self.last_request - started) * 1000)))

    def _common_busy(self) -> bool:
        """The solver queues silently until the budget ends, so read its pool first."""
        try:
            with urlopen(self.endpoint.rsplit('/', 1)[0] + '/browsers', timeout=5) as response:
                pool = json.loads(response.read(65537))
            return type(pool['available']) is int and pool['available'] < 1
        except (OSError, ValueError, TypeError, KeyError):
            return False  # A route that exposes only /v1 gives no pool evidence.

    def _solve_common(self, url: str, request_id: str) -> str:
        site_url(url, DEFAULT_CATEGORY)
        if self._common_busy():
            raise BrowserOutcome(Outcome('browser_busy', 'local'))
        # The solver serves its response cache only when waitInSeconds is zero.
        # A cached category page could advance the cursor on old data.
        payload = {'cmd': 'request.get', 'url': url, 'maxTimeout': self.timeout * 1000, 'waitInSeconds': 1}
        request = Request(self.endpoint, json.dumps(payload).encode(),
                          {'Content-Type': 'application/json', 'X-Request-ID': request_id})
        try:
            with urlopen(request, timeout=self.timeout + 20) as response:
                if response.geturl() != self.endpoint:
                    raise CollectionError('Solver redirected the request')
                raw = response.read(16 * 1024**2 + 1)
        except HTTPError as exc:
            with exc:
                raise BrowserOutcome(self._common_failure(exc.code, exc.read(8193))) from None
        if len(raw) > 16 * 1024**2:
            raise BrowserOutcome(Outcome('invalid_content', 'unknown'))
        data = json.loads(raw)
        solution = data.get('solution') if isinstance(data, dict) else None
        if not isinstance(solution, dict) or data.get('status') != 'ok':
            raise BrowserOutcome(Outcome('unknown_browser_failure', 'unknown'))
        site_url(str(solution.get('url') or ''), url)
        status = solution.get('status')
        if status in (200, 429):
            # After a 429, the next read is direct and can see Retry-After.
            self.session = {k: solution.get(k) for k in ('url', 'cookies', 'userAgent')}
        if status != 200:
            code = ('remote_rate_limited' if status == 429 else
                    'remote_http_failure' if type(status) is int else 'unknown_browser_failure')
            raise BrowserOutcome(Outcome(code, 'remote' if type(status) is int else 'unknown'))
        html = solution.get('response')
        try:
            document(html if isinstance(html, str) else '')
        except CollectionError:
            self.session = {}
            raise BrowserOutcome(Outcome('invalid_content', 'remote')) from None
        return str(html)

    @staticmethod
    def _common_failure(status: int, raw: bytes) -> Outcome:
        """Map only the exact messages of the pinned solver; keep the rest unknown."""
        try:
            data = json.loads(raw)
            message = data['message'] if data['status'] == 'error' else ''
            if not isinstance(message, str):
                raise TypeError('Invalid solver message')
        except (ValueError, TypeError, KeyError):
            # The reverse proxy answers 504 itself when the solver is too slow.
            return Outcome('browser_timeout', 'local') if status == 504 else Outcome('unknown_browser_failure', 'unknown')
        if re.search(r'Timeout after [0-9.]+ seconds', message):
            return Outcome('browser_timeout', 'local')
        if 'Cloudflare has blocked this request' in message:
            return Outcome('remote_http_failure', 'remote')
        if 'Failed to solve Cloudflare challenge' in message:
            return Outcome('invalid_content', 'remote')
        return Outcome('unknown_browser_failure', 'unknown')

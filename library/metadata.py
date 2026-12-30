"""Bounded public metadata adapters and conservative deterministic identity."""
from __future__ import annotations

import json
from contextvars import ContextVar
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit, urljoin
from urllib.request import HTTPRedirectHandler, Request, build_opener

from library.catalog import Catalog
from library.french_metadata import clean_discovery_label
from library.primitives import LibraryError, WorkingState, now, lock

from booksys_core.network_admission import RollingBudget
from library.cover_transport import fetch_binary

if TYPE_CHECKING:
    from library.identification_limit import Search
    from library.bdnex import BDneXClient
    from library.cover_confirmation import CoverSource
    from library.reader_inputs import FileIdentity

PROVIDER_BUDGET: ContextVar[RollingBudget | None] = ContextVar('current_provider_budget', default=None)

REDIRECT_CHARGE: ContextVar[Callable[[], None] | None] = ContextVar('provider_redirect_charge', default=None)

Fetch = Callable[[str], tuple[int, str]]


from library.bibliographic import equivalent_isbn, normalized, isbn13


def discovery_hint(title: str, embedded: dict[str, Any]) -> dict[str, str]:
    """Normalize captured captions for search only, never for identity proof."""
    title = re.sub(r'\[\s*(?:pdf|cbr|cbz|epub|hd|multi)\s*\]|\([^)]*\b(?:pdf|cbr|cbz|epub|scan)\b[^)]*\)',
                   ' ', title, flags=re.I)
    title, author, number = clean_discovery_label(title)
    title = re.sub(r'\[[^]]*\]|\b(?:PDF|CBR|CBZ|EPUB|HD|FRENCH|MULTI)\b', ' ', title, flags=re.I)
    title = re.sub(r'\s*[-–|]\s*$', '', title)
    volume = re.search(r'\b(?:tome|vol(?:ume)?|t)\.?\s*(\d+)\b', title, re.I)
    return {'title': ' '.join(title.split())[:200], 'author': (str(embedded.get('Writer', '')) or author)[:120],
            'number': str(embedded.get('Number', '')) or number or (volume.group(1) if volume else '')}


class QualifiedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> Any:
        target = urlsplit(urljoin(req.full_url, newurl))
        if (target.scheme != 'https' or target.hostname != urlsplit(req.full_url).hostname
                or target.username or target.password or target.port):
            raise LibraryError('Provider redirect escapes qualified origin')
        charge = REDIRECT_CHARGE.get()
        if charge is not None:
            charge()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_fetch(url: str) -> tuple[int, str]:
    parts = urlsplit(url)
    google = parts.hostname == 'www.googleapis.com'
    if parts.hostname == 'www.bedetheque.com':
        # Provider links can mix Unicode with existing escapes. Keep the
        # original URL for policy and cache lookups in the caller.
        safe = "/%:@!$&'()*+,;="
        url = parts._replace(path=quote(parts.path, safe=safe),
                             query=quote(parts.query, safe=safe + '?')).geturl()
    try:
        headers = {'User-Agent': 'Booksys/0.1 (personal metadata catalogue)',
                   'Accept': 'application/json,text/html'}
        if google:
            key_file = os.environ.get('GOOGLE_BOOKS_API_KEY_FILE')
            if key_file:
                try:
                    with Path(key_file).open() as key_stream:
                        key = key_stream.read(4096).strip()
                except (OSError, ValueError):
                    return 403, ''
            else:
                key = os.environ.get('GOOGLE_BOOKS_API_KEY', '').strip()
            if re.fullmatch(r'[A-Za-z0-9_-]+', key):
                headers['X-Goog-Api-Key'] = key
        request = Request(url, headers=headers)
        # Network reads have finite socket timeouts so an unavailable peer cannot hold a worker forever.
        with build_opener(QualifiedRedirect).open(request, timeout=15) as response:
            # Public letter indexes can exceed 2 MiB. Other pages keep that bound.
            target = urlsplit(response.geturl())
            limit = (8 if target.hostname == 'www.bedetheque.com' and
                     re.fullmatch(r'/bandes_dessinees_[A-Z0]\.html', target.path)
                     else 2) * 1024 ** 2
            body = response.read(limit + 1)
            if len(body) > limit:
                raise LibraryError('Provider response exceeds limit')
            return response.status, body.decode('utf-8')
    except HTTPError as exc:
        admission = PROVIDER_BUDGET.get()
        if not google and admission is not None and (exc.code == 429 or exc.headers.get('Retry-After') is not None):
            admission.remote_deadline(exc.headers.get('Retry-After'))
        return exc.code, ''


class Providers:
    def __init__(self, cache: Path, *, fetch: Fetch = http_fetch, interval: float = 1,
                 budget: int = 12, shared: Path | None = None,
                 binary_fetch: Callable[[str], tuple[int, bytes]] = fetch_binary):
        self.cache, self.fetch, self.interval, self.budget = cache, fetch, interval, budget
        self.shared = shared
        self.binary_fetch = binary_fetch
        from booksys_core.network_admission import configured_budget
        self.admission = configured_budget('provider')
        if self.admission is None and shared is not None:
            self.admission = RollingBudget(shared/'provider-admission.yaml')
        from library.operational_state import ProviderCache
        self._cache=ProviderCache(shared or (self.admission.path.parent if self.admission else cache.parent),str(cache.absolute()))
        self.last_request = 0.0
        self.google_retry_at = 0.0
        self.events: list[dict[str, Any]] = []
        from library.bdnex import configured_client
        self.bdnex = configured_client()

    def get(self, url: str, *, binary: bool = False, cached_only: bool = False) -> dict[str, Any]:
        if self.shared is None:
            result = self._get(url, binary=binary, cached_only=cached_only)
        else:
            with lock(self.shared / 'library-network.lock'):
                result = self._get(url, binary=binary, cached_only=cached_only)
        result = {**result, 'dependency': urlsplit(url).hostname}
        self.events.append({key: result[key] for key in ('status', 'http_status', 'reason', 'dependency', 'retrieved_at', 'expires', 'exception_type', 'failure_reason') if key in result})
        return result

    def get_binary(self, url: str) -> dict[str, Any]:
        from library.french_metadata import BASE, reference_url
        from library.french_source import robots_allowed
        url = reference_url(url)
        policy = self.get(BASE + '/robots.txt')
        if policy['status'] != 'ok' or 'user-agent:' not in policy.get('body', '').lower():
            return {'status': 'unavailable', 'reason': 'Robots policy unavailable'}
        if not robots_allowed(policy['body'], url):
            return {'status': 'robots_disallowed', 'reason': 'Robots policy disallows cover'}
        return self.get(url, binary=True)

    def cached_page(self, url: str) -> dict[str, Any]:
        """Read retained evidence without a network lock or a provider event."""
        return self._get(url, cached_only=True)

    def _get(self, url: str, *, binary: bool = False, cached_only: bool = False) -> dict[str, Any]:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.hostname not in
                ('openlibrary.org', 'catalogue.bnf.fr', 'www.bedetheque.com', 'www.googleapis.com')
                or parts.username or parts.password or parts.port
                or (parts.hostname == 'www.googleapis.com' and parts.path != '/books/v1/volumes')):
            raise LibraryError('Unqualified provider URL')
        cache_key = 'cover-binary-v1:' + url if binary else url
        cached=self._cache.get(cache_key)
        if cached is not None and (cached_only or cached['expires'] > time.time()):
            return cached
        if cached_only:
            return {'status': 'no_match', 'url': url}
        if parts.hostname == 'www.googleapis.com' and time.monotonic() < self.google_retry_at:
            return {'status': 'unavailable', 'http_status': 429, 'url': url, 'retrieved_at': now()}
        if self.admission is None and self.budget <= 0:
            return {'status': 'unavailable', 'reason': 'Request budget exhausted', 'url': url}
        if self.admission is None:
            spacing = max(self.interval, 6.3) if parts.hostname == 'www.bedetheque.com' else self.interval
            time.sleep(max(0, spacing - (time.monotonic() - self.last_request)))
        try:
            self.charge(public=parts.hostname == 'www.bedetheque.com')
        except LibraryError as exc:
            return {'status': 'unavailable', 'reason': str(exc), 'url': url}
        self.last_request = time.monotonic()
        try:
            context = REDIRECT_CHARGE.set(lambda: self.charge(public=parts.hostname == 'www.bedetheque.com'))
            budget_context = PROVIDER_BUDGET.set(self.admission)
            try:
                status, body = self.binary_fetch(url) if binary else self.fetch(url)
            finally:
                REDIRECT_CHARGE.reset(context)
                PROVIDER_BUDGET.reset(budget_context)
            result = {'status': 'ok' if status == 200 else 'unavailable',
                      'http_status': status, 'body': body if status == 200 else '',
                      'url': url, 'retrieved_at': now(),
                      'expires': time.time() + (7 * 86400 if status == 200 else 300)}
            if parts.hostname == 'www.googleapis.com' and status in (403, 429):
                self.google_retry_at = time.monotonic() + 300
        except (OSError, ValueError, LibraryError) as exc:
            if str(exc) == 'Request budget exhausted':
                return {'status': 'unavailable', 'reason': str(exc), 'url': url}
            from booksys_core.diagnostics import exception_details
            diagnostic = exception_details(exc)
            result = {'status': 'unavailable', 'reason': str(exc), 'url': url,
                      'exception_type': diagnostic['exception_type'], 'failure_reason': diagnostic['reason'],
                      'retrieved_at': now(), 'expires': time.time() + 300}
        result['dependency'] = parts.hostname
        if self.admission is not None:
            from library.dependency_recovery import DependencyRecovery
            response_status = int(result.get('http_status', 0))
            DependencyRecovery(self.admission.path.parent/'dependency-readiness.yaml').observe(
                str(parts.hostname), available=(response_status not in (0, 429)
                    and response_status < 500), at=time.time(), url=url)
        self._cache.retain(cache_key,result)
        return result

    def charge(self, *, public: bool = False) -> None:
        if self.admission is None and self.budget <= 0:
            raise LibraryError('Request budget exhausted')
        if self.admission is not None:
            from booksys_core.network_admission import BudgetWait
            from booksys_core.errors import CollectionError
            try:
                admission = self.admission
                if public:
                    admission.debit(minimum_spacing=max(self.interval, 6.3))
                else:
                    admission.debit()
            except BudgetWait as exc:
                # Redirects debit the same budget. Wait only for a short pacing
                # gap. A window limit or remote deadline still defers the task.
                delay = exc.due - time.time()
                if not 0 < delay <= max(self.interval, 6.3 if public else 0):
                    raise LibraryError('Request budget exhausted') from exc
                time.sleep(delay)
                try:
                    if public:
                        admission.debit(minimum_spacing=max(self.interval, 6.3))
                    else:
                        admission.debit()
                except BudgetWait as retry:
                    raise LibraryError('Request budget exhausted') from retry
                except CollectionError as retry:
                    raise LibraryError('Network authority unavailable') from retry
            except CollectionError as exc:
                raise LibraryError('Network authority unavailable') from exc
            return
        self.budget -= 1

    def discover(self, title: str, *, author: str = '', number: str = '') -> dict[str, Any]:
        query: dict[str, Any] = {'title': title[:200], 'limit': 5,
            'fields': 'key,title,author_name,isbn,edition_key,publisher,language,first_publish_year'}
        if author:
            query['author'] = author[:120]
        # Volume stays in the title query; OpenLibrary has no qualified volume index.
        if number and not re.search(r'\b(?:vol(?:ume)?|tome|t)\.?\s*' + re.escape(number) + r'\b', title, re.I):
            query['title'] += ' volume ' + number
        url = 'https://openlibrary.org/search.json?' + urlencode(query)
        response = self.get(url)
        if response['status'] != 'ok':
            return response
        try:
            data = json.loads(response['body'])
            if not isinstance(data, dict) or not isinstance(data.get('docs'), list):
                raise LibraryError('Unexpected OpenLibrary search response')
            return {'status': 'ok', 'candidates': data['docs'][:5], 'url': url,
                    'retrieved_at': response['retrieved_at']}
        except (ValueError, LibraryError, TypeError) as exc:
            return {'status': 'unavailable', 'reason': str(exc), 'url': url}

    def resolve_discovery(self, discovery: dict[str, Any]) -> list[dict[str, Any]]:
        """Resolve at most three search hits. Search titles never establish identity."""
        attempts = []
        seen = set()
        for hit in discovery.get('candidates', [])[:5]:
            if not isinstance(hit, dict):
                continue
            references = hit.get('edition_key', [])
            if not isinstance(references, list):
                continue
            for reference in references:
                if isinstance(reference, str) and re.fullmatch(r'OL\d+M', reference) and reference not in seen:
                    seen.add(reference)
                    attempts.append(self.edition(reference))
                    break
            if len(attempts) == 3:
                break
        return attempts

    def edition(self, reference: str) -> dict[str, Any]:
        code = isbn13(reference)
        if code:
            url = f'https://openlibrary.org/isbn/{code}.json'
        elif re.fullmatch(r'OL\d+M', reference):
            url = f'https://openlibrary.org/books/{reference}.json'
        else:
            raise LibraryError('Invalid OpenLibrary edition reference')
        response = self.get(url)
        if response['status'] != 'ok':
            return response
        try:
            data = json.loads(response['body'])
            if not isinstance(data, dict) or not isinstance(data.get('type'), dict):
                raise LibraryError('Malformed OpenLibrary edition record')
            for field in ('authors', 'languages', 'works'):
                if not isinstance(data.get(field, []), list) or any(not isinstance(item, dict)
                        or not isinstance(item.get('key'), str) for item in data.get(field, [])):
                    raise LibraryError('Malformed OpenLibrary edition links')
            for field in ('publishers', 'isbn_13', 'source_records'):
                if not isinstance(data.get(field, []), list) or any(not isinstance(item, str)
                        for item in data.get(field, [])):
                    raise LibraryError('Malformed OpenLibrary edition values')
            if any(not isinstance(data.get(field, ''), str) for field in ('title', 'publish_date', 'edition_name', 'key')):
                raise LibraryError('Malformed OpenLibrary edition fields')
            if (data.get('type', {}).get('key') != '/type/edition' or
                    (code and code not in data.get('isbn_13', [])) or
                    (not code and data.get('key') != '/books/' + reference)):
                raise LibraryError('Unexpected OpenLibrary edition response')
            authors = data.get('authors', [])
            author = ''
            if len(authors) == 1 and re.fullmatch(r'/authors/OL\d+A', authors[0].get('key', '')):
                result = self.get('https://openlibrary.org' + authors[0]['key'] + '.json')
                if result['status'] == 'ok':
                    author_data = json.loads(result['body'])
                    if not isinstance(author_data, dict) or not isinstance(author_data.get('name', ''), str):
                        raise LibraryError('Malformed OpenLibrary author')
                    author = author_data.get('name', '')
            languages = data.get('languages', [])
            language = languages[0]['key'].split('/')[-1] if len(languages) == 1 else ''
            language = {'eng': 'en', 'fre': 'fr', 'fra': 'fr', 'jpn': 'ja'}.get(language, language)
            publishers = data.get('publishers', [])
            works = data.get('works', [])
            volume = re.search(r'\b(?:vol(?:ume)?\.?|tome)\s*(\d+)\b', data['title'], re.I)
            candidate = {'source': 'openlibrary', 'upstream': 'openlibrary', 'url': url,
                'retrieved_at': response['retrieved_at'], 'isbn': code or next((value for value in
                    data.get('isbn_13', []) if isinstance(value, str) and isbn13(value)), None), 'title': data['title'],
                'author': author, 'number': volume.group(1) if volume else '',
                'language': language, 'publisher': publishers[0] if len(publishers) == 1 else '',
                'date': data.get('publish_date', ''), 'revision': data.get('edition_name', ''),
                'work_ref': works[0]['key'] if len(works) == 1 else '', 'edition_ref': data['key'],
                'medium': 'print' if normalized(data.get('physical_format', '')) in
                    ('paperback', 'hardcover', 'hardback', 'softcover', 'broché', 'relié') else 'unknown',
                'unnumbered': not volume and len(works) == 1,
                'source_records': data.get('source_records', [])}
            if any('bnf' in record.casefold() for record in candidate['source_records']):
                candidate['upstream'] = 'bnf'
            return {'status': 'ok', 'candidate': candidate}
        except (ValueError, KeyError, TypeError, LibraryError) as exc:
            return {'status': 'unavailable', 'reason': str(exc), 'url': url}

    def source(self, provider: str, reference: str) -> dict[str, Any]:
        if provider == 'bnf' and isbn13(reference):
            from library.bnf import parse_bnf
            url = 'https://catalogue.bnf.fr/api/SRU?' + urlencode({
                'version': '1.2', 'operation': 'searchRetrieve',
                'query': f'bib.fuzzyISBN all \"{reference}\"',
                'recordSchema': 'unimarcxchange', 'maximumRecords': 2})
            response = self.get(url)
            if response['status'] != 'ok':
                return response
            try:
                return {'status': 'ok', 'candidate': parse_bnf(response['body'], reference,
                    url, response['retrieved_at'])}
            except LibraryError as exc:
                return {'status': 'not_found' if str(exc) == 'BnF edition not found' else 'unavailable',
                        'reason': str(exc), 'url': url}
        if provider == 'openlibrary':
            return self.edition(reference)
        raise LibraryError('Invalid provider or reference')

    def cached_bedetheque_isbn(self, isbn: str) -> dict[str, Any]:
        from library.french_metadata import parse_album_page

        attempt: dict[str, Any] = {'source': 'bedetheque', 'isbn': isbn, 'status': 'no_match',
                                   'retrieved_at': now()}
        for url in sorted(self._cache.bedetheque_album_urls(isbn)):
            page = self.get(url, cached_only=True)
            if page['status'] != 'ok':
                continue
            try:
                album = parse_album_page(page['body'], url, page['retrieved_at'])
            except LibraryError:
                continue
            if equivalent_isbn(album.fields['isbn'] or '') != isbn:
                continue
            if 'candidate' in attempt:
                if attempt['candidate']['edition_ref'] == album.reference_id:
                    continue  # Both URL forms can name the same album page.
                attempt.pop('candidate')
                attempt['status'] = 'ambiguous'
                break
            attempt.update(status='ok', candidate=album.to_match_candidate())
        return attempt


def add_assertions(asset: dict[str, Any], response: dict[str, Any]) -> None:
    asset.setdefault('source_attempts', []).append({k: v for k, v in response.items() if k not in ('body', 'fields')})
    asset['source_attempts'] = asset['source_attempts'][-50:]


def _corroborated_heading_candidates(state: dict[str, Any], asset_id: str,
                                     candidates: list[dict[str, Any]], providers: Providers) -> list[dict[str, Any]]:
    from library.asset_evidence import bind_evidence
    from library.bdnex import family_lookup_for
    from library.work_enrichment import printed_concordance
    from library.work_identity import _evaluate_exact_work, evaluate_work, uses_candidate_concordance

    asset = state['assets'][asset_id]
    evidence = bind_evidence(state, asset_id)
    family_lookup = family_lookup_for(providers)
    outcome = evaluate_work(evidence, candidates, family_lookup=family_lookup)
    if uses_candidate_concordance(outcome):
        matches: list[dict[str, Any]] = outcome['concordant_candidates']
        return matches
    evidence = bind_evidence(state, asset_id, include_capture=False)
    evidence = printed_concordance(evidence, asset, candidates, family_lookup=family_lookup)
    outcome = _evaluate_exact_work(evidence, candidates)
    return outcome['concordant_candidates'] if outcome['status'] == 'identified' else []


def _search_bookys_heading(state: dict[str, Any], asset_id: str, client: BDneXClient,
                           providers: Providers, inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from library.bdnex import bookys_heading_input

    # One input leaves room for both scan-prefix cleanup and the heading.
    if len(inputs) != 1:
        return []
    heading = bookys_heading_input(state, asset_id, inputs[0])
    if heading is None:
        return []
    fallback = client.match(asset_id, [heading])
    asset = state['assets'][asset_id]
    asset['bdnex'] = {**asset['bdnex'], 'bookys_heading_fallback': fallback}
    if fallback['status'] != 'ok':
        providers.events.append({**fallback, 'retrieved_at': now()})
        return []
    return _corroborated_heading_candidates(state, asset_id, fallback['candidates'], providers)


def prepare_enrichment(store: Catalog, asset_id: str, providers: Providers,
           references: list[tuple[str, str]], *, reception: Path | None = None,
           family_only: bool = False) -> dict[str, Any]:
    from library import content_screen, operator_names
    from library.identification_limit import interrupted
    from library.origins import source_retired
    from library.work_items import WorkHeld
    from library.telegram_family import with_telegram_family, without_telegram_family

    state = store.result_set('identify', {'assets': [asset_id]}, media=False)
    if content_screen.apply(state, asset_id):
        return state
    asset = state['assets'][asset_id]
    if operator_names.duplicate(asset) or source_retired(asset):
        return state
    if operator_names.name_required(state, asset_id):
        raise WorkHeld('Operator name required', reason='operator_name_required')
    before = dict(asset)
    try:
        if not family_only:
            recorded = asset.get('work_result') or {}
            result = without_telegram_family(recorded)
            if result is not recorded:
                asset['work_result'] = result
            _enrich_asset(store, state, asset_id, providers, references, reception=reception)
            if interrupted(asset, before):
                providers.events.append({'status': 'interrupted'})
        updated = with_telegram_family(asset, state['origins'], asset_id)
        if updated != (asset.get('work_result') or {}):
            asset['work_result'] = updated
    except content_screen.ScreenedContent:
        # Keep the retained record. Do not retain the text that triggered the decision.
        if isinstance(state, WorkingState):
            before = dict(state.original['assets'][asset_id])
        state['assets'][asset_id] = before
        content_screen.exclude(state['assets'][asset_id])
    return state


def _enrich_asset(store: Catalog, state: dict[str, Any], asset_id: str, providers: Providers,
                  references: list[tuple[str, str]], *, reception: Path | None) -> dict[str, Any]:
    from library import content_screen, operator_names
    from library.identification_limit import manual_reason

    asset = state['assets'][asset_id]
    if operator_names.approved(asset) or (not references and manual_reason(asset)):
        return state
    origins = content_screen.linked_origins(state, asset_id)
    previous = asset.get('work_result', {})
    from library.asset_evidence import bind_evidence
    from library.evidence_stage import accepted_identity, current_barcode
    from library.file_evidence import label_hint_queries, printed_evidence
    from library.origins import resolve_verified_origin
    from library.readers import READER_POLICY
    from library.printed_model import single_printed_isbn
    from library.work_enrichment import enrich_work

    accepted = accepted_identity(asset)
    barcode = current_barcode(asset, asset_id)
    if barcode.get('codes') and not asset.get('printed'):
        asset['printed'] = printed_evidence(asset_id, barcode, [])

    def cover_source() -> Path | tuple[Path, FileIdentity]:
        assert reception is not None
        media_format = asset.get('format')
        manifest = asset.get('page_manifest')
        pages = asset.get('pages')
        # Version 4 changed the size limit. Version 3 proves the same page order.
        proven = (asset.get('status') == 'validated' and asset.get('reader_policy') in ('single-comic-3', READER_POLICY)
                  and type(pages) is int and pages > 0
                  and (media_format == 'pdf' or (media_format in ('cbz', 'cbr') and bool(manifest)
                                                 and len(manifest) == pages)))
        origin_id, path, identity = resolve_verified_origin(store, reception, state, asset_id,
                                                           reuse_intake_digest=proven)
        origin = state['origins'][origin_id]
        if proven and not origin.get('parent_origin') and origin.get('fingerprint') == list(identity):
            return path, identity
        return path

    source = cover_source if reception is not None else None
    _prepare_album(state, asset_id, providers, references, cover_source=source)
    content_screen.check_catalogue(asset, origins, ())
    result = asset['work_result']
    from library.private_units import CHAPTER_ACCEPTED
    if result['status'] in ('private', 'periodical') or result.get('reason_code') in (
            'periodical_issue_uncertain', CHAPTER_ACCEPTED):
        return state
    if not references and previous.get('status') == 'identified' and asset['work_result'] is previous:
        from library.work_enrichment import refresh_series_metadata

        refresh_series_metadata(asset, previous, providers)
        return state
    if result['status'] in ('review', 'no_match') and (code := single_printed_isbn(asset)):
        from library.work_enrichment import enrich_printed_isbn_album

        response = providers.cached_bedetheque_isbn(code)
        add_assertions(asset, response)
        if response['status'] == 'ok' and not enrich_printed_isbn_album(
                state, asset_id, code, response['candidate'], providers):
            content_screen.check_catalogue(asset, origins, ())
            return state  # Keep the asset in review when its own labels conflict.
    content_screen.check_catalogue(asset, origins, ())
    from library.series_evidence import apply

    apply(state, asset_id, providers, previous=previous)
    content_screen.check_catalogue(asset, origins, ())
    result = asset['work_result']
    if (not accepted and result['status'] in ('review', 'no_match')
            and result.get('collection') != 'webtoon'
            and result.get('reason_code') != 'series_proof_conflict'
            and isinstance(directory := getattr(store, 'directory', None), Path)):
        def verify_inputs() -> None:
            if isinstance(state, WorkingState) and state.conflict is not None:
                store.verify_result(state.conflict)

        labels = bind_evidence(state, asset_id)['labels']
        previous_hint = asset.get('label_hint')
        queries = label_hint_queries(asset, labels, directory, before_request=verify_inputs)
        hint = asset.get('label_hint')
        if hint and hint is not previous_hint and hint.get('provider') == 'gemini':
            call = hint['calls'][-1]
            if 'retry_at' in call:
                providers.events.append({'dependency': 'gemini', 'status': 'unavailable', 'http_status': 429,
                                         'reason': 'Request budget exhausted', 'retry_at': call['retry_at']})
            elif call.get('truncated'):
                providers.events.append({'dependency': 'gemini', 'status': 'unavailable',
                                         'reason': 'Gemini output truncated'})
        if queries:
            enrich_work(state, asset_id, providers, cover_source=source, fallback_queries=queries)
            content_screen.check_catalogue(asset, origins, ())
    return state


def _prepare_album(state: dict[str, Any], asset_id: str, providers: Providers,
                   references: list[tuple[str, str]], *, cover_source: CoverSource | None) -> dict[str, Any]:
    asset = state['assets'][asset_id]
    from library import content_screen

    origins = content_screen.linked_origins(state, asset_id)
    from library.webtoons import webtoon_result
    webtoon = webtoon_result(state, asset_id)
    if webtoon is not None:
        asset['work_result'] = webtoon
        return state
    # Automatic cycles preserve accepted identities and their original evidence.
    # This also protects tasks already queued before a metadata method update.
    if not references and asset.get('work_result', {}).get('status') == 'identified':
        return state
    from library.asset_evidence import bind_evidence
    from library.periodicals import adult_periodical_result, periodical_result
    from library.printed_model import single_printed_isbn
    from library.private_units import (CHAPTER_ACCEPTED, STATUS as PRIVATE, bound_album, chapter_result,
                                       file_evidence_digest, private_result)
    from library.reading_adult import adult_origin
    evidence = bind_evidence(state, asset_id)
    periodical = periodical_result(evidence)
    previous = asset.get('work_result', {})
    adult = adult_origin({oid: state['origins'][oid] for oid in asset.get('origins', [])})
    if adult and (previous.get('status') != 'series_identified' or previous.get('reason_code') == CHAPTER_ACCEPTED):
        exclusive = None
        if not references:
            album = bound_album(asset, evidence, lambda url: providers.cached_page(url))
            chapter = chapter_result(asset, evidence, album)
            if chapter is not None:
                asset['work_result'] = chapter
                return state
            prior_evidence = previous.get('private_evidence', {})
            if (previous.get('status') == PRIVATE and prior_evidence.get('file_input')
                    == file_evidence_digest(asset, evidence) and prior_evidence.get('album', {}) == album):
                return state
            exclusive = private_result(asset, evidence, album)
        if exclusive is None:
            exclusive = adult_periodical_result(asset, evidence)
        if exclusive is not None:
            asset['work_result'] = exclusive
            return state
    if periodical is not None:
        asset['work_result'] = periodical
        return state
    from library.author_title import existing_title_anchor, title_queries
    from library.bdnex import identity_for, inputs_for, match_with_fallbacks
    from library.bdnex_protocol import digest
    from library.work_enrichment import apply_bdnex_decision, enrich_author_title, enrich_work, exact_bdnex_reference
    local_candidates = []
    exact_page_attempts: list[dict[str, str]] = []
    client = getattr(providers, 'bdnex', None)
    titles, marked_creator = title_queries(evidence, asset) if client is not None and not references else ({}, False)
    label_titles = any('label' in sources for sources in titles.values())
    title_fallback = bool(titles) and not label_titles
    if client is not None and titles and marked_creator:
        enrich_author_title(asset, evidence, providers, client, titles, cover_source, marked_creator=True, origins=origins)
        return state
    inputs = inputs_for(state, asset_id) if client is not None or asset.get('bdnex', {}).get('decision_input') else []
    identity = identity_for(state, asset_id) if inputs else {}
    decision_input = digest({'inputs': inputs, 'identity': identity})
    if (asset.get('work_result', {}).get('status') == 'identified'
            and asset.get('bdnex', {}).get('status') == 'ok'):
        # Retry enrichment from retained proposals without querying BDneX again.
        # Re-evaluate against current asset evidence before retaining identity.
        retained = asset['bdnex']
        if 'decision_input' in retained:
            if retained['decision_input'] == decision_input:
                if not references and apply_bdnex_decision(state, asset_id, providers, retained, cover_source=cover_source):
                    return state
            else:
                # Changed file evidence requires a new provider decision.
                asset.pop('bdnex')
                asset.pop('work_result')
        local_candidates = asset.get('bdnex', {}).get('candidates', [])
        heading_candidates = asset.get('bdnex', {}).get('bookys_heading_fallback', {}).get('candidates', [])
        if heading_candidates:
            local_candidates = [*local_candidates, *_corroborated_heading_candidates(
                state, asset_id, heading_candidates, providers)]
        enrich_work(state, asset_id, providers, local_candidates, discovery=False, hydrate=True,
                    exact_page_attempts=exact_page_attempts, cover_source=cover_source)
        if asset['work_result']['status'] == 'identified' and not references:
            return state
        local_candidates = asset['work_result']['candidates']
    if client is not None and asset.get('work_result', {}).get('status') != 'identified':
        if inputs:
            response = match_with_fallbacks(client, asset_id, asset, evidence, inputs, identity)
            if 'decision' in response:
                response = {**response, 'decision_input': decision_input}
            content_screen.check_catalogue(asset, origins, response.get('candidates') or [])
            asset['bdnex'] = response
            if titles:
                unanchored = response['status'] == 'ok' and not existing_title_anchor(evidence, response['candidates'])
                if label_titles and unanchored:
                    enrich_author_title(asset, evidence, providers, client, titles, cover_source, origins=origins)
                    return state
                title_fallback = title_fallback and unanchored
            if response['status'] == 'ok':
                if not references and apply_bdnex_decision(state, asset_id, providers, response, cover_source=cover_source):
                    return state
                decision = response.get('decision', {})
                insufficient = not references and decision.get('reason') == 'insufficient'
                local_candidates = [] if insufficient else response['candidates']
                if insufficient:
                    proposed, file_series_alias = exact_bdnex_reference(
                        bind_evidence(state, asset_id), response['candidates'])
                    if file_series_alias:
                        local_candidates = proposed
                enrich_work(state, asset_id, providers, local_candidates, discovery=False, hydrate=True,
                            exact_page_attempts=exact_page_attempts, cover_source=cover_source)
                if asset['work_result']['status'] == 'identified' and not references:
                    return state
                # Exact-page assertions replace sparse sitemap rows even when
                # they contradict the proposal. Fallback must not resurrect it.
                local_candidates = asset['work_result']['candidates']
                if (not exact_page_attempts and not asset['work_result']['field_conflicts']
                        and asset['work_result']['status'] != 'identified'):
                    extra = _search_bookys_heading(state, asset_id, client, providers, inputs)
                    if extra:
                        enrich_work(state, asset_id, providers, [*local_candidates, *extra],
                                    discovery=False, hydrate=True, exact_page_attempts=exact_page_attempts, cover_source=cover_source)
                        if asset['work_result']['status'] == 'identified' and not references:
                            return state
                        local_candidates = asset['work_result']['candidates']
            else:
                providers.events.append({**response, 'retrieved_at': now()})
    enrich_work(state, asset_id, providers, local_candidates, exact_page_attempts=exact_page_attempts, cover_source=cover_source)
    if asset['work_result']['status'] == 'identified' and not references:
        return state
    # All external work happens on the snapshot, outside catalogue locks.
    candidates = list(local_candidates)
    for provider, ref in references:
        response = providers.source(provider, ref)
        add_assertions(asset, response)
        if response['status'] == 'ok' and 'candidate' in response:
            candidates.append(response['candidate'])
    embedded = asset.get('embedded', {})
    code = isbn13(str(embedded.get('ISBN', embedded.get('GTIN', ''))))
    title = str(embedded.get('Title', ''))
    hint_source = 'embedded:Title'
    if not title:
        for source, hint in sorted(asset.get('captured_hints', {}).items()):
            if isinstance(hint, dict) and isinstance(hint.get('title'), str) and hint['title'].strip():
                title, hint_source = hint['title'], source
                break
    printed_code = single_printed_isbn(asset)
    hint = discovery_hint(title, embedded) if title and not printed_code else {}
    if hint.get('title'):
        asset['discovery_hint'] = {**hint, 'raw_title': title, 'source': hint_source, 'validation': 'discovery_only'}
        asset['discovery'] = providers.discover(hint['title'], author=hint['author'], number=hint['number'])
        attempts = providers.resolve_discovery(asset['discovery'])
        asset['discovery']['edition_attempts'] = attempts
        candidates.extend(attempt['candidate'] for attempt in attempts
                          if attempt['status'] == 'ok' and 'candidate' in attempt)
    if code:
        response = providers.edition(code)
        asset.setdefault('source_attempts', []).append({k: v for k, v in response.items() if k != 'body'})
        if response['status'] == 'ok':
            candidates.append(response['candidate'])
    if not code and not printed_code:
        for candidate_code in list(dict.fromkeys(c.get('isbn') for c in candidates if isbn13(str(c.get('isbn', '')))))[:3]:
            response = providers.source('bnf', candidate_code)
            add_assertions(asset, response)
            if response['status'] == 'ok':
                candidates.append(response['candidate'])
    candidates = list({(candidate['source'], candidate['edition_ref']): candidate
                       for candidate in candidates}.values())
    printed = asset.get('printed')
    if printed:
        if printed.get('asset') != asset_id:
            raise LibraryError('Printed assertions are not bound to this asset')
        if printed_code:
            for provider in ('bnf', 'openlibrary'):
                response = providers.source(provider, printed_code)
                add_assertions(asset, response)
                if response['status'] == 'ok':
                    candidates.append(response['candidate'])
        candidates = list({(candidate['source'], candidate['edition_ref']): candidate
                           for candidate in candidates}.values())
    enrich_work(state, asset_id, providers, candidates, exact_page_attempts=exact_page_attempts, cover_source=cover_source)
    if title_fallback and client is not None and asset['work_result']['status'] != 'identified':
        enrich_author_title(asset, evidence, providers, client, titles, cover_source, origins=origins)
    return state


def search(store: Catalog, asset_id: str, providers: Providers, references: list[tuple[str, str]], *,
           now: datetime, reception: Path | None = None) -> tuple[dict[str, Any], Search]:
    """Search one file and count the search. The worker and the operator command both use this path."""
    from library import content_screen, operator_names
    from library.identification_limit import Search, assess, manual_reason, record_search
    from library.origins import source_retired

    start = len(providers.events)
    state = prepare_enrichment(store, asset_id, providers, references, reception=reception)
    asset = state['assets'][asset_id]
    if (content_screen.excluded(asset) or operator_names.duplicate(asset) or source_retired(asset)
            or (not references and isinstance(state, WorkingState)
                and manual_reason(state.original['assets'][asset_id]))):
        return state, Search()  # Nothing was searched.
    result = assess(asset, providers.events[start:])
    if result.outcome == 'done' and not references:  # A reference is an operator action.
        record_search(asset, result, now)
    return state, result


def enrich(store: Catalog, asset_id: str, providers: Providers,
           references: list[tuple[str, str]], *, reception: Path | None = None) -> dict[str, Any]:
    state, _ = search(store, asset_id, providers, references, now=datetime.now(timezone.utc), reception=reception)
    store.save(state, expected=state['revision'])
    from library.content_screen import excluded

    return store.working_set('identify', {'assets': [asset_id]}, media=not excluded(state['assets'][asset_id]))

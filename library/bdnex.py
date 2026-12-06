"""Private BDneX transport. Scores locate references; they never establish identity."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import time
from typing import Any, cast
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.parse import urlsplit

from library.bdnex_protocol import (
    FAMILY_PATH, FAMILY_SCHEMA, FamilyLookup, PIN, MAX_BODY, MAX_RESPONSE, digest, validate_request, validate_candidates,
    validate_decision, validate_family_request, validate_family_result, valid_match_counts,
)
from library.names import parse_name


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class BDneXClient:
    def __init__(self, endpoint: str, token: str, *, timeout: float = 5):
        parts = urlsplit(endpoint)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password
                or parts.path not in ('', '/') or parts.query or parts.fragment or not token):
            raise ValueError('Invalid private BDneX configuration')
        self.endpoint, self.token, self.timeout = endpoint.rstrip('/'), token, timeout
        self.retry_at = 0.0
        self.family_retry_at = 0.0

    def _post(self, path: str, body: bytes) -> Any:
        req = Request(self.endpoint + path, data=body,
                      headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
        # Private credentials must never follow redirects or ambient proxy settings.
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=self.timeout) as response:
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError('BDneX response too large')
        return json.loads(raw)

    def lookup_family(self, series: str, number: str) -> dict[str, Any] | None:
        if time.monotonic() < max(self.retry_at, self.family_retry_at):
            return None
        request = {'schema': FAMILY_SCHEMA, 'series': series, 'number': number}
        try:
            query = validate_family_request(request)
        except ValueError:
            return None
        try:
            result = self._post(FAMILY_PATH, json.dumps(request).encode())
            validate_family_result(result, query)
            if (type(result.get('schema')) is not int or result['schema'] != FAMILY_SCHEMA
                    or result.get('request') != digest(request) or result.get('engine') != PIN):
                raise ValueError('Invalid BDneX family binding')
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                # A worker can start before the service image gains this endpoint.
                self.family_retry_at = time.monotonic() + 60
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return {'index': result['index'], 'albums': result['albums']}

    def match(self, asset: str, inputs: list[dict[str, Any]], *,
              identity: dict[str, list[str]] | None = None, retry_prefix: bool = True) -> dict[str, Any]:
        result = self._match(asset, inputs, identity)
        if not retry_prefix or result['status'] != 'ok' or result['candidates']:
            return result

        # A scan prefix can hide a candidate. Try its basename without the prefix
        # only after the original request is empty, within the three-name budget.
        paths = {item['path'] for item in inputs}
        variants: list[dict[str, Any]] = []
        for item in inputs:
            if len(inputs) + len(variants) == 3:
                break
            folder, separator, filename = item['path'].rpartition('/')
            path = folder + separator + re.sub(r'^zz(?=[a-zÀ-ÿ])', '', filename, flags=re.I)
            if path not in paths:
                variants.append({**item, 'path': path})
                paths.add(path)
        if not variants:
            return result

        fallback = self._match(asset, variants, identity)
        fallback['query_paths'] = [item['path'] for item in variants]
        receipt = {'original_request': result['request']}
        if 'match_counts' in result:
            receipt['original_match_counts'] = result['match_counts']
        fallback['prefix_fallback'] = receipt
        return fallback

    def cooldown_deadline(self) -> datetime:
        remaining = max(self.retry_at - time.monotonic(), 0)
        return datetime.fromtimestamp(time.time() + remaining, timezone.utc)

    def _match(self, asset: str, inputs: list[dict[str, Any]],
               identity: dict[str, list[str]] | None) -> dict[str, Any]:
        if time.monotonic() < self.retry_at:
            return {'status': 'unavailable', 'reason': 'BDneX cooldown', 'dependency': 'bdnex'}
        try:
            request = {'schema': 1, 'asset': asset, 'inputs': inputs}
            if identity is not None:
                request['identity'] = identity
            validate_request(request)
            body = json.dumps(request).encode()
            if len(body) > MAX_BODY:
                raise ValueError('BDneX request too large')
        except ValueError:
            return {'status': 'unavailable', 'reason': 'BDneX request invalid', 'dependency': 'bdnex'}
        try:
            result = self._post('/v1/match', body)
            if (result.get('schema') != 1 or result.get('asset') != asset or result.get('request') != digest(request)
                    or result.get('engine') != PIN or not re.fullmatch('[a-f0-9]{64}', str(result.get('index', '')))):
                raise ValueError('Invalid BDneX binding')
            rows = validate_candidates(result['candidates'])
            if 'decision' in result:
                validate_decision(result['decision'], rows)
            if not valid_match_counts(result.get('match_counts'), len(rows)):
                result.pop('match_counts', None)
            for row in rows:
                row['provenance'] = {'engine': PIN, 'index': result['index'], 'method': 'bdnex-sitemap-1'}
            return {**result, 'status': 'ok'}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            from booksys_core.diagnostics import exception_details
            diagnostic: dict[str, Any] = {'exception_type': exception_details(exc)['exception_type']}
            if isinstance(exc, HTTPError):
                diagnostic['http_status'] = exc.code
                exc.close()
                if exc.code == 400:
                    return {'status': 'unavailable', 'reason': 'BDneX request invalid', 'dependency': 'bdnex', **diagnostic}
            self.retry_at = time.monotonic() + 60
            return {'status': 'unavailable', 'reason': 'BDneX unavailable or invalid response', 'dependency': 'bdnex', **diagnostic}


def configured_client() -> BDneXClient | None:
    endpoint = os.environ.get('BOOKSYS_BDNEX_URL', '')
    if not endpoint:
        return None
    # Misconfiguration is a deployment error, never silently disable an enabled provider.
    token = Path(os.environ['BOOKSYS_BDNEX_TOKEN_FILE']).read_text().strip()
    # A client timeout starts the 60 s cooldown, so it must exceed the slowest normal match.
    timeout = float(os.environ.get('BOOKSYS_BDNEX_TIMEOUT_SECONDS', '30'))
    if not 1 <= timeout <= 300:
        raise ValueError('Invalid BDneX timeout')
    return BDneXClient(endpoint, token, timeout=timeout)


def family_lookup_for(providers: Any) -> FamilyLookup | None:
    return cast(FamilyLookup | None, getattr(getattr(providers, 'bdnex', None), 'lookup_family', None))


def identity_for(state: dict[str, Any], key: str) -> dict[str, list[str]]:
    from library.asset_evidence import bind_evidence, file_years
    from library.work_identity import asset_assertions, normalized

    fields: dict[str, set[str]] = {}
    evidence = bind_evidence(state, key)
    for assertion in asset_assertions(evidence):
        field = assertion['field']
        # Resolve a possible filename creator suffix after reading the exact
        # album. The complete caption still applies during worker validation.
        if field == 'title' and assertion.get('title_suffix_hint'):
            continue
        value = str(normalized(assertion['value'], field)).lower()
        if value:
            fields.setdefault(field, set()).add(value if len(value) <= 512 else '#' + digest(value))
    years = file_years(evidence)
    if years:
        fields['year'] = years
    # Two distinct values suffice to report conflicting file evidence.
    return {field: sorted(choices)[:2] for field, choices in fields.items()}


def inputs_for(state: dict[str, Any], key: str) -> list[dict[str, Any]]:
    asset = state['assets'][key]
    hints = {k: str(v) for k, v in asset.get('embedded', {}).items()
             if k in ('Web', 'Series', 'Number', 'Volume') and isinstance(v, (str, int))}
    inputs = []
    for oid in asset.get('origins', []):
        origin = state['origins'][oid]
        if origin.get('sha256') != key:
            raise ValueError('BDneX input is not bound to asset')
        name = origin.get('member') if origin.get('parent_origin') else origin.get('path')
        if isinstance(name, str):
            # Preserve a member's immediate folder, never expose host storage paths.
            parts = PurePosixPath(name).parts
            logical = '/'.join(parts[-2:])
            item = {'path': logical, 'embedded': hints}
            if item not in inputs:
                inputs.append(item)
    return inputs[:3]


def printed_series_queries(asset: dict[str, Any], key: str) -> list[str]:
    from library.file_evidence import qualified_opening_readings

    queries = [_series_query(page['fields'].get('series'), page['fields'].get('volume_number'))
               for page in qualified_opening_readings(asset)]
    if any(queries):
        return list(dict.fromkeys(filter(None, queries)))
    # Earlier methods may have kept a printed assertion but no structured page.
    provenance = asset.get('work_result', {}).get('evidence', {}).get('provenance', {})
    fields = {}
    for field in ('series', 'number'):
        values = {row['value'] for row in provenance.get(field, [])
                  if row.get('source') == 'printed:' + key and row.get('scope') == 'asset'
                  and isinstance(row.get('value'), str) and row['value'].strip()}
        if len(values) > 1:
            return []
        if values:
            fields[field] = values.pop()
    query = _series_query(fields.get('series'), fields.get('number'))
    return [query] if query else []


def _series_query(series: Any, number: Any) -> str:
    if not isinstance(series, str) or not series.strip():
        return ''
    if type(number) is int:
        number = str(number)
    if not number:
        return series.strip()
    if isinstance(number, str) and re.fullmatch(r'[0-9]{1,4}', number.strip()):
        return f'{series.strip()} - T{int(number)}'
    return ''


def match_with_fallbacks(client: BDneXClient, key: str, asset: dict[str, Any],
                         evidence: dict[str, Any], inputs: list[dict[str, Any]],
                         identity: dict[str, list[str]]) -> dict[str, Any]:
    """Keep the original identity hints and stop on the first candidate or provider failure."""
    from library.file_evidence import stored_label_hint

    def match(kind: str, names: list[dict[str, Any]]) -> dict[str, Any]:
        result = client.match(key, names, identity=identity)
        if result['status'] != 'ok' or not result['candidates']:
            return result
        # A scan-prefix retry can send a subset with a different spelling.
        used = result.get('query_paths', [item['path'] for item in names])
        receipt = {'query_kind': kind, 'query_paths': used}
        candidates = [{**row, 'provenance': {**row.get('provenance', {}), **receipt}}
                      for row in result['candidates']]
        return {**result, **receipt, 'candidates': candidates}

    response = match('label', inputs)
    seen = {PurePosixPath(item['path']).name for item in inputs}
    for kind in ('printed_series_number', 'stored_label_hint'):
        if response['status'] != 'ok' or response['candidates']:
            break
        if kind == 'printed_series_number':
            queries = printed_series_queries(asset, key)
        else:
            fields = stored_label_hint(asset, evidence['labels']).get('fields') or {}
            title = fields.get('title')
            queries = [_series_query(fields.get('series'), fields.get('number'))
                       or (title if isinstance(title, str) else '')]
        paths = []
        for value in queries:
            if not isinstance(value, str):
                continue
            name = ' '.join(re.sub(r'[/\\\x00-\x1f\x7f]', ' ', value).split())
            path = name[:1000] + '.cbz'
            if name not in ('', '.', '..') and path not in seen:
                paths.append({'path': path, 'embedded': inputs[0]['embedded']})
                seen.add(path)
        if paths:
            response = match(kind, paths[:3])
    return response


def bookys_heading_input(state: dict[str, Any], key: str, original: dict[str, Any]) -> dict[str, Any] | None:
    """A single direct Bookys item's heading can supply a logical search name."""
    asset = state['assets'][key]
    origins = asset.get('origins', [])
    if len(origins) != 1:
        return None
    origin = state['origins'][origins[0]]
    source = origin.get('source', '')
    if (origin.get('parent_origin') or origin.get('bundle')
            or not re.fullmatch(r'https://www\d*\.bookys-ebooks\.com/bandes-dessinees/\d+-[^/?#]+', source)):
        return None
    hint = asset.get('captured_hints', {}).get(source)
    title = hint.get('title') if isinstance(hint, dict) else None
    if not isinstance(title, str):
        return None
    fields = parse_name(re.sub(r'[/\\\x00-\x1f\x7f]', ' ', title))
    if not fields.get('series') or not fields.get('number'):
        return None
    name = f"{fields['series']} - T{str(fields['number']).zfill(2)}"
    if fields.get('title'):
        name += f" - {fields['title']}"
    path = name + '.cbz'
    if path == PurePosixPath(original['path']).name:
        return None
    return {'path': path, 'embedded': original['embedded']}

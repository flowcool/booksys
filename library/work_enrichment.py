"""Reference discovery, exact asset binding and work-level metadata orchestration."""
from __future__ import annotations

from collections.abc import Iterator
from functools import cache
import re
from typing import Any

from library import content_screen
from library.asset_evidence import bind_evidence
from library.author_title import METHOD as AUTHOR_TITLE_METHOD, creator_agreement, reference_title
from library.bdnex import BDneXClient, family_lookup_for
from library.bdnex_protocol import FamilyLookup
from library.cover_confirmation import CoverSource, finalize, intake_cover_required, work_slug
from library.primitives import LibraryError, digest, now
from library.french_metadata import (
    BASE, clean_discovery_label, discover, page_id, parse_album_editions, parse_album_page, parse_album_series_url,
    parse_series_family, reference_url,
)
from library.french_source import ProviderPage, robots_allowed
from library.names import METHOD as NAME_METHOD
from library.postgres import StatementDeadline, StorageUnavailable
from library.work_identity import (
    IDENTITY_FIELDS, NUMBERED_SERIES_ALIASES, WORK_FIELDS, asset_assertions, evaluate_work, classify_work,
    informative, known_work_value, normalized, present, uses_candidate_concordance,
)

COMPETING_NUMBERED_SERIES = {'garry': frozenset({
    'garry sergent imperia 1re serie grand format', 'garry soleil', 'garry pacifique imperia', 'garry special',
})}
PRINTED_ISBN_METHOD = 'printed-isbn-bedetheque-v1'
CLASSIFICATION_FIELDS = ('family', 'genres', 'adult', 'recommended_age')


# These wrappers have same-number plain series in the retained catalogue.
REISSUE_WRAPPER = re.compile(r'\b(?:collection|integrale)\b')


def reissue_has_plain_album(candidate: dict[str, Any], candidates: list[dict[str, Any]],
                            label_series: set[str], title: str, text: str,
                            family_lookup: FamilyLookup | None) -> bool:
    from library.printed_model import words

    series, number = numbered_work(candidate)
    if candidate.get('source') != 'bedetheque' or not present(candidate.get('number')):
        return False
    without_wrapper, removed = REISSUE_WRAPPER.subn('', series)
    plain = ' '.join(without_wrapper.split())
    if removed != 1 or not plain or (label_series and label_series != {plain}):
        return False

    def agrees(album: dict[str, Any]) -> bool:
        if numbered_work(album) != (plain, number):
            return False
        # With no usable series label, require the original album's full subtitle.
        full_title = words(album.get('title') or '')
        return bool(label_series) or (full_title.startswith(title + ' ') and f' {full_title} ' in text)

    if any(row.get('source') == 'bedetheque' and agrees(row) for row in candidates):
        return True
    response = family_lookup(plain, number) if family_lookup is not None else None
    return response is not None and any(agrees(album) for album in response['albums'])


def printed_concordance(evidence: dict[str, Any], asset: dict[str, Any],
                        candidates: list[dict[str, Any]], *,
                        family_lookup: FamilyLookup | None = None) -> dict[str, Any]:
    """Opening-page title AND creator corroboration; no rear advertisements.

    OCR locates complete reference phrases. It cannot supply edition fields or
    silently resolve a structured identity contradiction.
    """
    from copy import deepcopy
    from library.printed_model import words
    printed = (asset.get('printed') or {})
    if printed.get('status') != 'ok' or printed.get('asset') != asset['sha256']:
        return evidence
    text = ' ' + words('\n'.join(p.get('text', '') for p in printed.get('pages', [])[:4])) + ' '
    label_series = {normalized(a['value'], 'series') for a in asset_assertions(evidence)
                    if a['field'] == 'series'}
    result = deepcopy(evidence)
    for candidate in candidates:
        title, author = words(candidate.get('title') or ''), words(candidate.get('author') or '')
        if len(title.split()) < 2 or not author or ' '+title+' ' not in text or ' '+author+' ' not in text:
            continue
        if reissue_has_plain_album(candidate, candidates, label_series, title, text, family_lookup):
            continue
        for field in ('title', 'series', 'number', 'integral'):
            if field == 'series' and candidate.get('field_provenance', {}).get('series', {}).get('file_series_alias'):
                continue  # The existing file series assertion was verified against this reference.
            if candidate.get(field) not in (None, ''):
                result['provenance'].setdefault(field, []).append({'value': candidate[field],
                    'scope': 'asset', 'source': 'printed:'+asset['sha256'],
                    'method': 'opening4-reference-title-and-creator-1',
                    'pages': [{k: p[k] for k in ('name', 'sha256', 'page') if k in p}
                              for p in printed.get('pages', [])[:4]]})
    return result


class FrenchSource:
    """Use the existing sequential cache and shared network budget."""
    def __init__(self, providers: Any):
        self.providers = providers

    def get(self, url: str, *, prefer_cache: bool = False) -> ProviderPage:
        cached_page = getattr(self.providers, 'cached_page', None)
        if prefer_cache and callable(cached_page):
            cached = cached_page(url)
            if cached['status'] == 'ok':
                return ProviderPage('ok', url, cached.get('body', ''), cached.get('retrieved_at', ''))
        policy = self.providers.get(BASE + '/robots.txt')
        if policy['status'] != 'ok' or 'user-agent:' not in policy.get('body', '').lower():
            return ProviderPage('unavailable', url, reason='Robots policy unavailable')
        if not robots_allowed(policy['body'], url):
            return ProviderPage('robots_disallowed', url, reason='Robots policy disallows reference')
        response = self.providers.get(url)
        return ProviderPage(response['status'], url, response.get('body', ''),
                            response.get('retrieved_at', ''), response.get('reason', ''))


def numbered_work(row: dict[str, Any]) -> tuple[str, str]:
    return normalized(row.get('series', ''), 'series'), normalized(row.get('number', ''), 'number')


def exact_bdnex_reference(evidence: dict[str, Any], candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    assertions = asset_assertions(evidence)
    series = {normalized(a['value'], 'series') for a in assertions
              if a['field'] == 'series' and informative(a['value'])}
    numbers = {normalized(a['value'], 'number') for a in assertions if a['field'] == 'number'}
    if len(series) != 1 or len(numbers) != 1:
        return [], None
    file_series, number = next(iter(series)), next(iter(numbers))
    allowed = {file_series, NUMBERED_SERIES_ALIASES.get(file_series, file_series)}
    numbered = {(row['url'], row['edition_ref']): row for row in candidates
                if row.get('source') == 'bedetheque'
                and row.get('provenance', {}).get('method') == 'bdnex-sitemap-1'
                and numbered_work(row)[1] == number}
    matches = [row for row in numbered.values() if numbered_work(row)[0] in allowed]
    if len(matches) != 1:
        return [], None
    row = matches[0]
    if numbered_work(row)[0] == file_series:
        return [row], None
    competing = COMPETING_NUMBERED_SERIES.get(file_series, frozenset())
    if any(numbered_work(other)[0] in competing for other in numbered.values()):
        return [], None
    return [row], file_series


def qualify_filename_titles(evidence: dict[str, Any], reference: dict[str, Any],
                            *, allow_bare_creator: bool = True) -> None:
    title = reference.get('title') or ''
    creators = {normalized(name) for field in ('writers', 'artists') for name in reference.get(field, [])}
    for entry in evidence['provenance'].get('title', []):
        if entry.get('method') != NAME_METHOD:
            continue
        hint = entry.get('title_suffix_hint')
        if hint:
            parts = {normalized(name) for name in re.split(r'[-,]', hint)}
            if (informative(title)
                    and normalized(entry['title_without_suffix'], 'title') == normalized(title, 'title')
                    and (normalized(hint) in creators or parts <= creators)):
                entry.update(value=entry['title_without_suffix'], raw_value=entry['value'],
                             creator_reference=reference['url'])
        elif (allow_bare_creator and normalized(entry['value']) in creators
                and normalized(entry['value'], 'title') != normalized(title, 'title')):
            entry.update(scope='discovery', creator_reference=reference['url'])


def bind_cover(rows: list[dict[str, Any]], selected: dict[str, Any]) -> None:
    """Only the checked canonical album owns its page cover, never edition cards."""
    canonical = rows[0]
    if (canonical.get('edition_ref') == selected.get('edition_ref')
            and canonical.get('provenance', {}).get('canonical_album_ref') == selected.get('edition_ref')
            and canonical.get('url') == selected.get('url') and canonical.get('cover_url')):
        canonical['cover_binding'] = {'album_id': selected['edition_ref'], 'album_url': selected['url'],
                                      'cover_url': canonical['cover_url']}
    canonical['candidate_lineage'] = selected.get('candidate_lineage', {
        key: selected.get(key) for key in ('source', 'edition_ref', 'url', 'provenance')})


def enrich_author_title(asset: dict[str, Any], evidence: dict[str, Any], providers: Any,
                        client: BDneXClient, titles: dict[str, dict[str, list[str]]],
                        cover_source: CoverSource | None, *, marked_creator: bool = False,
                        origins: dict[str, dict[str, Any]] | None = None) -> None:
    """Resolve title hypotheses through one canonical album page."""
    proof: dict[str, Any] = {'method': AUTHOR_TITLE_METHOD, 'queries': list(titles),
                             'query_sources': {title: list(sources) for title, sources in titles.items()}}
    evidence = {**evidence, 'author_title': proof}
    result: dict[str, Any] = {
        'status': 'review', 'work': {}, 'field_conflicts': {}, 'provenance': [], 'candidates': [],
        'concordant_candidates': [], 'evidence': evidence, 'attempts': [], 'exact_page_attempts': [],
        'updated_at': now(),
    }

    def review(code: str, reason: str) -> None:
        result.update(reason_code='author_title_' + code, reason=reason)
        save_work_result(asset, result)

    authors: dict[str, dict[str, list[str]]] = {}
    inputs: list[dict[str, Any]] = []
    for title, sources in titles.items():
        key = normalized(title, 'title')
        path = re.sub(r'[/\\\x00-\x1f\x7f]', ' ', title)[:200].strip() + '.cbz'
        inputs.append({'path': path, 'embedded': {}})
        authors[key] = sources
    response = client.match(asset['sha256'], inputs, retry_prefix=False)
    if response['status'] != 'ok':
        providers.events.append({**response, 'retrieved_at': now()})
        return review('bdnex_unavailable', 'BDneX title lookup unavailable')
    candidates = {row['url']: row for row in response['candidates']}
    result['candidates'] = list(candidates.values())
    content_screen.check_catalogue(asset, origins or {}, result['candidates'])
    exact = [row for row in candidates.values() if reference_title(row) in authors]
    if not exact:
        if not candidates:
            return review('no_candidate', 'BDneX returned no title candidate')
        return review('no_title_match', 'No BDneX candidate has the same title')
    if len(exact) != 1:
        return review('several_candidates', 'Several BDneX candidates have matching titles')

    selected = exact[0]
    page = FrenchSource(providers).get(selected['url'])
    attempt = {'edition_ref': selected['edition_ref'], 'status': page.status}
    result['exact_page_attempts'].append(attempt)
    result['attempts'].append({'url': selected['url'], 'status': page.status, 'reason': page.reason})
    if page.status != 'ok':
        return review('page_unavailable', 'Bedetheque album page unavailable')
    try:
        editions = [edition.to_match_candidate() for edition in
                    parse_album_editions(page.body, selected['url'], page.retrieved_at)]
    except LibraryError:
        attempt['status'] = 'unexpected_response'
        return review('page_unexpected_response', 'Bedetheque album page could not be parsed')
    content_screen.check_catalogue(asset, origins or {}, editions)
    canonical = editions[0]
    if canonical['provenance'].get('canonical_album_ref') != selected['edition_ref']:
        attempt['status'] = 'reference_mismatch'
        return review('page_reference_mismatch', 'Bedetheque page identifies a different album')
    title = reference_title(canonical)
    if title != reference_title(selected):
        attempt['status'] = 'title_mismatch'
        return review('page_title_mismatch', 'Bedetheque page title differs from the BDneX title')

    attempt['status'] = 'parsed'
    bind_cover(editions, selected)
    label_authors = authors[title].get('label', [])
    if marked_creator and not label_authors:
        # An alternative title query still needs to agree with the explicit label creator.
        label_authors = next(sources['label'] for sources in titles.values() if 'label' in sources)
    printed_authors = authors[title].get('printed', [])
    creator_source = 'label' if label_authors else 'printed'
    proof.update(normalized_title=title, label_authors=label_authors, printed_authors=printed_authors,
                 edition_ref=selected['edition_ref'], creator_source=creator_source,
                 creator=creator_agreement(label_authors or printed_authors, canonical),
                 writers=canonical.get('writers', []), artists=canonical.get('artists', []))
    result['candidates'] = [row for row in candidates.values() if row is not selected] + editions
    work: dict[str, Any] = {}
    for field in WORK_FIELDS:
        claims = [row for row in editions if known_work_value(field, row.get(field))]
        values = {normalized(row[field], field) for row in claims}
        if len(values) > 1:
            result['field_conflicts'][field] = [
                {'value': row[field], 'url': row['url'], 'source': row['source']} for row in claims]
        elif values and len(claims) == len(editions):
            work[field] = canonical[field]
    provenance = [{key: row[key] for key in ('source', 'edition_ref', 'url', 'retrieved_at', 'field_provenance')}
                  for row in editions]
    if not canonical.get('title') and all(reference_title(row) == title for row in editions):
        work['title'] = canonical['series']
        provenance[0]['field_provenance'] = {**canonical['field_provenance'],
                                             'title': canonical['field_provenance']['series']}
    result.update(status='identified', reason=f'Exact title, {creator_source} creator and cover agree', work=work,
                  identification_method=AUTHOR_TITLE_METHOD, concordant_candidates=[canonical],
                  provenance=[{**entry, 'method': AUTHOR_TITLE_METHOD} for entry in provenance])
    save_work_result(asset, result, providers, cover_source, album_pages={canonical['url']: page})


def enrich_work(state: dict[str, Any], key: str, providers: Any,
                extra: list[dict[str, Any]] | None = None, *, discovery: bool = True,
                hydrate: bool = False, exact_page_attempts: list[dict[str, str]] | None = None,
                bdnex_decision: dict[str, Any] | None = None,
                cover_source: CoverSource | None = None, fallback_queries: list[str] | None = None) -> None:
    asset = state['assets'][key]
    evidence = bind_evidence(state, key)
    lookup = family_lookup_for(providers)
    family_lookup = cache(lookup) if lookup is not None else None
    prior = asset['work_result'] if fallback_queries is not None else {}
    attempts = list(prior.get('attempts', []))
    queries: list[str] = []
    if fallback_queries is None:
        # Structured fields are preferred. Unstructured labels only locate references.
        for field in ('series', 'title'):
            values = evidence.get('provenance', {}).get(field, [])
            queries.extend(clean_discovery_label(str(value['value']))[0] for value in values)
        # Labels without qualified structured identity cannot establish concordance.
        # Avoid spending public requests until there is a usable anchor.
        queries = list(dict.fromkeys(filter(None, queries)))[:2]
        if not queries and (asset.get('printed') or {}).get('status') == 'ok':
            from library.file_evidence import discovery_lines

            labels = (clean_discovery_label(label)[0] for label in evidence['labels'] + evidence['discovery_queries'])
            queries = discovery_lines(asset) or list(dict.fromkeys(filter(None, labels)))[:2]
    else:
        tried = {attempt.get('query') for attempt in attempts}
        queries = [line for line in fallback_queries if line not in tried]
        if not queries:
            return
    # The complete reference list is identical within a cycle for the same query.
    discovery_cache = getattr(providers, '_french_discovery', None)
    if discovery_cache is None:
        discovery_cache = {}
        providers._french_discovery = discovery_cache
    candidates: list[dict[str, Any]] = list(prior.get('candidates', []))
    event_start = len(getattr(providers, 'events', []))
    if exact_page_attempts is None:
        exact_page_attempts = list(prior.get('exact_page_attempts', []))
    source = FrenchSource(providers)
    album_pages: dict[str, ProviderPage] = {}
    truncated = prior.get('evidence', {}).get('discovery_truncated', False)
    # Local index rows carry identity only. Enrich the concordant exact pages
    # before returning, without another series search. An outage leaves fields
    # unknown and records the existing provider retry event.
    candidates.extend(extra or [])
    origins = content_screen.linked_origins(state, key)
    content_screen.check_catalogue(asset, origins, candidates)
    if hydrate:
        printed_evidence = printed_concordance(evidence, asset, candidates, family_lookup=family_lookup)
        local_result = evaluate_work(printed_evidence, candidates, family_lookup=family_lookup)
        early_reference = local_result['status'] == 'no_match'
        matching: list[dict[str, Any]] = []
        file_series_alias = None
        if early_reference:
            matching, file_series_alias = exact_bdnex_reference(evidence, candidates)
        elif local_result['status'] == 'identified':
            matching = local_result['concordant_candidates'][:3]
        for row in matching:
            response = source.get(row['url'])
            attempts.append({'url': row['url'], 'status': response.status, 'reason': response.reason})
            page_attempt = {'edition_ref': row['edition_ref'], 'status': response.status}
            exact_page_attempts.append(page_attempt)
            if response.status != 'ok':
                continue
            try:
                page_candidates = [item.to_match_candidate() for item in
                                   parse_album_editions(response.body, row['url'], response.retrieved_at)]
            except LibraryError:
                if not early_reference:
                    raise
                attempts[-1]['status'] = 'unexpected_response'
                page_attempt['status'] = 'unexpected_response'
                continue
            content_screen.check_catalogue(asset, origins, page_candidates)
            page_attempt['status'] = 'parsed'
            canonical = page_candidates[0]
            from library.candidate_concordance import words as candidate_words
            if uses_candidate_concordance(local_result) and (
                    canonical.get('edition_ref') != row.get('edition_ref')
                    or numbered_work(canonical)[1] != numbered_work(row)[1]
                    or candidate_words(canonical.get('series')) != candidate_words(row.get('series'))
                    or re.findall(r'\d+', str(canonical.get('series'))) != re.findall(r'\d+', str(row.get('series')))):
                page_attempt['status'] = 'reference_mismatch'
                continue
            bind_cover(page_candidates, row)
            if early_reference:
                reference_series, reference_number = numbered_work(row)
                canonical_series, canonical_number = numbered_work(canonical)
                page_matches_file_series = canonical_series == file_series_alias
                if (canonical['edition_ref'] != row['edition_ref'] or canonical_number != reference_number
                        or (canonical_series != reference_series and not page_matches_file_series)
                        or (file_series_alias and canonical['provenance'].get('canonical_album_ref') != row['edition_ref'])):
                    page_attempt['status'] = 'reference_mismatch'
                    continue
                if file_series_alias and not page_matches_file_series:
                    for candidate in page_candidates:
                        candidate['field_provenance']['series'] = {
                            **candidate['field_provenance']['series'], 'file_series_alias': file_series_alias,
                        }
                else:
                    qualify_filename_titles(evidence, canonical)
            album_pages[canonical['url']] = response
            candidates.extend(page_candidates)
    for query in queries if discovery else []:
        try:
            if query not in discovery_cache:
                discovery_cache[query] = discover(source, query)
            found = discovery_cache[query]
            attempts.append({'query': query, 'status': found.status, 'reason': found.reason,
                             'truncated': found.truncated, 'retrieved_at': now()})
            rows = [row.to_match_candidate() for row in found.candidates]
            content_screen.check_catalogue(asset, origins, rows)
            printed_evidence = printed_concordance(evidence, asset, rows, family_lookup=family_lookup)
            preliminary = evaluate_work(printed_evidence, rows, family_lookup=family_lookup)
            matching = preliminary.get('concordant_candidates', [])
            # Series listings omit creators. OCR may select complete title
            # phrases for bounded page retrieval; final title+creator proof below
            # is still mandatory before identification.
            if not matching and (asset.get('printed') or {}).get('asset') == key:
                from library.printed_model import words
                text = ' '+words('\n'.join(p.get('text', '') for p in asset['printed'].get('pages', [])[:4]))+' '
                matching = [row for row in rows if len(words(row.get('title') or '').split()) >= 2
                            and ' '+words(row['title'])+' ' in text]
            if len(matching) > 3:
                truncated = True
                continue
            for row in matching:
                response = source.get(row['url'])
                if response.status != 'ok':
                    truncated = True
                    attempts.append({'url': row['url'], 'status': response.status, 'reason': response.reason})
                    continue
                editions = parse_album_editions(response.body, row['url'], response.retrieved_at)
                page_rows = [item.to_match_candidate() for item in editions]
                content_screen.check_catalogue(asset, origins, page_rows)
                bind_cover(page_rows, row)
                album_pages[page_rows[0]['url']] = response
                candidates.extend(page_rows)
            truncated = truncated or found.truncated
        except LibraryError as exc:
            attempts.append({'status': 'unexpected_response', 'reason': str(exc)})
            truncated = True
    candidates = list({(row.get('source'), row.get('edition_ref')): row for row in candidates}.values())
    content_screen.check_catalogue(asset, origins, candidates)
    if prior and candidates == prior.get('candidates', []):
        prior['attempts'] = attempts
        return
    evidence = printed_concordance(evidence, asset, candidates, family_lookup=family_lookup)
    evidence['discovery_truncated'] = truncated
    result = evaluate_work(evidence, candidates, family_lookup=family_lookup)
    result['attempts'] = attempts
    result['exact_page_attempts'] = exact_page_attempts
    result['evidence'] = evidence
    if bdnex_decision is None:
        bdnex_decision = prior.get('bdnex_decision')
    if bdnex_decision is not None:
        result['bdnex_decision'] = bdnex_decision
    result['updated_at'] = now()
    if not candidates and not evidence.get('identity_conflicts'):
        statuses = {a['status'] for a in attempts}
        result['source_status'] = ('unavailable' if statuses - {'ok', 'no_candidate'} else 'no_candidate')
    if any(event.get('reason') == 'Request budget exhausted'
           for event in getattr(providers, 'events', [])[event_start:]):
        result['source_status'] = 'budget_exhausted'
    save_work_result(asset, result, providers, cover_source, album_pages=album_pages)


def _isbn_series_labels(candidate: dict[str, Any], assertions: list[dict[str, Any]]) -> set[str]:
    series = str(candidate.get('series') or '')
    names = {normalized(series, 'series')}
    suffix = re.fullmatch(r'(.+?)\s+\(([^()]+)\)', series)
    number = candidate.get('number')
    if suffix is None or not present(number) or not any(
            row['field'] == 'number' and normalized(row['value'], 'number') == normalized(number, 'number')
            for row in assertions):
        return names
    credits = {normalized(name) for field in ('writers', 'artists', 'inkers', 'colorists')
               for name in (candidate.get(field) or []) if informative(name)}
    aliases = credits | {name.split()[-1] for name in credits}
    suffix_names = {normalized(name) for name in re.split(r'[/,&;]|\s+et\s+', suffix[2])}
    if suffix_names <= aliases:
        names.add(normalized(suffix[1], 'series'))
    return names


def _isbn_creator_series(label: dict[str, Any], candidate: dict[str, Any],
                         assertions: list[dict[str, Any]]) -> bool:
    source = label.get('source', '')
    prefix, _, series = str(label['value']).partition(' - ')
    if (not source.startswith('origin:') or label.get('method') != NAME_METHOD
            or not informative(series) or normalized(series, 'series') != normalized(candidate.get('series'), 'series')
            or not present(candidate.get('number')) or not any(
                row['field'] == 'number' and row.get('source') == source
                and normalized(row['value'], 'number') == normalized(candidate['number'], 'number')
                for row in assertions)):
        return False
    creator = normalized(prefix)
    return len(creator.split()) >= 2 and any(
        creator == normalized(name) for field in ('writers', 'artists') for name in (candidate.get(field) or []))


def enrich_printed_isbn_album(state: dict[str, Any], key: str, isbn: str,
                              candidate: dict[str, Any], providers: Any) -> bool:
    """Apply the cached ISBN fallback after the existing album decisions."""
    asset = state['assets'][key]
    content_screen.check_catalogue(asset, content_screen.linked_origins(state, key), [candidate])
    result = asset['work_result']
    result['candidates'] = list({(row['source'], row['edition_ref']): row
                                 for row in [*result['candidates'], candidate]}.values())
    evidence = bind_evidence(state, key)
    number = candidate.get('number')
    assertions = asset_assertions(evidence)
    series_labels = _isbn_series_labels(candidate, assertions)
    title = candidate.get('title')
    if (result['evidence'].get('identity_conflicts') or evidence.get('identity_conflicts')
            or set(IDENTITY_FIELDS).intersection(result.get('field_conflicts', {}))
            or any(normalized(label['value'], 'series') not in series_labels
                   and not _isbn_creator_series(label, candidate, assertions)
                   for label in assertions if label['field'] == 'series' and informative(label['value']))
            or (present(number) and any(normalized(label['value'], 'number') != normalized(number, 'number')
                                        for label in assertions if label['field'] == 'number'))
            or (informative(title) and any(
                normalized(title, 'title') not in {normalized(label['value'], 'title'),
                                                   normalized(label.get('title_without_suffix') or '', 'title')}
                for label in assertions if label['field'] == 'title'))):
        result.update(status='review', reason='Printed ISBN album contradicts asset labels',
                      reason_code='printed_isbn_label_conflict', work={}, concordant_candidates=[], provenance=[])
        return False
    result['evidence']['printed_isbn_bedetheque'] = {
        'method': PRINTED_ISBN_METHOD, 'isbn': isbn, 'url': candidate['url'],
        'edition_ref': candidate['edition_ref'],
    }
    work = {field: candidate[field] for field in WORK_FIELDS
            if known_work_value(field, candidate.get(field))}
    provenance = {name: candidate[name] for name in ('source', 'upstream', 'work_ref', 'edition_ref',
                  'url', 'retrieved_at', 'field_provenance')}
    result.update(status='identified', reason='Printed ISBN matches one cached Bedetheque album',
                  reason_code='printed_isbn_match', identification_method=PRINTED_ISBN_METHOD, work=work,
                  field_conflicts={}, concordant_candidates=[candidate],
                  provenance=[{**provenance, 'method': PRINTED_ISBN_METHOD}])
    result.pop('source_status', None)
    save_work_result(asset, result, providers)
    return True


def series_family_album(asset: dict[str, Any], result: dict[str, Any]) -> str | None:
    """Find an accepted album reference when no family has been asserted."""
    work = result.get('work')
    rows = result.get('concordant_candidates', [])
    classification = result.get('classification', {})
    if (result.get('status') != 'identified' or work is None or present(work.get('family'))
            or 'family' in asset.get('overrides', {}) or classification.get('family')
            or 'family' in result.get('field_conflicts', {})
            or 'family' in classification.get('field_conflicts', {})
            or any(present(row.get('family')) for row in rows)):
        return None
    return next(accepted_bedetheque_albums(result), None)


def accepted_bedetheque_albums(result: dict[str, Any]) -> Iterator[str]:
    for rows in (result.get('concordant_candidates') or [], result.get('provenance') or []):
        found = False
        for row in rows:
            if not isinstance(row, dict) or row.get('source') != 'bedetheque' or not isinstance(row.get('url'), str):
                continue
            url = work_slug(row) if row.get('edition_record') else row['url']
            try:
                if url and page_id(url, 'album'):
                    found = True
                    yield reference_url(url)
            except (LibraryError, ValueError):
                continue
        if found:
            return


def album_matches(selected: dict[str, Any], canonical: dict[str, Any]) -> bool:
    series, number = (normalized(selected.get(field) or '', field) for field in ('series', 'number'))
    page_series = normalized(canonical.get('series') or '', 'series')
    title = reference_title(selected)
    standalone_heading = not (series or number) and page_series == title
    return (canonical['provenance'].get('canonical_album_ref') == selected['edition_ref']
            and (page_series == series or standalone_heading)
            and normalized(canonical.get('number') or '', 'number') == number
            and (not informative(selected.get('title')) or reference_title(canonical) == title)
            and (not present(selected.get('integral')) or not present(canonical.get('integral'))
                 or selected['integral'] == canonical['integral']))


def rejected_album_page(result: dict[str, Any], url: str, body: str) -> bool:
    attempts = [attempt for attempt in result.get('attempts', [])
                if attempt.get('url') == url and attempt.get('status') == 'album_identity_mismatch']
    if not attempts:
        return False
    if any(attempt.get('page_digest') == digest(body) for attempt in attempts):
        return True
    selected = result['concordant_candidates'][0]
    try:
        canonical = parse_album_page(body, url, '').to_match_candidate()
    except LibraryError:
        return True
    return not album_matches(selected, canonical)


def enrich_series_page(asset: dict[str, Any], result: dict[str, Any],
                       providers: Any, *, album_pages: dict[str, ProviderPage] | None = None) -> dict[str, Any] | None:
    album_url = series_family_album(asset, result)
    if not album_url or not callable(getattr(providers, 'get', None)):
        return None
    source = FrenchSource(providers)
    album = (album_pages or {}).get(album_url) or source.get(album_url)
    if album.status != 'ok' or rejected_album_page(result, album_url, album.body):
        return None
    if not (series_url := parse_album_series_url(album.body)):
        return None
    series = source.get(series_url)
    if series.status != 'ok' or not (family := parse_series_family(series.body)):
        return None
    return {'field': 'family', 'value': family, 'source': 'bedetheque',
            'url': series_url, 'retrieved_at': series.retrieved_at}


def refresh_series_metadata(asset: dict[str, Any], result: dict[str, Any], providers: Any) -> None:
    if assertion := enrich_series_page(asset, result, providers):
        family = classify_work(result['work'], [assertion])
        result['work']['family'] = family['family']
        classification = result.setdefault('classification', {})
        classification['family'] = family['family']
        classification.setdefault('provenance', []).extend(family['provenance'])


def enrich_accepted_album(asset: dict[str, Any], result: dict[str, Any], providers: Any,
                          origins: dict[str, dict[str, Any]]) -> tuple[ProviderPage, dict[str, Any]]:
    """Use an exact album for metadata after the identity and cover checks."""
    selected = result['concordant_candidates'][0]
    url = reference_url(selected['url'])
    try:
        page = FrenchSource(providers).get(url, prefer_cache=True)
    except LibraryError as exc:
        storage_busy = (isinstance(exc, (StatementDeadline, StorageUnavailable))
                        and exc.reason in ('operation_timeout', 'storage_busy'))
        if not storage_busy and str(exc) != 'processing_lock_busy':
            raise
        page = ProviderPage('unavailable', url, reason='Album read unavailable')
    status = page.status
    editions: list[dict[str, Any]] = []
    if status == 'ok':
        try:
            editions = [edition.to_match_candidate() for edition in parse_album_editions(page.body, url, page.retrieved_at)]
        except LibraryError:
            status = 'unexpected_response'
        else:
            status = 'parsed' if album_matches(selected, editions[0]) else 'album_identity_mismatch'
    attempt = {'url': url, 'status': status, 'reason': page.reason}
    if status == 'album_identity_mismatch':
        attempt['page_digest'] = digest(page.body)
    result['attempts'].append(attempt)
    result['exact_page_attempts'].append({'edition_ref': selected['edition_ref'], 'status': status})
    if status != 'parsed':
        return ProviderPage(status, url), {}

    content_screen.check_catalogue(asset, origins, editions)
    work = result['work']
    conflicts = result['field_conflicts']
    for field in WORK_FIELDS:
        if field in IDENTITY_FIELDS or field in CLASSIFICATION_FIELDS or field in conflicts:
            continue
        claims = [row for row in editions if known_work_value(field, row.get(field))]
        values = {normalized(row[field], field) for row in claims}
        if known_work_value(field, work.get(field)):
            values.add(normalized(work[field], field))
        if len(values) > 1:
            work.pop(field, None)
            conflicts[field] = [{'value': row[field], 'url': row['url'], 'source': row['source']}
                                for row in [selected, *claims] if known_work_value(field, row.get(field))]
        elif len(claims) == len(editions):
            work[field] = editions[0][field]
    result['provenance'].extend({key: row[key] for key in ('source', 'edition_ref', 'url', 'retrieved_at',
                                'field_provenance')} for row in editions)
    return page, editions[0]


def save_work_result(asset: dict[str, Any], result: dict[str, Any], providers: Any = None,
                     cover_source: CoverSource | None = None, *,
                     album_pages: dict[str, ProviderPage] | None = None,
                     album_origins: dict[str, dict[str, Any]] | None = None) -> None:
    if result.get('identification_method') != PRINTED_ISBN_METHOD:
        finalize(asset, result, providers, cover_source)
    if result.get('identification_method') == AUTHOR_TITLE_METHOD:
        evidence = result['evidence']
        proof = evidence['author_title']
        creator = proof['creator']
        source = proof.get('creator_source', 'label')
        cover_pass = evidence['cover_confirmation']['result'] == 'pass'
        if creator != 'agree' or not cover_pass:
            if creator == 'agree':
                code, reason = 'creator_only', f'{source.capitalize()} creator agrees. Cover confirmation did not pass.'
            elif cover_pass:
                code, reason = 'cover_only', f'Cover agrees. No {source} creator matches the page credits.'
            elif creator == 'conflict':
                code, reason = 'creator_conflict', f'{source.capitalize()} creator conflicts with the page credits.'
            else:
                code, reason = 'creator_unavailable', 'Bedetheque page has no usable creator credits.'
            result.update(status='review', reason=reason, reason_code='author_title_' + code,
                          work={}, provenance=[], concordant_candidates=[])
            result.pop('identification_method')
    previous = asset.get('work_result', {})
    prior_receipt = previous.get('evidence', {}).get('cover_confirmation')
    if (result['status'] != 'identified' and prior_receipt
            and prior_receipt.get('result') == 'review'
            and 'cover_confirmation' not in result.get('evidence', {})):
        if 'author_title' not in result.get('evidence', {}):
            result.update(status='review', reason=previous['reason'],
                          reason_code=previous.get('reason_code', 'cover_confirmation_unavailable'), work={})
        result.setdefault('evidence', {})['cover_confirmation'] = prior_receipt
        result['candidates'] = list({(row.get('source'), row.get('edition_ref')): row
            for row in [*previous.get('candidates', []), *result.get('candidates', [])]}.values())
    if result['status'] == 'identified':
        rows = result['concordant_candidates']
        album: dict[str, Any] = {}
        if album_origins is not None and callable(getattr(providers, 'get', None)):
            events = getattr(providers, 'events', [])
            event_start = len(events)
            page, album = enrich_accepted_album(asset, result, providers, album_origins)
            # The album is optional. Family lookup below still participates in recovery.
            del events[event_start:]
            album_pages = {page.url: page}
            if album:
                rows = [*rows, album]
        assertions = []
        for row in rows:
            for field in CLASSIFICATION_FIELDS:
                if row.get(field) is not None:
                    assertions.append({'field': field, 'value': row[field], 'source': row['source'],
                        'url': row['url'], 'retrieved_at': row.get('retrieved_at') or row.get('provenance', {}).get('retrieved_at')})
        if not present(album.get('family')):
            if assertion := enrich_series_page(asset, result, providers, album_pages=album_pages):
                assertions.append(assertion)
        classification = classify_work(result['work'], assertions)
        result['classification'] = classification
        result['work'].update({k: classification[k] for k in CLASSIFICATION_FIELDS})
        result['field_conflicts'].update(classification['field_conflicts'])
    asset['work_result'] = result


def apply_bdnex_decision(state: dict[str, Any], key: str, providers: Any,
                        response: dict[str, Any], *, cover_source: CoverSource | None = None) -> bool:
    decision = response.get('decision', {})
    decision_status = decision.get('status')
    asset = state['assets'][key]
    evidence = bind_evidence(state, key)
    candidates = response.get('candidates', [])
    origins = content_screen.linked_origins(state, key)
    content_screen.check_catalogue(asset, origins, candidates)
    concordant = evaluate_work(evidence, candidates, family_lookup=family_lookup_for(providers))
    receipt = concordant['candidate_concordance']
    r3 = uses_candidate_concordance(concordant)
    asset_labels = any(a.get('scope') == 'asset' for a in evidence.get('provenance', {}).get('labels', []))
    # Preserve the separate service proposal path when R3 has no asset labels to check.
    if receipt['mode'] != 'none' or (asset_labels and any(c.get('source') == 'bedetheque' for c in candidates)):
        concordant.update(evidence=evidence, attempts=[], exact_page_attempts=[], updated_at=now(),
                          bdnex_decision=decision)
        if concordant['status'] == 'no_match':
            save_work_result(asset, concordant, providers, cover_source)
            return False  # Keep discovery available; never revive a rejected service proposal.
        if concordant['status'] == 'identified' and (not r3 or receipt['needs_cover'] or intake_cover_required(concordant)):
            enrich_work(state, key, providers, candidates, discovery=False, hydrate=True,
                        bdnex_decision=decision, cover_source=cover_source)
        else:
            save_work_result(asset, concordant, providers, cover_source,
                             album_origins=origins if concordant['status'] == 'identified' else None)
        return True
    if decision_status not in ('selected', 'proposed', 'review') or decision.get('reason') == 'insufficient':
        return False
    result: dict[str, Any] = {
        'status': 'review', 'reason': 'BDneX found no decisive reference', 'work': {},
        'field_conflicts': {}, 'provenance': [], 'candidates': candidates, 'concordant_candidates': [],
        'evidence': evidence, 'attempts': [], 'exact_page_attempts': [], 'updated_at': now(),
        'bdnex_decision': decision, 'candidate_concordance': receipt,
    }
    album_pages: dict[str, ProviderPage] = {}
    if decision_status in ('selected', 'proposed'):
        selected = next(row for row in candidates if row['edition_ref'] == decision['edition_ref'])
        previous = asset.get('work_result', {})
        retained = previous.get('concordant_candidates', []) if previous.get('bdnex_decision') == decision else []
        row = retained[0] if retained else selected
        page = FrenchSource(providers).get(selected['url'])
        status = page.status
        if status == 'ok':
            try:
                editions = [edition.to_match_candidate() for edition in
                            parse_album_editions(page.body, selected['url'], page.retrieved_at)]
                content_screen.check_catalogue(asset, origins, editions)
                canonical = editions[0]
            except LibraryError:
                status = 'unexpected_response'
            else:
                if canonical['provenance'].get('canonical_album_ref') != selected['edition_ref']:
                    status = 'reference_mismatch'
                else:
                    status = 'parsed'
                    album_pages[canonical['url']] = page
                    bind_cover(editions, selected)
                    qualify_filename_titles(evidence, canonical, allow_bare_creator=False)
                    row = dict(selected)
                    row.pop('cover_binding', None)
                    if 'cover_binding' in canonical:
                        row['cover_binding'] = canonical['cover_binding']
                    row['candidate_lineage'] = canonical['candidate_lineage']
                    # Keep source identity contradictions visible to the finalizer.
                    row['canonical_identity'] = {field: canonical.get(field) for field in WORK_FIELDS}
                    for field in WORK_FIELDS:
                        value = canonical.get(field)
                        if present(value) and all(
                            normalized(edition.get(field), field) == normalized(value, field)
                            for edition in editions
                        ):
                            if not present(selected.get(field)) or normalized(selected[field], field) == normalized(value, field):
                                row[field] = value
                                field_source = canonical.get('field_provenance', {}).get(field)
                                if field_source:
                                    row.setdefault('field_provenance', {})[field] = field_source
        result['attempts'] = [{'url': selected['url'], 'status': status, 'reason': page.reason}]
        result['exact_page_attempts'] = [{'edition_ref': selected['edition_ref'], 'status': status}]
        if status != 'parsed':
            # A retained pre-guard page is not current authority after a failed fetch.
            row.pop('cover_binding', None)
        result.update(
            status='identified', reason=f'BDneX {decision_status} one reference', concordant_candidates=[row],
            work={field: row[field] for field in WORK_FIELDS if known_work_value(field, row.get(field))},
            provenance=[{'source': selected['source'], 'edition_ref': selected['edition_ref'],
                         'url': selected['url'], 'score': selected['score'],
                         'decision': decision['reason'], **selected.get('provenance', {})}],
        )
    save_work_result(asset, result, providers, cover_source, album_pages=album_pages)
    return True

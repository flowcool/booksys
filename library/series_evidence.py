"""Decision 18. Page and catalogue prove series. Only A, B or C can prove volume."""
from __future__ import annotations

import os
from pathlib import PurePosixPath
import re
from typing import Any

from library.bibliographic import equivalent_isbn
from library.catalog import Catalog
from library.file_evidence import catalogue_text, clean, opening_readings, qualified_opening_readings
from library.french_metadata import clean_discovery_label
from library.names import parse_name
from library.primitives import LibraryError
from library.series_catalogue import query, volume
from library.telegram_paths import ADULT_SCOPES, ARCHIVE_PREFIX, SCOPES
from library.work_identity import classify_work, informative, normalized

METHOD = 'printed-series-volume-abc-v1'
STATUS = 'series_identified'
GENERIC_SERIES = {'bd', 'comics', 'manga', 'roman graphique', 'shonen', 'seinen', 'albums',
                  'jeunesse', 'bande dessinee', 'bandes dessinees', 'collection', 'bd cul'}
IMPRINT_WORDS = {'les', 'editions', 'edition', 'editeur', 'chez', 'publishing', 'inc',
                 'comics', 'manga', 'bd', 'en', 'de', 'du', 'des', 'le', 'la', 'et', 'the'}


def title_key(value: Any) -> str:
    return str(normalized(clean(value), 'series'))


def imprint(value: str) -> set[str]:
    return set(title_key(value).split()) - IMPRINT_WORDS


def series_name(value: Any) -> bool:
    key = title_key(value)
    return sum(c.isalpha() for c in key) >= 3 and key not in GENERIC_SERIES and informative(value)


def readings(asset: dict[str, Any]) -> list[dict[str, Any]]:
    return [page for page in opening_readings(asset)
            if (page['fields'].get('confidence') or 0) >= .48]


def _series_queries(asset: dict[str, Any], originals: list[str]) -> dict[str, list[str]]:
    queries: dict[str, list[str]] = {}
    display: dict[str, str] = {}

    def add(line: str, source: str, limit: int) -> None:
        key = title_key(line)
        if key and (key in display or len(display) < limit):
            sources = queries.setdefault(display.setdefault(key, line), [])
            if source not in sources:
                sources.append(source)

    pages = qualified_opening_readings(asset)
    for page in pages:
        for field in ('series', 'title'):
            add(catalogue_text(page['fields'].get(field)), 'printed', 2)
    for original in originals:
        parsed = parse_name(original)
        for field in ('series', 'title'):
            if value := parsed.get(field):
                add(catalogue_text(clean_discovery_label(value)[0]), 'label', 3)
        if not parsed:
            stem = re.sub(r'\.(?:pdf|cbr|cbz)$', '', original, flags=re.I).strip()
            label, _, _ = clean_discovery_label(stem)
            if label != stem:
                add(catalogue_text(label), 'label', 3)
    for page in pages:
        fields = page['fields']
        series = catalogue_text(fields.get('series'))
        number = volume(fields.get('volume_number'))
        if series and number:
            add(catalogue_text(f'{series} Tome {number}'), 'printed', 4)
    return queries


def visible_codes(asset: dict[str, Any]) -> set[str]:
    codes = {code for page in readings(asset) for value in (page['fields'].get('isbn_visible') or [])
             if (code := equivalent_isbn(value))}
    barcode = asset.get('barcode', {})
    if barcode.get('asset_sha256') == asset['sha256']:
        codes.update(code for hit in barcode.get('codes', [])
                     if (code := equivalent_isbn(hit.get('ean', ''))))
    return codes


def _isbn_records(providers: Any, codes: set[str], *, google: bool) -> list[dict[str, Any]]:
    rows = []
    for code in sorted(codes)[:3]:
        rows.extend(query(providers, 'bnf', [], exact=code))
        if google:
            rows.extend(query(providers, 'googlebooks', [], exact=code))
    return rows


def isbn_conflict(rows: list[dict[str, Any]], codes: set[str]) -> bool:
    if len(codes) < 2:
        return False
    works: dict[str, set[tuple[str, str, str]]] = {
        code: {(title_key(row['series'] or row['title']), row['edition_number'], title_key(row['title']))
                     for row in rows if code in row['isbns'] and (row['series'] or row['title'])}
             for code in codes}
    known = set().union(*works.values())
    if sum(bool(work) for work in works.values()) < 2:
        return False
    return (len({series for series, _, _ in known}) > 1
            or len({number for _, number, _ in known if number}) > 1
            or len({title for _, number, title in known if not number and title}) > 1)


def _adult_source(telegram: dict[str, Any], path: str, name: str) -> bool:
    if 'channel' in telegram:
        return any((telegram['channel'], telegram.get('topic')) == SCOPES[scope] for scope in ADULT_SCOPES)
    stem = PurePosixPath(name).stem
    for scope in ADULT_SCOPES:
        if path.startswith(ARCHIVE_PREFIX + scope + '/'):
            return True
        handle = re.escape(scope).replace('_', '[_ ]')
        if re.search(rf'(?:@{handle}|\[\s*@{handle}\s*\]|\(\s*@{handle}\s*\))\s*$', stem, re.I):
            return True
    return False


def original_context(state: dict[str, Any], key: str) -> tuple[list[str], str, set[str]]:
    asset = state['assets'][key]
    names = []
    families = set()
    adult = False
    for oid in asset.get('origins', []):
        origin = state['origins'][oid]
        path = str(origin.get('path', ''))
        telegram = origin.get('telegram', {})
        name = telegram.get('original_name') or origin.get('member') or path
        if name:
            names.append(PurePosixPath(name).name)
        if _adult_source(telegram, path, str(name)):
            adult = True
        if family := origin.get('family'):
            if family in ('BD', 'Manga', 'Comics'):
                families.add(family)
    for hint in asset.get('captured_hints', {}).values():
        if not isinstance(hint, dict):
            continue
        page = hint.get('page', {})
        details = page.get('details', {}) if isinstance(page, dict) else {}
        category = title_key(details.get('Catégorie')) if isinstance(details, dict) else ''
        if category in {'manga', 'mangas'}:
            families.add('Manga')
        elif category in {'comics', 'comics us'}:
            families.add('Comics')
        elif category in {'bd', 'bande dessinee', 'bandes dessinees', 'franco belge'}:
            families.add('BD')
    for candidate in asset.get('work_result', {}).get('candidates', []):
        if candidate.get('family') in ('BD', 'Manga', 'Comics'):
            families.add(candidate['family'])
    # A conflicting family signal cannot bypass the US comics exclusion.
    if 'Comics' in families:
        return names, 'Comics', families
    if adult:
        return names, 'BD_X18', families
    if len(families) == 1:
        return names, next(iter(families)), families
    return names, 'Unknown family', families


def decide(asset: dict[str, Any], originals: list[str], rows: list[dict[str, Any]], *,
           family: str) -> dict[str, Any]:
    result: dict[str, Any] = {'status': 'review', 'reason': 'Series and volume need catalogue and page proof',
                              'reason_code': 'series_proof_missing', 'work': {},
                              'series_proof': {'method': METHOD, 'checks': []}}
    if family == 'Comics':
        result.update(reason='US comics series need run-level proof', reason_code='series_family_excluded')
        return result
    pages = readings(asset)
    codes = visible_codes(asset)
    printed_series = {title_key(page['fields'].get('series')) for page in pages
                      if series_name(page['fields'].get('series'))}
    titles = {title_key(page['fields']['title']) for page in pages if series_name(page['fields'].get('title'))}
    author_keys = {frozenset(title_key(author).split()) for page in pages
                   for author in page['fields'].get('authors') or [] if author}
    imprints = [imprint(publisher) for page in pages
                for publisher in clean(page['fields'].get('publisher')).split(';') if imprint(publisher)]
    numbers = [(number, page['page'], page.get('image_sha256') or page.get('source_sha256')) for page in pages
               if not re.search(r'\b(?:chapter|chapitre|story page)\b', clean(page['fields'].get('page_role')), re.I)
               and (number := volume(page['fields'].get('volume_number')))]
    read_numbers = {value for value, _, _ in numbers}
    filenames = {value for name in originals if (value := volume(parse_name(PurePosixPath(name).stem).get('number')))}
    if len(printed_series) > 1 or len(read_numbers) > 1 or isbn_conflict(rows, codes):
        result.update(reason='Printed series, volume or ISBN evidence conflicts', reason_code='series_proof_conflict')
        return result

    edition_rows = [row for row in rows if codes.intersection(row.get('isbns', []))]
    exact_series = {title_key(row['series']) for row in edition_rows if series_name(row.get('series'))}
    if printed_series and exact_series and printed_series != exact_series:
        result.update(reason='Printed series and exact edition records conflict', reason_code='series_proof_conflict')
        return result

    candidates = []
    conflicting_run = False
    for row in rows:
        series, title = title_key(row.get('series')), title_key(row.get('title'))
        creators = [author for author in row.get('authors', []) if any(
                    seen and seen <= frozenset(title_key(author).split()) for seen in author_keys)]
        publisher = imprint(clean(row.get('publisher')))
        publisher_agrees = bool(publisher) and any(publisher <= seen or seen <= publisher for seen in imprints)
        title_agrees = title in titles
        series_agrees = series in printed_series or (not printed_series and series in titles)
        is_exact = row in edition_rows
        catalogue_number = volume(row.get('number'))
        # A collection can reuse an issue number for unrelated works. A
        # different title at the same series and volume is a contradiction.
        if (series_agrees and catalogue_number in read_numbers and titles - {series}
                and title and title != series and informative(row['title']) and not title_agrees):
            result.update(reason='The catalogue volume names a different printed work',
                          reason_code='series_proof_conflict')
            return result
        if (series_agrees and catalogue_number in read_numbers and not title_agrees and not is_exact
                and author_keys and row.get('authors') and not creators
                and imprints and publisher and not publisher_agrees):
            conflicting_run = True
            continue
        # This is the pilot's second corroborating field for the series. A
        # title-search number cannot supply an independent volume check.
        supports_series = series_name(row.get('series')) and (
            (series_agrees and (creators or publisher_agrees or title_agrees or is_exact or
                                catalogue_number in read_numbers))
            or (not printed_series and title_agrees and (creators or (is_exact and publisher_agrees))))
        standalone = (not series and (not printed_series or printed_series == {title})
                      and not any(clean(page['fields'].get('volume_number')) for page in pages) and not filenames and
                      not catalogue_number and title_agrees and bool(creators))
        if supports_series or standalone:
            candidates.append((series if supports_series else title, row, creators, publisher_agrees, standalone))

    if conflicting_run and not candidates:
        result.update(reason='The catalogue volume credits a different run', reason_code='series_proof_conflict')
        return result
    proposal_keys = {key for key, *_ in candidates}
    if len(proposal_keys) > 1:
        result.update(reason='Catalogue records support different series', reason_code='series_proof_conflict')
        return result
    if not candidates or (family == 'BD_X18' and not any(row['source'] == 'googlebooks' for _, row, *_ in candidates)):
        return result
    accepted_rows = [row for _, row, *_ in candidates]
    standalone = all(candidate[-1] for candidate in candidates)
    exact = [row for row in accepted_rows if row in edition_rows]
    edition_numbers = {value for row in exact if (value := volume(row.get('edition_number')))}
    if (len(edition_numbers) > 1 or (read_numbers and edition_numbers and read_numbers != edition_numbers)
            or (filenames and (read_numbers or edition_numbers) and filenames != (read_numbers or edition_numbers))
            or any(row.get('volume_conflict') for row in exact)):
        result.update(reason='The original filename, printed pages or exact edition disagree on volume',
                      reason_code='series_proof_conflict')
        return result
    checks = []
    if len({page for _, page, _ in numbers}) >= 2 and len({sha for _, _, sha in numbers if sha}) >= 2:
        checks.append('A')
    if read_numbers and read_numbers == filenames:
        checks.append('B')
    if edition_numbers:
        checks.append('C')
    if not standalone and not checks:
        return result

    selected = accepted_rows[0]
    series = selected.get('series') or selected['title']
    number = next(iter(read_numbers or edition_numbers), '')
    fields = {'series': series, 'number': number, 'family': family}
    if standalone:
        fields['title'] = selected['title']
    confirmed_creators = {title_key(author): author for _, _, authors, _, _ in candidates for author in authors}
    publishers = {title_key(row['publisher']): row['publisher'] for _, row, _, agrees, _ in candidates if agrees}
    if len(confirmed_creators) == 1:
        fields['author'] = next(iter(confirmed_creators.values()))
    if len(publishers) == 1:
        fields['publisher'] = next(iter(publishers.values()))
    return {'status': STATUS, 'reason': 'Printed page and catalogue prove the series',
            'reason_code': 'series_proof_accepted', 'work': fields, 'identification_method': METHOD,
            'series_proof': {'method': METHOD, 'checks': checks,
                             'page_numbers': [list(number) for number in numbers],
                             'original_filenames': originals if 'B' in checks else [],
                             'edition_isbns': sorted(codes & {code for row in exact if row.get('edition_number')
                                                             for code in row['isbns']}),
                             'records': accepted_rows[:20]}}


def apply(state: dict[str, Any], key: str, providers: Any, *, previous: dict[str, Any] | None = None) -> None:
    asset = state['assets'][key]
    current = asset['work_result']
    if current.get('status') in ('webtoon', 'periodical') or current.get('collection') == 'webtoon':
        return
    names, family, families = original_context(state, key)
    enabled = family != 'Comics' and os.environ.get('BOOKSYS_SERIES_IDENTIFIED') == '1'
    codes = visible_codes(asset)
    if len(codes) < 2 and (family == 'Comics' or current['status'] == 'identified' or not readings(asset)):
        if enabled and previous and previous.get('status') == STATUS and current['status'] != 'identified':
            retain_series(current, previous)
        return
    rows = _isbn_records(providers, codes, google=family == 'BD_X18' or len(codes) > 1)
    if isbn_conflict(rows, codes):
        current.update(status='review', reason='Valid printed ISBNs point to different works',
                       reason_code='series_proof_conflict', work={}, concordant_candidates=[])
        current.pop('identification_method', None)
        return
    if not enabled or current['status'] == 'identified' or not readings(asset):
        return
    if asset.get('series_requeue_method') == METHOD:
        return
    queries = _series_queries(asset, names)
    lines = list(queries)
    current.setdefault('evidence', {})['series_queries'] = queries
    rows.extend(query(providers, 'bnf', lines))
    decision = decide(asset, names, rows, family=family)
    if decision['status'] != STATUS or family == 'BD_X18':
        if decision['reason_code'] == 'series_proof_conflict':
            current.update(decision)
            current.pop('identification_method', None)
            return
        if family != 'BD_X18' and len(codes) <= 1:
            for code in codes:
                rows.extend(query(providers, 'googlebooks', [], exact=code))
        rows.extend(query(providers, 'googlebooks', lines))
        decision = decide(asset, names, rows, family=family)
    current['series_proof'] = decision['series_proof']
    if decision['status'] == STATUS or decision['reason_code'] == 'series_proof_conflict':
        if decision['status'] == STATUS and previous and previous.get('status') == STATUS:
            old, new = previous['work'], decision['work']
            if (title_key(old['series']), volume(old.get('number'))) != (title_key(new['series']), volume(new.get('number'))):
                decision.update(status='review', work={}, reason='New proof conflicts with the retained series or volume',
                                reason_code='series_proof_conflict')
        current.update(decision)
        if decision['status'] == STATUS:
            current['field_conflicts'] = {}
            current['concordant_candidates'] = []
            current['provenance'] = [{**row, 'method': METHOD} for row in decision['series_proof']['records']]
            if previous and previous.get('status') == STATUS:
                retain_series_classification(current, previous, families)
        else:
            current.pop('identification_method', None)
    elif previous and previous.get('status') == STATUS:
        retain_series(current, previous)


def retain_series_classification(current: dict[str, Any], previous: dict[str, Any], families: set[str]) -> None:
    """Keep sourced classification when a new proof confirms the same series and volume."""
    old, work = previous['work'], current['work']
    classification = previous.get('classification') or {}
    provenance = classification.get('provenance') or []
    prior = [row for row in provenance if row.get('method') != METHOD]
    approved = classify_work(old, prior)
    family = approved['family']
    if family is None or {'family', 'adult'} & approved['field_conflicts'].keys():
        return
    conflicted = {'family', 'adult'} & (classification.get('field_conflicts') or {}).keys()
    if not conflicted and (family != classification.get('family') or old.get('family') not in (family, 'BD_X18')):
        return
    adult_route = (old.get('family') == 'BD_X18' or any(
        row.get('field') == 'adult' and row.get('value') is True and row.get('source') == 'publisher'
        for row in approved['provenance']))
    if adult_route and approved['adult'] is not True:
        return
    if any(old.get(field) and work.get(field) and normalized(old[field], field) != normalized(work[field], field)
           for field in ('title', 'author', 'publisher')):
        return

    # Reuse the last qualified assertion until that source supplies a new value.
    # Keep the reviewed assertions separate from the series-search assertions.
    fresh = {(row['field'], row['source'], row['url']): row for row in provenance if row.get('method') == METHOD}
    for row in current['series_proof']['records']:
        if not row.get('source') or not row.get('url'):
            continue
        for field in ('family', 'adult'):
            value = row.get(field)
            if ((field == 'family' and value in ('BD', 'Manga', 'Comics'))
                    or (field == 'adult' and isinstance(value, bool))):
                fresh[field, row['source'], row['url']] = {
                    'field': field, 'value': value, 'source': row['source'], 'url': row['url'], 'method': METHOD}
    resolved = classify_work(work, [*prior, *fresh.values()])
    new_family = work.get('family')
    opposing = families - {family}
    if 'family' not in resolved['field_conflicts'] and opposing:
        resolved['field_conflicts']['family'] = [
            *[row for row in resolved['provenance'] if row['field'] == 'family'],
            *[{'field': 'family', 'value': value, 'source': METHOD} for value in sorted(opposing)]]
        resolved['family'] = None
    current['classification'] = resolved
    current['field_conflicts'].update(resolved['field_conflicts'])
    if resolved['field_conflicts'].keys() & {'family', 'adult'}:
        return
    if new_family != 'BD_X18':
        work['family'] = 'BD_X18' if adult_route else family
    if resolved['adult'] is not None:
        work['adult'] = resolved['adult']


def retain_series(current: dict[str, Any], previous: dict[str, Any]) -> None:
    # Unavailable providers may leave the album search open. Retain proven
    # series until new conflicting evidence or an explicit method requeue.
    for field in ('status', 'work', 'reason', 'reason_code', 'identification_method',
                  'series_proof', 'provenance', 'concordant_candidates', 'field_conflicts', 'classification'):
        if field in previous:
            current[field] = previous[field]


def requeue_series(catalog: Catalog, method: str, *, apply_changes: bool) -> dict[str, Any]:
    from library.content_screen import blocked

    if not re.fullmatch(r'[a-z][a-z0-9-]{0,100}', method):
        raise LibraryError('Invalid series identification method')
    with catalog.backend()._database.connection() as db:
        ids = [row[0] for row in db.execute(
            "SELECT a.id FROM assets a JOIN asset_decision d ON d.asset=a.id "
            "WHERE a.work_result_status=%s AND d.identification_method=%s ORDER BY a.id",
            (STATUS, method))]
    if not apply_changes:
        return {'method': method, 'matching_assets': ids}
    updated = []
    for key in ids:
        state = catalog.result_set('identify', {'assets': [key]}, media=False)
        if blocked(state, key):
            continue
        asset = state['assets'][key]
        result = asset.get('work_result', {})
        if result.get('status') != STATUS or result.get('identification_method') != method:
            continue
        result.update(status='review', work={}, reason='Series method requeued for review',
                      reason_code='series_method_requeued', concordant_candidates=[])
        result['requeued_method'] = result.pop('identification_method')
        asset['series_requeue_method'] = method
        asset.pop('stage_metadata', None)
        catalog.save(state, expected=state['revision'])
        updated.append(key)
    return {'method': method, 'requeued_assets': updated}

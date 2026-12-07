"""Classify listed periodical issues using bound file evidence."""
from __future__ import annotations

import re
from typing import Any

from library.file_evidence import qualified_opening_readings
from library.printed_model import words
from library.primitives import now
from library.private_units import unit_markers
from library.work_identity import asset_assertions, normalized

PERIODICAL_TITLES = {
    'amis de jacobs': 'Les Amis de Jacobs',
    'fillette': 'Fillette',
    'fluide glacial': 'Fluide Glacial',
    'nouveau tintin': 'Nouveau Tintin',
    'pif le mag': 'Pif le Mag',
    'psikopat': 'Psikopat',
    'schtroumpf fanzine': 'Schtroumpf Fanzine',
    'semaine de charlie': 'La Semaine de Charlie',
    'tcho le megazine': 'Tchô ! Le mégazine',
    'tintin hebdoptimiste': 'Tintin Hebdoptimiste',
    'vecu': 'Vécu',
}
IMMANQUABLE_SPECIAL = 'L’Immanquable Hors-série'
ADULT_TITLES = {
    'bd penthouse comix': 'BD Penthouse Comix',
    'penthouse bd': 'BD Penthouse Comix',
    'la poudre aux reves': 'La Poudre aux Rêves',
    words(IMMANQUABLE_SPECIAL): IMMANQUABLE_SPECIAL,
    'l immanquable': IMMANQUABLE_SPECIAL,
}
ADULT_FILE_METHOD = 'adult-periodical-file-title-issue-v1'
ADULT_ISSNS = {'La Poudre aux Rêves': '1579-931X'}
MONTHS = 'janvier fevrier mars avril mai juin juillet aout septembre octobre novembre decembre'.split()
ADULT_LABEL = re.compile(
    r'^(?:(?P<leading>[0-9]{1,4}) )?(?P<title>' + '|'.join(ADULT_TITLES) +
    r')\b(?: (?P<marker>n|no|numero|hs|hors serie)\s*(?P<marked>[0-9]{1,4})\b)?')
ADULT_TITLE_MENTION = re.compile(r'\b(' + '|'.join(ADULT_TITLES) + r')\b')
ISSUE_MENTION = re.compile(r'\b(?:n|no|numero|hs|hors serie)\s*([0-9]{1,4})\b')


def adult_periodical_result(asset: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any] | None:
    claims: list[dict[str, Any]] = []

    def claim(field: str, value: str, source: str, **location: Any) -> None:
        claims.append({'field': field, 'value': value, 'source': source, 'scope': 'asset', **location})

    def issue_number(value: Any) -> str | None:
        match = re.fullmatch(r'(?:(?:#|n[°º])\s*)?([0-9]{1,4})', str(value).strip(), re.I)
        return str(int(match[1])) if match and int(match[1]) else None

    def issue(value: Any, source: str, **location: Any) -> None:
        if number := issue_number(value):
            claim('number', number, source, **location)

    def dates(text: str, source: str, **location: Any) -> None:
        for month, year in re.findall(r'\b(' + '|'.join(MONTHS) + r') ((?:19|20)[0-9]{2})\b', words(text)):
            claim('month', f'{year}-{MONTHS.index(month) + 1:02d}', source, **location)
        for year, month in re.findall(r'\b((?:19|20)[0-9]{2})-(0[1-9]|1[0-2])(?:-[0-9]{2})?\b', text):
            claim('month', f'{year}-{month}', source, **location)

    for label in evidence['provenance'].get('labels', []):
        if not label['source'].startswith('origin:'):
            continue
        name = label['value'].split('@', 1)[0]
        text = words(name)
        if match := ADULT_LABEL.match(text):
            label_title = ADULT_TITLES[match['title']]
            if match['marker']:
                run = 'special' if match['marker'] in ('hs', 'hors serie') else 'regular'
                claim('run', run, label['source'])
            claim('series', label_title, label['source'])
            issue(match['leading'], label['source'])
            issue(match['marked'], label['source'])
            for other in ADULT_TITLE_MENTION.findall(text[match.end():]):
                claim('series', ADULT_TITLES[other], label['source'])
            for other_number in ISSUE_MENTION.findall(text[match.end():]):
                issue(other_number, label['source'])
            dates(name, label['source'])
    embedded = evidence['embedded']
    embedded_series = words(str(embedded.get('Series') or ''))
    source = 'embedded:' + asset['sha256']
    if embedded_title := ADULT_TITLES.get(embedded_series):
        claim('series', embedded_title, source)
    issue(embedded.get('Number'), source)
    other_cover_series = set()
    other_cover_numbers = set()
    for page in qualified_opening_readings(asset):
        fields = page['fields']
        aliases = {words(str(fields.get(field) or '')) for field in ('series', 'title')}
        printed_titles = {ADULT_TITLES[alias] for alias in aliases if alias in ADULT_TITLES}
        cover = words(str(fields.get('page_role') or '')) in ('cover', 'title page')
        printed_series = words(str(fields.get('series') or ''))
        if cover and printed_series and printed_series not in ADULT_TITLES:
            other_cover_series.add(printed_series)
        if not printed_titles:
            if cover and (number := issue_number(fields.get('volume_number'))):
                other_cover_numbers.add(number)
            continue
        source, location = 'printed:' + asset['sha256'], {'page': page['page']}
        issue(fields.get('volume_number'), source, **location)
        text = page.get('text') or ''
        dates(text, source, **location)
        for printed_title in sorted(printed_titles):
            claim('series', printed_title, source, **location)
            if (issn := ADULT_ISSNS.get(printed_title)) and re.search(
                    r'(?<![0-9])' + issn.replace('-', r'[- ]?') + r'(?![0-9X])', text, re.I):
                claim('issn', issn, source, **location)

    titles = {row['value'] for row in claims if row['field'] == 'series'}
    if not titles:
        return None
    issues = {row['value'] for row in claims if row['field'] == 'number'}
    months = {row['value'] for row in claims if row['field'] == 'month'}
    issns = {row['value'] for row in claims if row['field'] == 'issn'}
    runs = {row['value'] for row in claims if row['field'] == 'run'}
    run_agrees = runs == {'special'} if IMMANQUABLE_SPECIAL in titles else 'special' not in runs
    work = {}
    if (len(titles) == len(issues) == 1 and len(months) <= 1 and run_agrees
            and (not embedded_series or embedded_series in ADULT_TITLES)
            and unit_markers(asset, evidence) == []
            and (months or issns or (not other_cover_series and other_cover_numbers <= issues))):
        work = {'series': next(iter(titles)), 'number': next(iter(issues))}
    result = _result(evidence, claims, work)
    if work:
        result['periodical_qualification'] = {'method': ADULT_FILE_METHOD, **{
            field: next(iter(values)) for field, values in (('month', months), ('issn', issns)) if values}}
    return result


def periodical_result(evidence: dict[str, Any]) -> dict[str, Any] | None:
    claims = [claim for claim in asset_assertions(evidence) if claim['field'] in ('series', 'number')]
    series = {normalized(claim['value'], 'series') for claim in claims if claim['field'] == 'series'}
    if not series & PERIODICAL_TITLES.keys():
        return None
    numbers = {normalized(claim['value'], 'number') for claim in claims if claim['field'] == 'number'}
    numbers.discard('')
    work = {}
    if len(series) == len(numbers) == 1:
        work = {'series': PERIODICAL_TITLES[next(iter(series))], 'number': next(iter(numbers))}
    return _result(evidence, claims, work)


def _result(evidence: dict[str, Any], claims: list[dict[str, Any]], work: dict[str, str]) -> dict[str, Any]:
    return {
        'status': 'periodical' if work else 'review', 'work': work,
        'reason': 'Periodical issue named from file' if work else 'Periodical needs one file title and one issue number',
        'reason_code': 'periodical_file_evidence' if work else 'periodical_issue_uncertain',
        'provenance': claims, 'evidence': evidence, 'candidates': [],
        'concordant_candidates': [], 'field_conflicts': {}, 'updated_at': now(),
    }

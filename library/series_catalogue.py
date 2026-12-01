"""Bounded BnF SRU and Google Books projections for series evidence."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from library.bibliographic import equivalent_isbn
from library.bnf import MARC, SRU
from library.file_evidence import clean
from library.work_identity import normalized

BNF = 'https://catalogue.bnf.fr/api/SRU'
GOOGLE = 'https://www.googleapis.com/books/v1/volumes'
BNF_FILTER = 'bib.recordtype any "mon" and (bib.doctype any "a" or bib.doctype any "s")'
MARKER = r'(?:t(?:ome)?|vol(?:ume)?|n[°º]|livre|partie|book|issue)\.?\s*|#\s*'
NUMBER = r'(?:[0-9]{1,4}[a-z]?|[ivxlcdm]+)'
MARKED_TITLE = re.compile(r'^(.+?)\s*(?:[,.:–—-]\s*|\s+|(?=#))(?:' + MARKER + r')'
                          r'(' + NUMBER + r')(?=$|[\s:,.–—)\]-])(?:[\s:,.–—)\]-]*(.*))$', re.I)
COLLECTION_QUALIFIER = re.compile(r'\b(?:s[ée]rie|collection|ensemble|s[ée]rie compl[èe]te|set|pack|coffret)\b', re.I)
ROMAN = re.compile(r'm{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})')
ROMAN_DIGITS = dict(i=1, v=5, x=10, l=50, c=100, d=500, m=1000)


def volume(value: Any) -> str:
    text = clean(value).casefold()
    match = re.fullmatch(r'(?:(?:' + MARKER + r'))?(' + NUMBER + r')(?:\s*/\s*' + NUMBER + r')?', text)
    if not match:
        return ''
    text = match[1]
    if numeric := re.fullmatch(r'([0-9]{1,4})([a-z]?)', text):
        return str(int(numeric[1])) + numeric[2]
    if not ROMAN.fullmatch(text):
        return ''
    nums = [ROMAN_DIGITS[char] for char in text]
    return str(sum(-n if index + 1 < len(nums) and n < nums[index + 1] else n
                   for index, n in enumerate(nums)))


def parse_sru(body: str, retrieved: str, *, exact: str | None = None) -> list[dict[str, Any]]:
    if re.search(r'<!DOCTYPE|<!ENTITY', body, re.I):
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    if root.tag != SRU + 'searchRetrieveResponse' or root.find('.//{*}diagnostic') is not None:
        return []
    rows = []
    for record in root.findall('.//' + MARC + 'record'):
        ref = record.get('id', '')
        if (record.get('format') != 'UNIMARC' or record.get('type') != 'Bibliographic'
                or not re.fullmatch(r'ark:/12148/cb[0-9a-z]+', ref)):
            continue
        fields: dict[str, list[dict[str, str]]] = {}
        for data in record.findall(MARC + 'datafield'):
            values = {node.get('code', ''): clean(node.text) for node in data.findall(MARC + 'subfield')}
            fields.setdefault(data.get('tag', ''), []).append(values)

        def get(tag: str, code: str) -> str:
            return next((data[code] for data in fields.get(tag, []) if data.get(code)), '')

        if get('200', 'b') != 'Texte imprimé':
            continue
        isbns = sorted({isbn for tag in ('010', '073') for data in fields.get(tag, [])
                       if data.get('a') and not COLLECTION_QUALIFIER.search(data.get('b', ''))
                       and not COLLECTION_QUALIFIER.search(data['a'])
                       and (isbn := equivalent_isbn(data['a'].partition('(')[0]))})
        if exact and exact not in isbns:
            continue
        title = get('200', 'a')
        part_title = get('200', 'i') or get('200', 'e')
        part = volume(get('200', 'h'))
        marked = MARKED_TITLE.fullmatch(title)
        authors = [' '.join(filter(None, (data.get('b'), data.get('a')))) for tag in ('700', '701', '702')
                   for data in fields.get(tag, []) if data.get('a')]
        # The pilot uses 225, 410, 411, 461, 462 and uniform title 500 for
        # series candidates. Only a volume-level link or title can prove C.
        parents = {(data['t'], volume(data.get('v'))) for tag in ('461', '462')
                   for data in fields.get(tag, []) if data.get('t')}
        series_forms = parents or {(data['a' if tag in ('225', '500') else 't'], volume(data.get('v')))
                        for tag in ('225', '410', '411', '500') for data in fields.get(tag, [])
                        if data.get('a' if tag in ('225', '500') else 't')}
        if part:
            series_forms = {(title, part), *series_forms} if title else series_forms
        if marked:
            series_forms.add((marked[1], volume(marked[2])))
        if not series_forms:
            series_forms.add(('', ''))
        for series, listed_number in sorted(series_forms):
            explicit = {n for s, n in parents if n and normalized(s, 'series') == normalized(series, 'series')}
            if part and normalized(title, 'series') == normalized(series, 'series'):
                explicit.add(part)
            if marked and normalized(marked[1], 'series') == normalized(series, 'series'):
                explicit.add(volume(marked[2]))
            rows.append({'source': 'bnf', 'ref': ref, 'url': 'https://catalogue.bnf.fr/' + ref,
                         'retrieved_at': retrieved, 'series': series, 'title': part_title or
                         (marked[3] if marked else '') or title, 'number': listed_number,
                         'edition_number': next(iter(explicit)) if len(explicit) == 1 and len(isbns) == 1 else '',
                         'volume_conflict': len(explicit) > 1, 'isbns': isbns, 'authors': authors,
                         'publisher': get('214', 'c') or get('210', 'c')})
    return rows


def parse_google(data: dict[str, Any], retrieved: str, *, exact: str | None = None) -> list[dict[str, Any]]:
    items = data.get('items', [])
    if not isinstance(items, list):
        return []
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        info = item.get('volumeInfo', {})
        ref = item.get('id', '')
        if not isinstance(info, dict) or not re.fullmatch(r'[\w-]{1,64}', str(ref)):
            continue
        if info.get('language') not in ('fr', 'en', 'ja'):
            continue
        identifiers = info.get('industryIdentifiers', [])
        authors = info.get('authors', [])
        if not isinstance(identifiers, list) or not isinstance(authors, list):
            continue
        isbns = sorted({isbn for entry in identifiers if isinstance(entry, dict)
                        and entry.get('type') in ('ISBN_10', 'ISBN_13') and isinstance(entry.get('identifier'), str)
                        and (isbn := equivalent_isbn(entry['identifier']))})
        if exact and exact not in isbns:
            continue
        title = clean(info.get('title'))
        if not title:
            continue
        subtitle = clean(info.get('subtitle'))
        structure = info.get('seriesInfo') or {}
        if not isinstance(structure, dict):
            structure = {}
        display = volume(structure.get('bookDisplayNumber'))
        marked = MARKED_TITLE.fullmatch(title) or MARKED_TITLE.fullmatch(clean(structure.get('shortSeriesBookTitle')))
        explicit = {number for number in [display, volume(subtitle), volume(marked[2]) if marked else ''] if number}
        series = marked[1] if marked else title if explicit else ''
        number = next(iter(explicit)) if len(explicit) == 1 else ''
        rows.append({'source': 'googlebooks', 'ref': ref, 'url': 'https://books.google.com/books?id=' + str(ref),
                     'retrieved_at': retrieved, 'series': series,
                     'title': (marked[3] if marked else '') or (subtitle if explicit and not volume(subtitle) else '') or title,
                     'number': number, 'edition_number': number if len(isbns) == 1 else '',
                     'volume_conflict': len(explicit) > 1,
                     'isbns': isbns, 'authors': [a for a in authors if isinstance(a, str)],
                     'publisher': clean(info.get('publisher'))})
    return rows


def query(providers: Any, source: str, lines: list[str], *, exact: str | None = None) -> list[dict[str, Any]]:
    # Normalize and bound untrusted transcription before inserting it in CQL.
    names = [name for line in lines if (name := normalized(line, 'series'))]
    if not exact and not names:
        return []
    if source == 'bnf':
        cql = (f'bib.fuzzyISBN all "{exact}"' if exact else
               '(' + ' or '.join(f'bib.title adj "{name}"' for name in names) + ') and ' + BNF_FILTER)
        url = BNF + '?' + urlencode({'version': '1.2', 'operation': 'searchRetrieve',
                                    'query': cql, 'recordSchema': 'unimarcxchange', 'maximumRecords': 20})
    else:
        term = 'isbn:' + exact if exact else 'intitle:"' + names[0] + '"'
        url = GOOGLE + '?' + urlencode({'q': term, 'maxResults': 10, 'printType': 'books'})
    response = providers.get(url)
    if response['status'] != 'ok':
        return []
    retrieved = response.get('retrieved_at', '')
    if source == 'bnf':
        return parse_sru(response['body'], retrieved, exact=exact)
    try:
        data = json.loads(response['body'])
        return parse_google(data, retrieved, exact=exact) if isinstance(data, dict) else []
    except (ValueError, TypeError):
        return []

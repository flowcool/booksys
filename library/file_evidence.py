"""Interpret retained page readings and local barcodes."""
from __future__ import annotations

import re
from typing import Any

from library.bibliographic import equivalent_isbn
from library.primitives import digest

LABEL_HINT_METHOD = 'label-hint-mistral-v1'
GEMINI_LABEL_HINT_METHOD = 'label-hint-gemini-v1'


def clean(value: Any) -> str:
    return ' '.join(str(value).split()) if value is not None else ''


def label_hint_inputs(labels: list[str]) -> list[str]:
    return [label[:256] for label in labels[:3] if label[:256].isprintable()]


def stored_label_hint(asset: dict[str, Any], labels: list[str]) -> dict[str, Any]:
    inputs = label_hint_inputs(labels)
    hint = asset.get('label_hint') or {}
    if (inputs and hint.get('method') in (LABEL_HINT_METHOD, GEMINI_LABEL_HINT_METHOD)
            and hint.get('labels_digest') == digest(inputs)):
        return dict(hint)
    return {}


def stored_label_queries(asset: dict[str, Any], labels: list[str]) -> list[str]:
    fields = stored_label_hint(asset, labels).get('fields') or {}
    series = catalogue_text(fields.get('series'))
    if not series:
        return []
    number = catalogue_text(fields.get('number'))
    numbered = catalogue_text(f'{series} {number}') if number else ''
    return [series, numbered] if numbered else [series]


def printed_evidence(asset_id: str, barcode: dict[str, Any], readings: list[dict[str, Any]],
                     previous: dict[str, Any] | None = None) -> dict[str, Any]:
    pages: dict[int, dict[str, Any]] = {}
    if not readings and previous and previous.get('asset') == asset_id and previous.get('status') == 'ok':
        pages = {index: {**page} for index, page in enumerate(previous.get('pages', []), 1)}
    for reading in readings:
        fields = reading['fields']
        lines = [clean(fields[key]) for key in ('series', 'title')]
        lines.extend(clean(author) for author in fields['authors'] or [])
        lines.extend(clean(fields[key]) for key in ('publisher', 'volume_number'))
        for value in fields['isbn_visible'] or []:
            code = clean(value)
            if code:
                lines.append('ISBN ' + (equivalent_isbn(code) or
                             re.sub(r'^ISBN(?:-1[03])?\s*[: ]*', '', code, flags=re.I)))
        pages[reading['page']] = {**reading, 'name': reading.get('member'), 'sha256': reading.get('source_sha256'),
                                  'text': '\n'.join(dict.fromkeys(filter(None, lines)))}
    for hit in barcode.get('codes', []):
        if code := hit.get('isbn'):
            page = pages.setdefault(hit['page'], {'page': hit['page'], 'member': hit['member'], 'text': ''})
            line = 'ISBN ' + code
            if line not in page['text'].splitlines():
                page['text'] = (page['text'] + '\n' + line).lstrip()
    return {'status': 'ok' if pages else 'unavailable', 'asset': asset_id,
            'pages': [pages[key] for key in sorted(pages)]}


def opening_readings(asset: dict[str, Any]) -> list[dict[str, Any]]:
    printed = asset.get('printed') or {}
    if printed.get('status') != 'ok' or printed.get('asset') != asset['sha256']:
        return []
    return [page for page in printed.get('pages', []) if page.get('page') in (1, 2)
            and isinstance(page.get('fields'), dict)
            and not re.search(r'\b(?:advertisement|advertising|blank|publicit[ée])\b',
                              clean(page['fields'].get('page_role')), re.I)]


def qualified_opening_readings(asset: dict[str, Any]) -> list[dict[str, Any]]:
    return [page for page in opening_readings(asset)
            if type(confidence := page['fields'].get('confidence')) in (int, float)
            and .48 <= confidence <= 1]


def catalogue_text(value: Any) -> str:
    """Keep short, printable fields for catalogue search parameters."""
    if isinstance(value, str) and len(value) <= 200 and value.isprintable():
        return clean(value)
    return ''


def discovery_lines(asset: dict[str, Any]) -> list[str]:
    from library.printed_model import words

    values: dict[str, str] = {}
    for page in opening_readings(asset):
        for field in ('series', 'title'):
            line = clean(page['fields'].get(field))
            key = words(line)
            if key and len(line) <= 256 and line.isprintable():
                values.setdefault(key, line)
    return list(values.values())[:2]

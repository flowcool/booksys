"""Read retained MangaUpdates references for WEBTOONS_LISTS titles."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import yaml

from library.primitives import LibraryError

STATE_FILE = 'webtoon-series.yaml'
REFERENCE_URL = re.compile(r'https://www\.mangaupdates\.com/series/[a-z0-9]+(?:/[a-z0-9_-]+)?/?', re.I)
STATE_LIMIT = 4 * 1024**2


def text(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 1024 or re.search(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]', value):
        return ''
    return ' '.join(value.split())


def read_references(directory: Path) -> dict[str, dict[str, Any]]:
    try:
        with (directory / STATE_FILE).open('rb') as stream:
            body = stream.read(STATE_LIMIT + 1)
    except FileNotFoundError:
        return {}
    if len(body) > STATE_LIMIT:
        raise LibraryError('Webtoon series reference state exceeds the size limit')
    try:
        value = yaml.load(body, Loader=getattr(yaml, 'CSafeLoader', yaml.SafeLoader))
    except yaml.YAMLError as exc:
        raise LibraryError('Invalid webtoon series reference YAML') from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) or not isinstance(entry, dict)
            for key, entry in value.items()):
        raise LibraryError('Webtoon series references must be keyed by index title')
    return value


def comicinfo_reference(reference: dict[str, Any]) -> dict[str, Any]:
    if reference.get('decision') != 'accepted':
        return {}
    url = text(reference.get('url'))
    title = text(reference.get('title'))
    if not title or not REFERENCE_URL.fullmatch(url):
        raise LibraryError('Invalid accepted MangaUpdates reference')
    authors = reference.get('authors', [])
    contributors = {role: list(dict.fromkeys(author['name'] for author in authors
        if author['type'] == kind)) for role, kind in (('writer', 'Author'), ('penciller', 'Artist'))}
    return {'alternate_series': title, 'url': url, 'manga': 'Yes', 'contributors': contributors}

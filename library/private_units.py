"""Keep well-supported partial adult publications in private storage."""
from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any
from unicodedata import normalize

from bs4 import BeautifulSoup

from library.bdnex_protocol import bedetheque_album_id
from library.file_evidence import qualified_opening_readings
from library.french_metadata import reference_url, text
from library.printed_model import words
from library.primitives import LibraryError, digest, now

STATUS = 'private'
CHAPTER_METHOD = 'adult-chapter-file-series-v1'
CHAPTER_ACCEPTED = 'adult_chapter_accepted'
CHAPTER = re.compile(r'\b(?:chapitre|chapter|ch|[eé]pisode|ep)\s*\.?\s*([0-9]{1,4})\b', re.I)
CHAPTER_RANGE = re.compile(CHAPTER.pattern + r'[\s_-]*(?:[-–—&+]|a|to|et)[\s_-]*[0-9]', re.I)
FULL_ALBUM = re.compile(r'\b(?:integrale?|complete?|full album|album complet|volume complet)\b')
EXTRACT = re.compile(r'(?:^|[\[(]|[–—-]\s+)(?:extrait|excerpt|preview|sample|teaser)(?=\W|$)', re.I)
IMAGE_COMPILATION = re.compile(
    r'^(?:couvertures de bd|comic book covers|compilation d images|image compilation|artworks pinups and more)\b')


def unit_markers(asset: dict[str, Any], evidence: dict[str, Any]) -> list[dict[str, Any]] | None:
    names = [entry for entry in evidence['provenance'].get('labels', [])
             if entry['source'].startswith('origin:')]
    for page in qualified_opening_readings(asset):
        names.extend({'value': value, 'source': 'printed:' + asset['sha256'], 'page': page['page']}
                     for field in ('series', 'title')
                     if isinstance(value := page['fields'].get(field), str))
    markers = []
    for entry in names:
        value = normalize('NFC', entry['value'].split('@', 1)[0]).strip().replace('_', ' ')
        if FULL_ALBUM.search(words(value)):
            return None
        chapters = list(CHAPTER.finditer(value))
        if len(chapters) > 1 or CHAPTER_RANGE.search(value):
            return None
        if chapters:
            markers.append({**entry, 'kind': 'chapter', 'number': str(int(chapters[0][1]))})
        elif EXTRACT.search(value) or IMAGE_COMPILATION.match(words(value)):
            markers.append({**entry, 'kind': 'extract'})
    if len({(marker['kind'], marker.get('number')) for marker in markers}) > 1:
        return None
    if len({row['source'] for row in names if row['source'].startswith('origin:')}) > 1:
        # A second filename without the same marker can describe a full edition.
        if {row['source'] for row in names if row['source'].startswith('origin:')} - {
                row['source'] for row in markers if row['source'].startswith('origin:')}:
            return None
    return markers


def file_evidence_digest(asset: dict[str, Any], evidence: dict[str, Any]) -> str:
    return digest({'labels': evidence['provenance'].get('labels', []),
                   **{key: asset.get(key) for key in ('embedded', 'printed', 'overrides', 'pages')}})


def private_evidence_digest(file_input: str | None, album: dict[str, Any]) -> str:
    return digest({'file_input': file_input, 'album': album})


def _album_pages(body: str, edition: str) -> int | None:
    soup = BeautifulSoup(body, 'html.parser')
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical is None or bedetheque_album_id(canonical.get('href')) != edition:
        return None
    counts = set()
    for sheet in soup.select('dl.bdt-sheet:not(.bdt-sheet--compact)'):
        values = {text(label): text(label.find_next_sibling()) for label in sheet.find_all('dt', recursive=False)}
        if values.get('Identifiant') == edition:
            counts.add(values.get('Planches'))
    if len(counts) == 1 and (count := counts.pop()) and re.fullmatch(r'[1-9][0-9]{0,3}', count):
        return int(count)
    return None


def bound_album(asset: dict[str, Any], evidence: dict[str, Any],
                cached_page: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    url = evidence.get('web')
    pages = asset.get('pages')
    if not isinstance(url, str) or type(pages) is not int or pages <= 0 or not (edition := bedetheque_album_id(url)):
        return {}
    try:
        url = reference_url(url)
    except LibraryError:
        return {}
    cached = cached_page(url)
    count = _album_pages(cached.get('body', ''), edition) if cached.get('status') == 'ok' else None
    return {'url': url, 'edition_ref': edition, 'pages': count} if count is not None else {}


def private_result(asset: dict[str, Any], evidence: dict[str, Any],
                   album: dict[str, Any]) -> dict[str, Any] | None:
    markers = unit_markers(asset, evidence)
    if markers is None:
        return None
    pages = asset.get('pages')
    if type(pages) is not int or pages <= 0:
        return None
    short = bool(album and album['pages'] >= 40 and pages * 5 <= album['pages'] * 2)
    if album and not short:
        return None
    if not markers and not short:
        return None
    reason = markers[0]['kind'] if markers else 'extract'
    receipt = {'file_input': file_evidence_digest(asset, evidence), 'markers': markers, 'pages': pages}
    if album:
        receipt['album'] = album
    return {'status': STATUS, 'reason_code': reason, 'work': {},
            'reason': 'Private chapter' if reason == 'chapter' else 'Private extract',
            'evidence': evidence, 'private_evidence': receipt, 'provenance': markers,
            'candidates': [], 'concordant_candidates': [], 'field_conflicts': {}, 'updated_at': now()}


def chapter_result(asset: dict[str, Any], evidence: dict[str, Any],
                   album: dict[str, Any]) -> dict[str, Any] | None:
    """Require corroboration of series and chapter on the exact retained file."""
    from library.series_evidence import series_name, title_key

    private = private_result(asset, evidence, album)
    if private is None or private['reason_code'] != 'chapter':
        return None
    markers = private['private_evidence']['markers']
    number = markers[0]['number']
    labels = [entry for entry in markers if entry['source'].startswith('origin:')]
    if not labels or evidence.get('identity_conflicts') or asset.get('contested'):
        return None
    series = []
    for label in markers:
        value = normalize('NFC', label['value'].split('@', 1)[0]).strip().replace('_', ' ')
        marker = CHAPTER.search(value)
        if (marker is None or re.match(r'[.,/]\s*[0-9]', value[marker.end():])
                or EXTRACT.search(value) or IMAGE_COMPILATION.match(words(value))):
            return None
        if label in labels:
            name = value[:marker.start()].strip(' -–—:.,')
            if (name and not series_name(name)) or (not name and not CHAPTER.fullmatch(value)):
                return None
            series.append(name)
    pages = qualified_opening_readings(asset)
    printed = [page['fields']['series'] for page in pages if series_name(page['fields'].get('series'))]
    if not printed or len({title_key(name) for name in printed}) != 1:
        return None
    name = printed[0].strip()
    embedded = evidence.get('embedded', {})
    overrides = asset.get('overrides', {})
    bare = not any(series)
    if bare:
        # A label such as "Chapitre 3" proves only the number. The retained
        # ComicInfo supplies both fields, each corroborated independently.
        embedded_number = embedded.get('Number', '')
        if (not series_name(embedded.get('Series')) or not isinstance(embedded_number, str)
                or not re.fullmatch(r'[0-9]{1,4}', embedded_number.strip())
                or str(int(embedded_number)) != number or CHAPTER.search(name)
                or any(page['fields'].get('volume_number') or page['fields'].get('isbn_visible') for page in pages)):
            return None
        for page in pages:
            title = page['fields'].get('title')
            if title and (not isinstance(title, str) or (
                    title_key(title) != title_key(name) and not CHAPTER.fullmatch(title.strip()))):
                return None
    elif not all(series) or any(title_key(value) != title_key(name) for value in series):
        return None
    if any(value and title_key(value) != title_key(name)
           for value in (embedded.get('Series'), overrides.get('series'))):
        return None
    if any(value not in (None, '') and str(value).strip().lstrip('0') != number.lstrip('0')
           for value in (embedded.get('Number'), overrides.get('number'))):
        return None
    for title in (embedded.get('Title'), overrides.get('title')):
        if title in (None, ''):
            continue
        if not isinstance(title, str):
            return None
        title = title.strip()
        marker = CHAPTER.search(title)
        if (FULL_ALBUM.search(words(title)) or EXTRACT.search(title) or IMAGE_COMPILATION.match(words(title))
                or CHAPTER_RANGE.search(title) or len(list(CHAPTER.finditer(title))) > 1
                or (marker and (str(int(marker[1])) != number or re.match(r'[.,/]\s*[0-9]', title[marker.end():])))
                or (bare and not CHAPTER.fullmatch(title))):
            return None
    if overrides.get('family') not in (None, '', 'BD_X18') or overrides.get('integral'):
        return None
    return {**private, 'status': 'series_identified', 'reason_code': CHAPTER_ACCEPTED,
            'reason': 'Adult series and chapter agree', 'work': {'family': 'BD_X18', 'series': name, 'number': number},
            'series_proof': {'method': CHAPTER_METHOD, 'number': number, 'series': name}}

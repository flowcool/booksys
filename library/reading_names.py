"""Portable names for the Komga library. Identity proof stays with the caller."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any
import unicodedata

from library.primitives import LibraryError
from library.work_identity import normalized

ADULT_ROOT = 'adult'
HENTAI_ROOT = 'hentai'
FAMILY_ROOTS = {'BD': 'bd', 'Manga': 'manga', 'Comics': 'comics', 'Periodical': 'periodicals',
                'BD_X18': ADULT_ROOT}
ONE_SHOTS = '_oneshots'
_RESERVED_NAMES = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', re.I)
_NUMBER = re.compile(r'([0-9]{1,6})(\.[0-9]{1,4}|bis|[a-z]?)', re.I)
_MONTH = re.compile(r'[1-9][0-9]{3}-(?:0[1-9]|1[0-2])')


def component(value: str, *, max_bytes: int = 120) -> str:
    name = unicodedata.normalize('NFC', value)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '-', name)
    name = re.sub(r'\s+', ' ', name).strip(' .-')
    name = name.encode()[:max_bytes].decode(errors='ignore').rstrip(' .-')
    if not name or _RESERVED_NAMES.fullmatch(name):
        raise LibraryError('Invalid reading name component')
    return name


def path_key(path: str) -> str:
    """Compare paths on a case-insensitive, normalized reader filesystem."""
    return unicodedata.normalize('NFC', path).casefold()


def number(value: str, width: int) -> str:
    """Pad one number, or the two ends of a range of numbers in one file."""
    parts = []
    for part in re.split('[-–]', value.replace(',', '.'), maxsplit=1):
        match = _NUMBER.fullmatch(part)
        if match is None:
            raise LibraryError('Reading number is missing or ambiguous')
        parts.append(match[1].zfill(width) + match[2].lower())
    return '-'.join(parts)


@dataclass(frozen=True)
class ReadingName:
    family: str
    series: str = ''
    title: str = ''
    year: int | None = None  # Verified start year of the series run.
    volume: str = ''
    issue: str = ''
    chapter: str = ''
    month: str = ''  # Qualified only for periodicals.
    kind: str = 'numbered'
    adult: bool = False

    @property
    def is_adult(self) -> bool:
        return self.adult or self.family == 'BD_X18'

    def target(self) -> str:
        root = FAMILY_ROOTS.get(self.family)
        if root is None:
            raise LibraryError('Reading family is unconfirmed')
        if self.is_adult and self.family != 'Periodical':
            root = HENTAI_ROOT if self.chapter else ADULT_ROOT
        if self.kind == 'one-shot':
            if self.family == 'Periodical' or self.series or self.year or self.volume or self.issue or self.chapter or self.month:
                raise LibraryError('One-shot has contradictory series or numbering')
            title = component(self.title, max_bytes=220)
            return PurePosixPath(root, ONE_SHOTS, title + '.cbz').as_posix()
        series = component(self.series, max_bytes=110)
        if path_key(series) == ONE_SHOTS:
            raise LibraryError('Reading series conflicts with the one-shot directory')
        if self.year is not None:
            if type(self.year) is not int or not 1000 <= self.year <= 2999:
                raise LibraryError('Reading series start year is invalid')
            marker = f' ({self.year})'
            if not series.endswith(marker):
                series += marker
        tokens: list[str] = []
        if self.kind == 'special':
            if self.volume or self.chapter or self.month:
                raise LibraryError('Special issue has conflicting reading identifiers')
            tokens.append('Hors-série' + (' ' + number(self.issue, 2) if self.issue else ''))
        elif self.family == 'Periodical':
            if self.kind != 'periodical' or self.volume or self.chapter or self.year:
                raise LibraryError('Periodical has conflicting reading identifiers')
            if self.issue:
                tokens.append('#' + number(self.issue, 3))
            if self.month:
                if not _MONTH.fullmatch(self.month):
                    raise LibraryError('Periodical month is invalid')
                tokens.append(self.month)
        elif self.kind == 'integral':
            if self.volume or self.chapter or self.month:
                raise LibraryError('Integral has conflicting reading identifiers')
            tokens.append('Intégrale' + (' ' + number(self.issue, 2) if self.issue else ''))
        elif self.kind == 'numbered':
            if self.month or self.issue and self.chapter:
                raise LibraryError('Numbered publication has conflicting reading identifiers')
            if self.volume:
                tokens.append('v' + number(self.volume, 2))
            if self.issue:
                if self.is_adult and self.family == 'Comics' and not self.volume:
                    tokens.append('v' + number(self.issue, 2))
                else:
                    tokens.append('#' + number(self.issue, 3))
            if self.chapter:
                tokens.append('c' + number(self.chapter, 3))
        if not tokens:
            raise LibraryError('Reading issue, volume, chapter or month is unconfirmed')
        stem = series + ' ' + ' '.join(tokens)
        if self.title and normalized(self.title, 'title') != normalized(self.series, 'series'):
            title_limit = 220 - len(stem.encode()) - len(' - ')
            stem += ' - ' + component(self.title, max_bytes=title_limit)
        return PurePosixPath(root, series, stem + '.cbz').as_posix()


def adult_relocation_target(relative: str) -> str:
    root, series, name = PurePosixPath(relative).parts
    if series != ONE_SHOTS:
        prefix = series + ' '
        if not name.startswith(prefix):
            raise LibraryError('Reading file needs an approved naming relocation first')
        numbering = name[len(prefix):-len('.cbz')]
        if root == 'comics' and numbering.startswith('#'):
            issue, sep, remainder = numbering.partition(' ')
            value = re.sub(r'^0+(?=[0-9])', '', issue[1:])
            numbering = 'v' + number(value, 2) + sep + remainder
            name = prefix + numbering + '.cbz'
    return PurePosixPath(ADULT_ROOT, series, name).as_posix()


def qualified_names() -> dict[str, dict[str, Any]]:
    """Read operator-approved evidence for fields absent from catalogue work records."""
    setting = os.environ.get('BOOKSYS_READING_NAME_PROOFS')
    if not setting:
        return {}
    with Path(setting).open('rb') as stream:
        raw = stream.read(1024**2 + 1)
    try:
        data = json.loads(raw) if len(raw) <= 1024**2 else None
    except (ValueError, RecursionError) as exc:
        raise LibraryError('Invalid reading name proof file') from exc
    if not isinstance(data, dict) or set(data) != {'schema', 'assets'} or data['schema'] != 1:
        raise LibraryError('Invalid reading name proof file')
    assets = data['assets']
    if not isinstance(assets, dict):
        raise LibraryError('Invalid reading name proof file')
    for asset, proof in assets.items():
        if (not re.fullmatch('[0-9a-f]{64}', asset) or not isinstance(proof, dict)
                or set(proof) - {'reference', 'year', 'volume', 'issue', 'chapter', 'month', 'standalone'}
                or not isinstance(proof.get('reference'), str) or not proof['reference'].strip()
                or any(not isinstance(proof[k], str) or not proof[k] for k in ('volume', 'issue', 'chapter', 'month') if k in proof)
                or ('year' in proof and (type(proof['year']) is not int or not 1000 <= proof['year'] <= 2999))
                or ('standalone' in proof and proof['standalone'] is not True)):
            raise LibraryError('Invalid asset reading name proof')
    result: dict[str, dict[str, Any]] = assets
    return result

"""Operator rules that block a series on arrival. The rule file stays outside the repository."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any

import yaml

from library.names import folded, parse_name
from library.primitives import LibraryError
from library.reading_adult import adult_origin
from library.telegram_paths import ADULT_SCOPES, SCOPES, without_signature

SETTING = 'BOOKSYS_SERIES_BLOCKS_FILE'
MAX_BYTES = 1024**2
MAX_TEXT = 500
RULE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


@dataclass(frozen=True)
class Rule:
    ident: str
    sources: tuple[str, ...]
    names: frozenset[str]
    patterns: tuple[re.Pattern[str], ...]
    titles: tuple[str, ...]


class TitleMatch(str):
    """A rule ID that matched by title and can also block a published file."""


@dataclass(frozen=True)
class Rules:
    rules: tuple[Rule, ...] = ()
    source: tuple[object, ...] = ()  # The setting and the file version.


class _Loader(yaml.SafeLoader):
    """A repeated key would silently drop rules."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
            raise LibraryError('Invalid series block file: repeated or invalid key')
        return super().construct_mapping(node, deep=deep)


def _texts(rule: dict[str, Any], field: str) -> list[str]:
    values = rule.get(field, [])
    if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
        raise LibraryError(f'Invalid series block file: {field} must be a list of text')
    return values


def _pattern(value: str) -> re.Pattern[str]:
    try:
        pattern = re.compile(value)
    except re.error as exc:
        raise LibraryError('Invalid series block file: invalid pattern') from exc
    if not value.startswith('^') or not value.endswith('$') or pattern.fullmatch(''):
        raise LibraryError('Invalid series block file: a pattern must start with ^, end with $ and need text')
    if any(char.isalpha() and folded(char) != char for char in re.sub(r'\\.', '', value)):
        raise LibraryError('Invalid series block file: a pattern must use lower case without accents')
    return pattern


def load(path: Path) -> Rules:
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        data = yaml.load(raw, Loader=_Loader) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        raise LibraryError('Invalid series block file: unreadable') from exc
    if (not isinstance(data, dict) or set(data) != {'schema', 'rules'} or type(data['schema']) is not int
            or data['schema'] != 1 or not isinstance(data['rules'], list)):
        raise LibraryError('Invalid series block file: expected schema 1 and a list of rules')
    rules = []
    for row in data['rules']:
        if (not isinstance(row, dict) or not {'id'} <= set(row) <= {'id', 'sources', 'names', 'patterns', 'titles'}
                or not isinstance(row['id'], str) or not RULE_ID.fullmatch(row['id'])):
            raise LibraryError('Invalid series block file: invalid rule')
        sources, names = _texts(row, 'sources'), [folded(name) for name in _texts(row, 'names')]
        patterns = tuple(_pattern(value) for value in _texts(row, 'patterns'))
        titles = tuple(folded(value) for value in _texts(row, 'titles'))
        if any(len(title.replace(' ', '')) < 4 for title in titles):
            raise LibraryError('Invalid series block file: a title needs four letters or digits')
        if titles and 'sources' not in row:
            sources = list(ADULT_SCOPES)
        if not sources or set(sources) - set(ADULT_SCOPES if titles else SCOPES):
            raise LibraryError('Invalid series block file: unknown source')
        if not all(names) or not (names or patterns or titles):
            raise LibraryError('Invalid series block file: a rule needs a name, pattern or title')
        rules.append(Rule(row['id'], tuple(sources), frozenset(names), patterns, titles))
    if len({rule.ident for rule in rules}) != len(rules):
        raise LibraryError('Invalid series block file: repeated rule ID')
    return Rules(tuple(rules))


_current: Rules | None = None


def refresh() -> Rules:
    """Read the configured file again when it changed. A bad file is an error, never an absence of rules."""
    global _current
    setting = os.environ.get(SETTING, '')
    previous, _current = _current, None
    if not setting:
        _current = Rules(source=('',))
        return _current
    try:
        stamp = Path(setting).stat()
    except OSError as exc:
        raise LibraryError('Invalid series block file: unreadable') from exc
    source = (setting, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size)
    if previous is None or previous.source != source:
        loaded = load(Path(setting))
        previous = Rules(loaded.rules, source)
    _current = previous
    return previous


def current() -> Rules:
    """Rules of the current step. Workers refresh them between steps, so one step uses one version."""
    if _current is None or _current.source[0] != os.environ.get(SETTING, ''):
        return refresh()
    return _current


def _forms(value: str) -> Iterator[str]:
    """The whole text, and the series that precedes an explicit volume or chapter number."""
    from library.private_units import CHAPTER

    value = without_signature(value).strip()[:MAX_TEXT]
    text = value.replace('_', ' ').strip()
    yield folded(text)
    if marker := CHAPTER.search(text):
        yield folded(text[:marker.start()])
    parsed = parse_name(value)
    # The parser drops a qualifier, such as [Arc], so use the whole text before the number.
    # A bare final number can belong to the name of another series.
    number = (r"[-–]\s+(?:L['’]\s*)?Int[ée]grale" if parsed.get('integral') else
              rf"(?:\b(?:T|Tome|Vol|Volume)\.?\s*|#\s*|[-–]\s+)0*{re.escape(parsed.get('number', ''))}(?![0-9])")
    if parsed:
        # The same marker can also be a part of the name, so it must follow the whole parsed name.
        name = folded(parsed.get('series') or parsed['title'])
        prefixes = (folded(text[:marker.start()]) for marker in re.finditer(number, text, re.I))
        if series := next((prefix for prefix in prefixes if len(prefix) >= len(name)), ''):
            yield series


def _labels(origin: dict[str, Any]) -> Iterator[str]:
    receipt = origin.get('telegram') or {}
    for name in (receipt.get('original_name'), *PurePosixPath(origin.get('member') or '').parts):
        if name:
            yield re.sub(r'\.(?:cbz|cbr|pdf|zip|rar|7z)$', '', name, flags=re.I)
    yield from (line for line in (receipt.get('caption') or '').splitlines() if line.strip())
    if receipt.get('index_title'):
        yield receipt['index_title']


def match(rules: Rules, origins: dict[str, dict[str, Any]]) -> str:
    """Prefer a title match over a series match."""
    if not rules.rules:
        return ''
    received = []
    for origin in origins.values():
        feed = origins.get(origin.get('parent_origin') or '', origin)
        labels = list(_labels(origin))
        received.append((feed, labels))
    for rule in rules.rules:
        if not rule.titles:
            continue
        for feed, labels in received:
            if not adult_origin({'': feed}, scopes=rule.sources):
                continue
            for label in labels:
                words = f' {folded(label)} '
                if any(f' {title} ' in words for title in rule.titles):
                    return TitleMatch(rule.ident)
    series = [(feed, {form for label in labels for form in _forms(label) if form}) for feed, labels in received]
    for rule in rules.rules:
        for feed, forms in series:
            if adult_origin({'': feed}, scopes=rule.sources) and any(
                    form in rule.names or any(pattern.fullmatch(form) for pattern in rule.patterns) for form in forms):
                return rule.ident
    return ''

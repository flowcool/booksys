"""Operator rules that block a series on arrival. The rule file stays outside the repository."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any

import yaml

from library.content_screen import excluded, folded, linked_origins, operator_blocked
from library.names import parse_name
from library.primitives import LibraryError, digest
from library.reading_adult import adult_origin
from library.telegram_paths import SCOPES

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


@dataclass(frozen=True)
class Rules:
    rules: tuple[Rule, ...] = ()
    digest: str = ''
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
        if (not isinstance(row, dict) or not {'id', 'sources'} <= set(row) <= {'id', 'sources', 'names', 'patterns'}
                or not isinstance(row['id'], str) or not RULE_ID.fullmatch(row['id'])):
            raise LibraryError('Invalid series block file: invalid rule')
        sources, names = _texts(row, 'sources'), [folded(name) for name in _texts(row, 'names')]
        patterns = tuple(_pattern(value) for value in _texts(row, 'patterns'))
        if not sources or set(sources) - set(SCOPES):
            raise LibraryError('Invalid series block file: unknown source')
        if not all(names) or not (names or patterns):
            raise LibraryError('Invalid series block file: a rule needs a name or a pattern')
        rules.append(Rule(row['id'], tuple(sources), frozenset(names), patterns))
    if len({rule.ident for rule in rules}) != len(rules):
        raise LibraryError('Invalid series block file: repeated rule ID')
    return Rules(tuple(rules), digest(data))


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
        previous = Rules(loaded.rules, loaded.digest, source)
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

    value = value.split('@', 1)[0].strip()[:MAX_TEXT]  # A channel tag is not part of the name.
    text = value.replace('_', ' ').strip()
    yield folded(text)
    if marker := CHAPTER.search(text):
        yield folded(text[:marker.start()])
    parsed = parse_name(value)
    # A bare final number can belong to the name of another series.
    if parsed.get('integral'):
        yield folded(parsed['title'])
    elif parsed.get('series') and re.search(
            rf"(?:\b(?:T|Tome|Vol|Volume)\.?\s*|#\s*|[-–]\s+)0*{re.escape(parsed['number'])}(?![0-9])", text, re.I):
        yield folded(parsed['series'])


def _labels(origin: dict[str, Any]) -> Iterator[str]:
    receipt = origin.get('telegram') or {}
    for name in (receipt.get('original_name'), *PurePosixPath(origin.get('member') or '').parts):
        if name:
            yield re.sub(r'\.(?:cbz|cbr|pdf|zip|rar|7z)$', '', name, flags=re.I)
    yield from (line for line in (receipt.get('caption') or '').splitlines() if line.strip())
    if receipt.get('index_title'):
        yield receipt['index_title']


def match(rules: Rules, origins: dict[str, dict[str, Any]]) -> str:
    """Return the first rule that names this file, or no text."""
    if not rules.rules:
        return ''
    received = []
    for origin in origins.values():
        feed = origins.get(origin.get('parent_origin') or '', origin)
        received.append((feed, {form for label in _labels(origin) for form in _forms(label) if form}))
    for rule in rules.rules:
        for feed, forms in received:
            if (any(form in rule.names or any(pattern.fullmatch(form) for pattern in rule.patterns) for form in forms)
                    and adult_origin({'': feed}, scopes=rule.sources)):
                return rule.ident
    return ''


def preview(catalog: Any, path: Path) -> dict[str, Any]:
    """Report what a rule file does to the recorded files. Change nothing."""
    from library.content_screen import operator_rule
    from library.operator_names import _publications
    from library.reading import reservation

    rules = load(path)
    publications = _publications(catalog)
    paths = {record['asset']: publications.locations.get(key, (record['target'], ''))[0]
             for key, record in publications.records.items()}
    found: dict[str, dict[str, list[dict[str, str]]]] = {rule.ident: {} for rule in rules.rules}
    for key in catalog.backend().telegram_assets(sorted({source for rule in rules.rules for source in rule.sources})):
        state = catalog.working_set('identify', {'assets': [key]}, media=False)
        asset = state['assets'].get(key)
        if asset is None or not (rule := match(rules, linked_origins(state, key))):
            continue
        blocks = bool(operator_rule(asset, linked_origins(state, key), rules))
        if reservation(publications.records, key) is not None:
            outcome = 'published_and_would_block' if blocks else 'published'
        elif operator_blocked(asset):
            outcome = 'already_blocked'
        elif excluded(asset):
            outcome = 'already_screened'
        else:
            outcome = 'would_block' if blocks else 'not_changed'
        row = {'asset': key, 'names': ' | '.join(sorted({label for origin in linked_origins(state, key).values()
                                                       for label in _labels({**origin, 'telegram': {
                                                           **(origin.get('telegram') or {}), 'caption': ''}})}))}
        if key in paths:
            row['path'] = paths[key]
        found[rule].setdefault(outcome, []).append(row)
    return {'rules': {ident: {outcome: {'count': len(rows), 'files': rows} for outcome, rows in outcomes.items()}
                      for ident, outcomes in found.items()}}

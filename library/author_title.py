"""Bounded title hypotheses with a possible creator."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Any
from unicodedata import normalize

from library.asset_evidence import STANDALONE_TITLE_METHOD
from library.candidate_concordance import decide
from library.file_evidence import catalogue_text, qualified_opening_readings
from library.work_identity import asset_assertions, informative, normalized

METHOD = 'label-author-title-cover-v1'
ARTICLE = re.compile(r"(?:le|la|les|l'|un|une|des)", re.I)
DASH = re.compile(r'\s+[-–—]\s+')
NON_CREATOR = re.compile(r'\b(?:digital|ebook|french|fr|eng|english|adult|bdx?|'
                         r'trad|scantrad|tabou|editions?|os|full|raw)\b', re.I)
ISSUE_MARKER = re.compile(r'(?<![^\W_])(?:#|n[°º]|t(?:omes?)?\.?|vol(?:umes?)?\.?|'
                          r'ch(?:apitre|apter)?\.?)\s*\d', re.I)


def _stem(label: str) -> str:
    name = PurePosixPath(re.sub(r'@[^@\s/]+$', '', label.strip())).name
    name = re.sub(r'\.(?:pdf|cbr|cbz)$', '', name, flags=re.I)
    return re.sub(r'^zz(?=[a-zÀ-ÿ])', '', name, flags=re.I)


def _name_parts(name: str) -> list[str]:
    return str(normalized(name)).split()


def _possible_creator(value: str) -> bool:
    value = normalize('NFC', value)
    return (any(len(part) >= 2 for part in _name_parts(value)) and len(value.split()) <= 5
            and not ARTICLE.fullmatch(value)
            and not NON_CREATOR.search(value)
            and all(char.isalpha() or char in " -–'’,.&" for char in value))


def _label_pairs(stem: str) -> tuple[list[tuple[str, str]], bool]:
    """Reuse the pilot's creator hints and left/right splits."""
    bracket = re.match(r'^\[([^]]+)\]', stem)
    bracket_author = re.sub(r'\s*\([^()]*\)', '', bracket[1]).replace('_', ' ').strip() if bracket else ''
    name = re.sub(r'\[[^]]*\]', ' ', stem)
    name = re.sub(r"\b([LD])_(?=[A-ZÀ-Ý])", r"\1'", name).replace('_', ' ')
    suffixes = [part.strip() for part in re.findall(r'\(([^()]*)\)', name)]
    hints = [part for part in (bracket_author, *suffixes) if _possible_creator(part)]
    name = re.sub(r'\(([^()]*)\)', lambda match: match[0] if ARTICLE.fullmatch(match[1]) else ' ', name)
    title = ' '.join(name.split()).strip(' -–—')
    parts = DASH.split(title)
    if hints:
        return [(hints[0], candidate) for candidate in dict.fromkeys((title, parts[-1]))], True
    if len(parts) > 1:
        pairs = [(author, candidate) for author, candidate in
                 ((parts[0], ' - '.join(parts[1:])), (parts[-1], ' - '.join(parts[:-1])))
                 if _possible_creator(author)]
        # A Selen release can append its magazine issue after the album title.
        if len(parts) == 3 and pairs and re.fullmatch(r'Selen\s*\d{1,3}', parts[-1], re.I):
            pairs.append((parts[0], parts[1]))
        return pairs, False

    # Keep underscores until the potential name boundary has been found.
    segments = re.sub(r'\[[^]]*\]|\([^()]*\)', '', stem).strip('_ ').split('_')
    if len(segments) < 2:
        return [], False
    if len(segments) == 2:
        return [(segments[1].strip(), segments[0].strip()), (segments[0].strip(), segments[1].strip())], False

    def edge_size(edge: list[str]) -> int:
        if not edge[0][:1].isupper():
            return 0
        return 2 if edge[1][:1].isupper() and _possible_creator(' '.join(edge[:2])) else 1

    tail, head = edge_size(segments[::-1]), edge_size(segments)
    pairs = []
    if tail:
        pairs.append((' '.join(segments[-tail:]), ' '.join(segments[:-tail])))
    if head:
        pairs.append((' '.join(segments[:head]), ' '.join(segments[head:])))
    return pairs, False


def _printed_creators(fields: dict[str, Any]) -> list[str]:
    raw_authors = fields.get('authors')
    if not isinstance(raw_authors, list):
        return []
    return [name for value in raw_authors[:8]
            if (name := catalogue_text(value)) and _possible_creator(name)]


def _repeated_label_queries(labels: dict[str, list[str]], asset: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    """Split a repeated filename and heading only when a page confirms both parts."""
    titles: set[str] = set()
    creators: set[str] = set()
    queries: dict[str, dict[str, list[str]]] = {}
    for page in qualified_opening_readings(asset):
        fields = page['fields']
        if fields.get('volume_number') not in (None, ''):
            return {}
        # A reader can place a standalone title in the series field. Both fields can expose a conflict.
        page_titles = {normalized(title, 'title') for field in ('title', 'series')
                       if informative(title := catalogue_text(fields.get(field)))}
        printed = _printed_creators(fields)
        names = {normalized(name) for name in printed}
        titles.update(page_titles)
        creators.update(names)
        for label_title, authors in labels.items():
            if normalized(label_title, 'title') not in page_titles:
                continue
            agreeing = [author for author in authors if normalized(author) in names]
            if agreeing:
                queries[label_title] = {'label': agreeing, 'printed': printed}
    return queries if len(titles) == len(creators) == 1 else {}


def title_queries(evidence: dict[str, Any], asset: dict[str, Any]) -> tuple[dict[str, dict[str, list[str]]], bool]:
    """Return title hypotheses with source credits and the label's creator marker."""
    assertions = asset_assertions(evidence)
    if (evidence.get('web') or evidence.get('identity_conflicts')
            or any(item['field'] == 'number' for item in assertions)):
        return {}, False
    title_claims = {normalized(item['value'], 'title') for item in assertions if item['field'] == 'title'}
    repeated = (title_claims == {normalized(evidence.get('title'), 'title')}
                and any(entry.get('method') == STANDALONE_TITLE_METHOD
                        for entry in evidence.get('provenance', {}).get('title', [])))
    if title_claims and not repeated:
        return {}, False
    stems = [_stem(label) for label in evidence['labels']]
    for stem in stems:
        if ISSUE_MARKER.search(stem):
            return {}, False
        parts = DASH.split(stem)
        if len(parts) == 2 and re.search(r'\D\s\d{1,3}$', parts[0]):
            return {}, False
    labels: dict[str, list[str]] = {}
    marked_creator = False
    for stem in sorted(stems):
        pairs, marked_creator = _label_pairs(stem)
        for author, title in pairs:
            if _possible_creator(author) and informative(title):
                labels.setdefault(title, []).append(author)
        if labels:
            break
    marked_creator = marked_creator and bool(labels)
    if repeated:
        return _repeated_label_queries(labels, asset), False

    queries: dict[str, dict[str, list[str]]] = {}
    display: dict[str, str] = {}

    def add(title: str, source: str, names: list[str]) -> None:
        key = normalized(title, 'title')
        if key in display or len(display) < 2:
            credits = queries.setdefault(display.setdefault(key, title), {}).setdefault(source, [])
            credits.extend(name for name in names if name not in credits)

    label_pairs = list(labels.items())
    for title, names in label_pairs[:1]:
        add(title, 'label', names)
    for page in qualified_opening_readings(asset):
        fields = page['fields']
        title = catalogue_text(fields.get('title'))
        if not informative(title):
            continue
        names = _printed_creators(fields)
        if names or marked_creator:
            add(title, 'printed', names)
    for title, names in label_pairs[1:]:
        add(title, 'label', names)
    return queries, marked_creator


def reference_title(row: dict[str, Any]) -> str:
    """A Bedetheque one-shot can put its album name in the series field."""
    return str(normalized(row.get('title') or row.get('series') or '', 'title'))


def existing_title_anchor(evidence: dict[str, Any], candidates: list[dict[str, Any]]) -> bool:
    """Preserve a complete bare title and existing numbered concordance."""
    labels = {normalized(_stem(label).replace('_', ' '), 'title') for label in evidence['labels']}
    for row in candidates:
        title = reference_title(row)
        full_title = normalized(' '.join(str(row.get(field) or '') for field in ('series', 'title')), 'title')
        if title in labels or full_title in labels:
            return True
    existing = decide(evidence, candidates).candidate
    return existing is not None and existing.get('number') is not None


def creator_agreement(authors: list[str], row: dict[str, Any]) -> str:
    credits = [_name_parts(name) for name in (*row.get('writers', []), *row.get('artists', []))]
    credits = [parts for parts in credits if parts and len(parts[-1]) >= 2]
    if not credits:
        return 'unavailable'
    for name in authors:
        parts = _name_parts(name)
        surname = _name_parts(name.split(',', 1)[0]) if ',' in name else parts
        if surname and any(surname[-1] == credit[-1] or
                           (len(parts) == 2 and parts == credit[::-1]) for credit in credits):
            return 'agree'
    return 'conflict'

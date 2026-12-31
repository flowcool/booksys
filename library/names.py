"""Bounded French name adapter over ComicTagger's pinned legacy parser.

Only explicit single-album shapes qualified by tests become identity assertions.
Other labels remain discovery hints. Page names and parent bundle labels are not
passed here as album evidence. No surname, edition or family inference occurs.
"""
from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Any
import unicodedata

from library._vendor.comictagger_filenameparser import FileNameParser

METHOD = 'comictagger-fa11a345-legacy-french-shapes-6'


def folded(text: str) -> str:
    # Compatibility forms, such as mathematical letters, become ordinary capitals only here.
    normalized = unicodedata.normalize("NFKD", text.casefold()).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", "".join(
        char for char in normalized if not unicodedata.combining(char)
    )).split())


def is_volume_title(value: str) -> bool:
    """A bare volume caption supplies no album title."""
    return re.fullmatch(r'(?:Tome|Volume|Vol|T)\.?\s*\d+|#\s*\d+', value.strip(), re.I) is not None


def _parse_primary(value: str) -> dict[str, Any]:
    name = PurePosixPath(value).name
    name = re.sub(r'\.(?:pdf|cbr|cbz)$', '', name, flags=re.I).strip()
    encoded = '_' in name or bool(re.search(r'@BD[_ ]Fr$', name, re.I))
    name = re.sub(r'@BD[_ ]Fr$', '', name, flags=re.I)
    name = re.sub(r'^zz(?=[a-zÀ-ÿ])', '', name, flags=re.I)
    dotted = not re.search(r'\s', name) and len(name.split('.')) >= 3
    if dotted:
        name = name.replace('.', ' ')
        name = re.split(r'\b(?:FRENCH|TRUEFRENCH|MULTi|RETAiL|COMiC|HYBRiD|iNTERNAL|eBook|SCAN|CBZ|CBR|PDF|DIGITAL|\d{4})\b', name, maxsplit=1, flags=re.I)[0].strip()
    name = name.replace('_', ' ')
    name, release_tags = re.subn(r'\[(?:DIGITAL\b[^]]*|BD FR)\]|\((?:TONER|DIGITAL-\d+)\)',
                                 ' ', name, flags=re.I)
    name = ' '.join(name.split())
    name = re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', name)
    # Psikopat's second series uses the final number as its issue number.
    name = re.sub(r'^(Psikopat) [-–] S[ée]rie 2 ([-–] )(?:Tome )?(\d{1,3})$',
                  r'\1 \2\3', name, flags=re.I)
    if (not name or len(name) > 500 or re.search(
            r'\b(?:tomes|volumes|best\s+of|pages?|pack|collection)\b|\d\s*[-–]\s*\d|\+', name, re.I)):
        return {}
    name = re.sub(r'\s*\[(?:PDF|CBR|CBZ|FRENCH|HD|SCAN)[^]]*\]\s*', ' ', name, flags=re.I).strip()
    integral = re.fullmatch(r'(.+?)\s+[-–]\s+(?:L[\'’]\s*)?Int[ée]grale', name, re.I)
    if integral:
        return {'title': integral[1].strip(), 'integral': True}
    repeated = re.fullmatch(r'(.+?)\s+[-–]\s+(\d{1,3})\.\s*(?:Tome|Volume)\s+(\d{1,3})', name, re.I)
    if repeated:
        if int(repeated[2]) != int(repeated[3]):
            return {}
        name = repeated[1] + ' - T' + repeated[2]
    if len({int(n) for n in re.findall(r'\b(?:T(?:ome)?|Vol(?:ume)?)\.?\s*(\d{1,3})\b', name, re.I)}) > 1:
        return {}
    match = None if dotted else re.fullmatch(r'(.+?)\s+#(\d{1,3})(?:\s+[-–]\s+(.+))?', name)
    explicit_issue = match is not None
    if not match:
        match = re.fullmatch(r'(.+?)\s+(?:[-–]\s+)?(?:T(?:ome)?|Vol(?:ume)?)\.?\s*(\d{1,3})(?:\s+[-–]\s+(.+)|:.*' + (r'|\s+.*' if dotted else '') + r')?', name, re.I)
    if not match:
        match = re.fullmatch(r'(.+?)\s+[-–]\s+(\d{1,3})(?:\s+[-–]\s+(.+))?', name)
    if not match and encoded:
        match = re.fullmatch(r'((?:.*\s)?[^\W\d_]+)\s+(\d{1,3})()', name)
    if not match:
        return {}
    if explicit_issue and re.search(r'\b(?:T(?:ome)?|Vol(?:ume)?)\.?\s*\d', match[1], re.I):
        return {}
    # The upstream parser handles issue normalization and series separators.
    parser = FileNameParser()
    parser.parse_filename(match[1] + ' #' + match[2] + '.cbz')
    if not parser.series or not parser.issue:
        return {}
    # ComicTagger drops parenthetical phrases. Keep qualified series labels,
    # as for explicit issue markers, rather than asserting a different series.
    series = (re.sub(r'\s*\((?:19|20)\d{2}\)\s*$', '', match[1]).strip()
              if explicit_issue or re.search(r'\([^)]*\)', match[1]) else parser.series)
    result: dict[str, Any] = {'series': series, 'number': parser.issue}
    if match[3] and not encoded and not dotted and not is_volume_title(match[3]):
        title = re.sub(r'\s+[-–]\s+Mythic$', '', match[3].strip(), flags=re.I)
        # Parentheses can also be part of the album title. Keep the original
        # assertion for validation until exact album credits qualify the suffix.
        suffix = re.fullmatch(r'(.+?)\s+\(([^()]+)\)', title) if release_tags else None
        if suffix:
            result.update(title=suffix[1], title_suffix_hint=suffix[2], raw_title=title)
        else:
            result['title'] = title
    return result


def parse_name(value: str) -> dict[str, Any]:
    """Qualified shapes first; numbered release-style labels only when they abstain."""
    result = _parse_primary(value)
    if result:
        return result
    name = PurePosixPath(value).name
    name = re.sub(r'\.(?:pdf|cbr|cbz)$', '', name, flags=re.I).strip()
    tagged = re.sub(r'@[A-Za-z_]+$', '', name).strip()
    encoded = '_' in name or tagged != name
    name = re.sub(r'^zz(?=[a-zÀ-ÿ])', '', tagged, flags=re.I)
    if ' ' not in name and name.count('.') >= 2:
        name = name.replace('.', ' ')
    return _release_shape(name, encoded)


_NOISE = re.compile(
    r'(?:FRENCH|FR|VF|VFF|CBZ|CBR|PDF|HYBRID|COMIC|EBOOK|SCAN|DIGITAL|(?:19|20)\d{2}|(?:eBook|FR)-\S+|-\S+)',
    re.I)
_REJECT = re.compile(
    r'\b(?:tomes|volumes|best\s+of|pages?|pack|collection|chapitres?|chapters?)\b'
    r'|\bch\.?\s*\d|\bHS\s*\d|#\s*\d|^C\d{2,3}\b|\d\s*[-–&]\s*T?\d|\+|\bT\d+\b.*\bT\d+\b', re.I)


def _release_shape(original: str, encoded: bool) -> dict[str, Any]:
    """Numbered release-style labels: tags, bracket groups and trailing free text.

    Only an explicit tome marker, or a bare number in an underscore or channel-tagged label
    (ending it, or preceding an underscore-separated title), anchors an album. Bare titles and ranges abstain.
    """
    if re.search(r'[-–]\s*\d{1,3}\.\s*(?:Tome|Volume)\s+\d', original, re.I):
        return {}
    text = re.sub(r'\[[^]]*\]', ' ', original)
    text = re.sub(r'\(\s*((?:T(?:ome)?|Vol(?:ume)?)\.?\s*\d{1,3})\s*\)', r' \1 ', text, flags=re.I)
    kept = ' '.join(text.replace('_', ' ').split())
    text = re.sub(r'\([^)]*\)', ' ', text)
    text = ' '.join(text.split())
    plain = text.replace('_', ' ')
    if not text or len(text) > 500 or _REJECT.search(plain) or re.search(r'Int[ée]grale', plain, re.I):
        return {}
    tome = re.fullmatch(r'(.+?)(?:\s+(?:[-–]\s+)?|\.\s*)(?:T(?:ome)?|Vol(?:ume)?)\.?\s*(\d{1,3})(?:\s+(.*))?', plain, re.I)
    if tome:
        series, number, rest = tome[1], tome[2], tome[3] or ''
        title = re.fullmatch(r'[-–]\s+(.+)', rest)
        title_text = title[1].strip() if title else None
    else:
        # Bare number: trailing release noise is dropped, underscores keep the title apart.
        tokens = text.split(' ')
        while len(tokens) > 1 and _NOISE.fullmatch(tokens[-1]):
            tokens.pop()
        bare = re.fullmatch(r'(.+?)[ _]+(\d{1,3})(?:_+.*)?', ' '.join(tokens))
        if not encoded or not bare or bare[1][-1].isdigit() or bare[1].strip(' _-–') != bare[1].strip() or re.search(r'[-–]\s*$', bare[1]):
            return {}
        series, number, title_text = bare[1].replace('_', ' '), bare[2], None
    series = ' '.join(series.replace('_', ' ').split())
    # Only groups after the series may be dropped: an inner group is a series qualifier.
    if not kept.startswith(series):
        return {}
    if not series or re.search(r'Int[ée]grale', series, re.I) or _REJECT.search(series):
        return {}
    parser = FileNameParser()
    parser.parse_filename(series + ' #' + number + '.cbz')
    if not parser.series or not parser.issue:
        return {}
    result: dict[str, Any] = {'series': parser.series, 'number': parser.issue}
    if title_text:
        result['title'] = title_text
    return result

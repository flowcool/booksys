"""Export the adult files that wait for a name as a review list for `approve-names`."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import csv
import io
from pathlib import Path, PurePosixPath
import re
from typing import Any, TYPE_CHECKING
from unicodedata import normalize

from library import content_screen
from library.candidate_concordance import number as decimal
from library.catalog import Catalog
from library.identification_limit import manual_reason
from library.names import parse_name
from library.primitives import LibraryError
from library.reading_adult import adult_origin
from library.printed_model import words
from library.private_units import CHAPTER, CHAPTER_RANGE, EXTRACT, FULL_ALBUM, IMAGE_COMPILATION
from library.series_evidence import series_name
from library.telegram_paths import ADULT_SCOPES, SCOPES, without_signature

if TYPE_CHECKING:
    from library.operator_names import Publications
    from library.reading import Record

HEADER = ('decision', 'motif', 'nom_actuel', 'nom_final', 'auteur', 'serie', 'tome', 'chapitre', 'titre',
          'note', 'pages', 'asset', 'double_de', 'canal', 'message', 'etat', 'legende')
TO_CHECK = 'A VOIR'
FORMULA = ('=', '+', '-', '@', '\t', '\r')
MAX_CAPTION = 200

Name = tuple[str, str, str, str]  # Series, volume, chapter, title.


class Doubtful(Exception):
    """The label contradicts itself or names something other than one volume or chapter."""


def _accounted(label: str, name: Name) -> bool:
    """Every word of the label is in the name, or is a volume, chapter or number marker."""
    known = set(words(name[0] + ' ' + name[3]).split())
    marker = re.compile(r'(?:t|tome|vol|volume|ch|chapitre|chapter|ep|episode)?0*(\d*)')
    for token in words(label).split():
        match = marker.fullmatch(token)
        if token not in known and (match is None or match[1] not in ('', name[1], name[2])):
            return False
    return True


def parse_label(value: str) -> Name | None:
    """Read one complete name. Return None when the label has no volume or chapter."""
    value = without_signature(normalize('NFC', value)).strip()
    label = value.replace('_', ' ').strip()
    if (FULL_ALBUM.search(words(label)) or EXTRACT.search(label) or IMAGE_COMPILATION.match(words(label))
            or CHAPTER_RANGE.search(label)):
        raise Doubtful
    chapters = list(CHAPTER.finditer(label))
    parsed = parse_name(value)
    if chapters:
        before, after = label[:chapters[0].start()], label[chapters[0].end():]
        title = re.fullmatch(r'\s*(?:[-–—:]\s+(.+))?', after)
        # A number before the chapter can be a volume.
        if len(chapters) > 1 or parsed or title is None or re.search(r'\d[\s –—:.,-]*$', before):
            raise Doubtful
        name = (before.strip(' -–—:.,'), '', str(int(chapters[0][1])), (title[1] or '').strip())
    elif parsed.get('series') and parsed.get('number'):
        if parsed.get('title_suffix_hint'):
            raise Doubtful
        name = (parsed['series'], decimal(parsed['number']) or '', '', parsed.get('title', ''))
    else:
        return None
    if (not series_name(name[0]) or re.search(r'[][(){}]', name[0] + name[3])
            or any(part.startswith(FORMULA) for part in name) or not _accounted(label, name)):
        raise Doubtful
    return name


def propose(labels: Iterable[tuple[str, str]]) -> Name | None:
    """Combine every file name and caption of one file. A conflict gives no proposal."""
    names: list[Name] = []
    silent = []
    for filename, caption in labels:
        stem = PurePosixPath(filename).stem
        parsed = parse_label(stem)
        names += [parsed] if parsed else []
        silent += [] if parsed else [stem]
        described = parse_label(caption) if caption else None
        names += [described] if described else []
    if not names:
        return None
    if len({(words(series), volume, chapter) for series, volume, chapter, _ in names}) > 1:
        raise Doubtful
    titles = {words(name[3]): name[3] for name in reversed(names) if name[3]}
    if len(titles) > 1:
        raise Doubtful
    name = (*names[0][:3], next(iter(titles.values()), ''))
    if not all(_accounted(stem, name) for stem in silent):
        raise Doubtful  # The caption can describe another file.
    return name


def _text(value: str) -> str:
    """Keep a spreadsheet from reading retained text as a formula."""
    value = ' '.join(value.split())
    return "'" + value if value.startswith(FORMULA) else value


def _row(key: str, asset: dict[str, Any], origins: list[dict[str, Any]], publications: Publications,
         listed: dict[str, Record]) -> dict[str, Any]:
    from library.operator_names import FAMILY, METHOD, _kind, _list_record, _place, name_of

    receipts = [origin['telegram'] for origin in origins]
    captions = [receipt.get('caption', '').strip().partition('\n')[0].strip() for receipt in receipts]
    first = receipts[0]
    row = dict.fromkeys(HEADER, '')
    row.update(decision=TO_CHECK, nom_actuel=_text(first['original_name']), pages=str(asset.get('pages') or ''),
               asset=key, canal=next(scope for scope in ADULT_SCOPES if SCOPES[scope][0] == first['channel']),
               message=str(first['message']), legende=_text(captions[0][:MAX_CAPTION]),
               etat=manual_reason(asset) or 'automatic')
    try:
        name = propose((receipt['original_name'], caption) for receipt, caption in zip(receipts, captions))
        if name is None:
            return {**row, 'motif': 'no_number'}
        series, volume, chapter, title = name
        proof = {'method': METHOD, 'kind': _kind(volume, chapter), 'series': series, 'title': title,
                 'volume': volume, 'chapter': chapter, 'family': FAMILY}
        target = name_of(proof).target()
    except (Doubtful, LibraryError):
        return {**row, 'motif': 'doubtful_name'}
    placement = _place({'asset': key, 'proof': proof}, publications, listed)
    if placement.outcome != 'approved':
        return {**row, 'motif': placement.outcome, 'note': _text(placement.path)}
    _list_record(listed, key, proof, target)
    return {**row, 'decision': '', 'motif': 'proposed', 'nom_final': target, 'serie': series,
            'tome': volume, 'chapitre': chapter, 'titre': title}


def export_names(catalog: Catalog, scopes: list[str], output: Path) -> dict[str, Any]:
    """Write a new list. Read the catalogue and the reading journal only."""
    from library.admission import eligible_asset
    from library.operator_names import IDENTIFIED, MAX_LIST_BYTES, _publications

    if not scopes or set(scopes) - set(ADULT_SCOPES):
        raise LibraryError('Name review accepts only the adult Telegram sources')
    publications = _publications(catalog)
    listed: dict[str, Record] = {}
    skipped: Counter[str] = Counter()
    rows = []
    for key in catalog.backend().telegram_assets(scopes):
        state = catalog.working_set('identify', {'assets': [key]}, media=False)
        asset = state['assets'].get(key)
        if asset is None:
            continue
        if content_screen.blocked(state, key):
            skipped['content_screen'] += 1
        elif not eligible_asset(asset):
            skipped['not_eligible'] += 1
        elif (asset.get('work_result') or {}).get('status') in IDENTIFIED:
            skipped['already_identified'] += 1
        elif key in publications.reserved or (asset.get('admission') or {}).get('status', 'holding') != 'holding':
            skipped['already_published'] += 1
        elif (asset.get('reader_selection') or {}).get('duplicate_of'):
            skipped['duplicate_copy'] += 1
        else:
            # Another channel can give the same file another name. Use only the requested sources.
            origins = sorted((origin for origin in content_screen.linked_origins(state, key).values()
                              if origin.get('availability') == 'validated' and origin.get('sha256') == key
                              and adult_origin({'': origin}, scopes=tuple(scopes))), key=lambda origin: origin['telegram']['message'])
            if origins:
                rows.append(_row(key, asset, origins, publications, listed))
            else:
                skipped['bundle_member'] += 1  # `approve-names` needs a direct receipt.
    rows.sort(key=lambda row: (row['canal'], int(row['message'])))
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, HEADER, delimiter=';', lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    raw = stream.getvalue().encode('utf-8-sig')
    if len(raw) > MAX_LIST_BYTES:
        raise LibraryError('Name review list is too large; select fewer sources')
    with output.open('xb') as target:  # Never replace a list that the operator edited.
        target.write(raw)
    return {'output': str(output), 'rows': len(rows), 'reasons': dict(Counter(row['motif'] for row in rows)),
            'skipped': dict(skipped)}

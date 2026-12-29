"""Use retained evidence to classify reading copies and set their ComicInfo rating."""
from __future__ import annotations

from copy import copy
from pathlib import Path
import shutil
from typing import Any, BinaryIO
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile, ZipInfo

from library.primitives import LibraryError, telegram_origin_folder
from library.readers import MAX_ARCHIVE_MEMBERS, MAX_COMICINFO_BYTES, MAX_EXPANDED
from library.telegram_paths import ADULT_SCOPES, ARCHIVE_PREFIX, SCOPES
from library.work_identity import normalized
from library.xmlmetadata import SCHEMA_NS, SCHEMA_PATH, validate_xml

ADULT_RATING = 'Adults Only 18+'
ADULT_GENRES = frozenset(('adulte', 'adultes', 'adult', 'erotique', 'erotisme',
                         'erotic', 'erotica', 'pornographique', 'hentai'))


def adult_metadata(result: dict[str, Any]) -> bool:
    if 'adult' in result.get('field_conflicts', {}):
        return False
    for row in (result.get('classification') or {}).get('provenance', []):
        if row.get('source') != 'bedetheque' or not row.get('url'):
            continue
        field, value = row.get('field'), row.get('value')
        if field == 'adult' and value is True:
            return True
        if field == 'genres' and isinstance(value, list) and any(
                isinstance(label, str) and normalized(label) in ADULT_GENRES for label in value):
            return True
    return False


def adult_origin(origins: dict[str, dict[str, Any]], *,
                 scopes: tuple[str, ...] = ADULT_SCOPES) -> bool:
    for origin in origins.values():
        path, receipt = origin.get('path'), origin.get('telegram')
        if (not isinstance(path, str) or origin.get('source') != 'external:' + path
                or not isinstance(receipt, dict) or 'channel' not in receipt or 'topic' not in receipt):
            continue
        channel, topic = receipt['channel'], receipt['topic']
        for scope in scopes:
            if (channel, topic) != SCOPES[scope]:
                continue
            if path.startswith(ARCHIVE_PREFIX + scope + '/'):
                return True
            message = receipt.get('message')
            if (type(message) is int and message > 0
                    and path.startswith(str(telegram_origin_folder(channel, message)) + '/')):
                return True
    return False


def adult_rating(archive: ZipFile) -> tuple[ZipInfo | None, bytes | None]:
    """Return the ComicInfo member and new XML, or None for an existing exact rating."""
    members = archive.infolist()
    if len(members) > MAX_ARCHIVE_MEMBERS + 1 or sum(item.file_size for item in members) > MAX_EXPANDED + MAX_COMICINFO_BYTES:
        raise LibraryError('Adult reading CBZ exceeds archive limits')
    matches = [item for item in members if item.filename.casefold() == 'comicinfo.xml']
    if len(matches) > 1:
        raise LibraryError('Reading CBZ has multiple ComicInfo files')
    member = matches[0] if matches else None
    if member is None:
        root = ElementTree.Element('ComicInfo')
    else:
        with archive.open(member) as stream:
            data = stream.read(MAX_COMICINFO_BYTES + 1)
        validate_xml(data)
        root = ElementTree.fromstring(data)
    rating = root.find('AgeRating')
    if rating is not None and rating.text == ADULT_RATING:
        return member, None
    if rating is None:
        sequence = ElementTree.parse(SCHEMA_PATH).find(
            "xs:complexType[@name='ComicInfo']/xs:sequence", SCHEMA_NS)
        assert sequence is not None
        order = [element.attrib['name'] for element in sequence]
        later = set(order[order.index('AgeRating') + 1:])
        later.add('GTIN')
        index = next((i for i, element in enumerate(root) if element.tag in later), len(root))
        rating = ElementTree.Element('AgeRating')
        root.insert(index, rating)
    rating.text = ADULT_RATING
    xml = ElementTree.tostring(root, encoding='utf-8', xml_declaration=True)
    validate_xml(xml)
    return member, xml


def has_adult_rating(path: Path) -> bool:
    try:
        with ZipFile(path) as archive:
            return adult_rating(archive)[1] is None
    except (BadZipFile, RuntimeError) as exc:
        raise LibraryError('Invalid adult reading CBZ') from exc


def copy_adult(source: BinaryIO, destination: BinaryIO) -> None:
    try:
        with ZipFile(source) as incoming:
            member, xml = adult_rating(incoming)
            if xml is not None:
                with ZipFile(destination, 'w') as outgoing:
                    outgoing.comment = incoming.comment
                    for item in incoming.infolist():
                        if item is member:
                            outgoing.writestr(copy(item), xml)
                        else:
                            with incoming.open(item) as page, outgoing.open(copy(item), 'w') as target:
                                shutil.copyfileobj(page, target)
                    if member is None:
                        outgoing.writestr('ComicInfo.xml', xml)
                return
        source.seek(0)
        shutil.copyfileobj(source, destination)
    except (BadZipFile, RuntimeError) as exc:
        raise LibraryError('Invalid adult reading CBZ') from exc

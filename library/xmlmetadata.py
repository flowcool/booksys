"""ComicInfo 2.0 export from the local catalogue; upstream MIT XSD validation."""
from __future__ import annotations

import base64
import binascii
import re
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from lxml import etree  # type: ignore[import-untyped]

from library.bibliographic import equivalent_isbn
from library.primitives import LibraryError
from library.readers import MAX_COMICINFO_BYTES
from library.work_identity import normalized

SCHEMA_PATH = Path(__file__).parent / 'schemas/ComicInfo-2.0.xsd'
GTIN_SCHEMA_PATH = SCHEMA_PATH.with_name('ComicInfo-2.1-draft.xsd')
SCHEMA_NS = {'xs': 'http://www.w3.org/2001/XMLSchema'}


def validate_xml(data: bytes) -> Path:
    if len(data) > MAX_COMICINFO_BYTES or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise LibraryError('Unsafe or oversized ComicInfo XML')
    schema_path = SCHEMA_PATH
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        root = etree.fromstring(data, parser)
        gtin = root.find('GTIN')
        if gtin is not None:
            schema_path = GTIN_SCHEMA_PATH
            code = gtin.text or ''
            if not re.fullmatch(r'[0-9]{13}', code) or equivalent_isbn(code) != code:
                raise LibraryError('ComicInfo GTIN is not a canonical checksum-valid ISBN-13')
        schema = etree.XMLSchema(etree.parse(str(schema_path), parser))
        schema.assertValid(root)
    except (etree.XMLSyntaxError, etree.DocumentInvalid) as exc:
        raise LibraryError(f'ComicInfo does not conform to the pinned {schema_path.stem} schema') from exc
    return schema_path


WORK_XML_FIELDS = {'title': 'Title', 'series': 'Series', 'number': 'Number',
    'summary': 'Summary', 'notes': 'Notes', 'author': 'Writer', 'publisher': 'Publisher',
    'genres': 'Genre', 'url': 'Web', 'language': 'LanguageISO', 'age_rating': 'AgeRating',
    'alternate_series': 'AlternateSeries', 'manga': 'Manga'}


@cache
def comicinfo_categories(tag: str) -> frozenset[str]:
    schema = ElementTree.parse(SCHEMA_PATH)
    values = schema.findall(f"xs:simpleType[@name='{tag}']/xs:restriction/xs:enumeration", SCHEMA_NS)
    return frozenset(element.attrib['value'] for element in values)


def source_category(original: ElementTree.Element, tag: str) -> ElementTree.Element | None:
    matches = original.findall(tag)
    if len(matches) != 1:
        return None
    element = matches[0]
    if len(element) or element.attrib or element.text not in comicinfo_categories(tag):
        return None
    return element


def gtin_preserves_rating(original: ElementTree.Element | None) -> bool:
    if original is None:
        return True
    ratings = original.findall('CommunityRating')
    if not ratings:
        return True
    # The 2.1 draft permits one significant fractional digit; 2.0 permits two.
    rating = ratings[-1].text or ''
    return len(rating.strip().partition('.')[2].rstrip('0')) <= 1


def source_comicinfo(asset: dict[str, Any]) -> ElementTree.Element | None:
    encoded = asset.get('source_comicinfo_base64')
    if not encoded:
        return None
    try:
        source = base64.b64decode(encoded, validate=True)
    except (TypeError, ValueError, binascii.Error) as exc:
        raise LibraryError('Invalid source ComicInfo encoding') from exc
    if len(source) > MAX_COMICINFO_BYTES or b'<!DOCTYPE' in source.upper() or b'<!ENTITY' in source.upper():
        raise LibraryError('Unsafe or oversized ComicInfo XML')
    try:
        original = ElementTree.fromstring(source)
    except ElementTree.ParseError as exc:
        raise LibraryError('Invalid source ComicInfo XML') from exc
    if original.tag != 'ComicInfo':
        raise LibraryError('Invalid source ComicInfo root')
    return original


def projected_source_comicinfo(asset: dict[str, Any]) -> ElementTree.Element | None:
    try:
        return source_comicinfo(asset)
    except LibraryError:
        # Discovery may still project this asset. The full writer reports invalid source XML.
        return None


def effective_series(work: dict[str, Any], overrides: dict[str, Any]) -> Any:
    if not work.get('series') or ('series' in work.get('field_conflicts', {}) and 'series' not in overrides):
        return None
    return overrides.get('series', work['series'])


def original_series_count(original: ElementTree.Element | None, series: Any) -> ElementTree.Element | None:
    if original is None or not isinstance(series, str) or not normalized(series, 'series'):
        return None
    titles = original.findall('Series')
    counts = original.findall('Count')
    if len(titles) != 1 or len(counts) != 1 or len(titles[0]) or len(counts[0]) or counts[0].attrib:
        return None
    if not titles[0].text or normalized(titles[0].text, 'series') != normalized(series, 'series'):
        return None
    text = counts[0].text
    number = text.strip(' \t\r\n') if text is not None else ''
    if not re.fullmatch(r'\+?[0-9]+', number):
        return None
    digits = number.lstrip('+0')
    if not digits or len(digits) > 10 or int(digits) > 2147483647:
        return None
    return counts[0]


def work_comicinfo(asset: dict[str, Any], work: dict[str, Any], *, source_count: str | None = None,
                   gtin: str | None = None) -> bytes:
    """Export common work fields while retaining supported source annotations.

    Raw source XML stays in the asset. The strict 2.0 export omits Volume
    and preserves a positive Count from the accepted series only.
    AgeRating accepts exact schema categories. Explicit overrides win.
    Unresolved field conflicts remove stale source values.
    """
    schema_root = ElementTree.parse(SCHEMA_PATH).getroot()
    sequence = schema_root.find("xs:complexType[@name='ComicInfo']/xs:sequence", SCHEMA_NS)
    if sequence is None:
        raise LibraryError('Pinned ComicInfo schema has no field sequence')
    order = [element.attrib['name'] for element in sequence if 'name' in element.attrib]
    elements: dict[str, Any] = {}
    original = source_comicinfo(asset)
    if original is not None:
        for element in original:
            if element.tag in order and element.tag not in ('Volume', 'Count', 'Manga', 'AgeRating'):
                elements[element.tag] = deepcopy(element)
        for tag in ('Manga', 'AgeRating'):
            category = source_category(original, tag)
            if category is not None:
                elements[tag] = deepcopy(category)
    overrides = asset.get('overrides', {})
    if source_count is not None:
        count = ElementTree.Element('Count')
        count.text = source_count
        elements['Count'] = count
    else:
        original_count = original_series_count(original, effective_series(work, overrides))
        if original_count is not None:
            elements['Count'] = deepcopy(original_count)
    for field in work.get('field_conflicts', {}):
        if field not in overrides and field == 'date':
            for tag in ('Year', 'Month', 'Day'):
                elements.pop(tag, None)
        if field not in overrides and field == 'contributors':
            for tag in ('Writer', 'Penciller', 'Inker', 'Colorist', 'Letterer', 'CoverArtist', 'Editor'):
                elements.pop(tag, None)
        if field not in overrides and field in WORK_XML_FIELDS:
            elements.pop(WORK_XML_FIELDS[field], None)
    fields = {**work, **overrides}
    for field in work.get('field_conflicts', {}):
        if field not in overrides:
            fields.pop(field, None)
    roles = {'writer': 'Writer', 'penciller': 'Penciller', 'inker': 'Inker', 'colorist': 'Colorist',
             'letterer': 'Letterer', 'cover_artist': 'CoverArtist', 'editor': 'Editor'}
    if 'date' in fields:
        for tag in ('Year', 'Month', 'Day'):
            elements.pop(tag, None)
        date = str(fields['date']) if fields['date'] is not None else ''
        if re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', date):
            for tag, value in zip(('Year', 'Month', 'Day'), date.split('-')):
                element = ElementTree.Element(tag)
                element.text = str(int(value))
                elements[tag] = element
    contributors = fields.get('contributors')
    if isinstance(contributors, list):
        mapped: dict[str, list[str]] = {}
        for person in contributors:
            if not isinstance(person, dict) or not person.get('name'):
                continue
            for token, role in (('scénario', 'writer'), ('dessin', 'penciller'),
                                ('encre', 'inker'), ('couleur', 'colorist'),
                                ('lettrage', 'letterer')):
                if token in str(person.get('role', '')).casefold():
                    mapped.setdefault(role, []).append(str(person['name']))
        contributors = mapped
    if isinstance(contributors, dict):
        for role, tag in roles.items():
            if contributors.get(role):
                value = contributors[role]
                element = ElementTree.Element(tag)
                element.text = ', '.join(map(str, value)) if isinstance(value, list) else str(value)
                elements[tag] = element
    for field, tag in WORK_XML_FIELDS.items():
        if field not in fields:
            continue
        value = fields[field]
        if field == 'genres':
            if isinstance(value, list):
                value = ', '.join(str(item) for item in value)
            if not value and field not in overrides:
                continue  # An empty classification gives no genre assertion.
        elements.pop(tag, None)
        if value is not None and value != '':
            element = ElementTree.Element(tag)
            element.text = str(value)
            elements[tag] = element
    if asset.get('pages') is not None:
        element = ElementTree.Element('PageCount')
        element.text = str(asset['pages'])
        elements['PageCount'] = element
    for tag in ('Manga', 'AgeRating'):
        category = elements.get(tag)
        if category is not None and category.text not in comicinfo_categories(tag):
            elements.pop(tag)
    root = ElementTree.Element('ComicInfo')
    for tag in order:
        if tag in elements:
            root.append(elements[tag])
    if gtin is not None:
        ElementTree.SubElement(root, 'GTIN').text = gtin
    data = ElementTree.tostring(root, encoding='utf-8', xml_declaration=True)
    validate_xml(data)
    return bytes(data)

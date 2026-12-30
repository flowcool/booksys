"""Convert comic inputs and independently verify the stored CBZ."""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from library.primitives import LibraryError
from library.reader_inputs import FileIdentity, fingerprint, sha256, verify_source_identity
from library.readers import COMIC_SUFFIXES, MAX_CBZ_FILE, READER_POLICY

VERSION = 'booksys-cbz-2'


def build_archive(source: Path, destination: Path, xml: bytes, asset_hash: str, *,
                  source_identity: FileIdentity | None = None,
                  check_capacity: Callable[[], None] = lambda: None) -> dict[str, Any]:
    source, destination = source.absolute(), destination.absolute()
    if source.suffix.lower() not in COMIC_SUFFIXES:
        raise LibraryError('Transform source differs from identified comic asset')
    if any(path.is_symlink() for path in (source, destination, *source.parents, *destination.parents)):
        raise LibraryError('Symlink in transformation paths')
    before = verify_source_identity(source, asset_hash) if source_identity is None else source_identity
    if fingerprint(source) != before:
        raise LibraryError('Transform source changed from identified comic asset')
    if list(destination.iterdir()):
        raise LibraryError('Transformation destination must be empty')
    from library.decode import run
    check_capacity()
    outcome = run('transform', source, {'comicinfo': base64.b64encode(xml).decode()}, destination)
    check_capacity()
    if outcome['status'] != 'validated':
        raise LibraryError('Comic transformation blocked: ' + outcome['reason'])
    if fingerprint(source) != before:
        raise LibraryError('Transformation original changed')
    return {**outcome, 'transform_version': VERSION, 'xml_sha256': hashlib.sha256(xml).hexdigest(),
            'input_sha256': asset_hash, 'source_asset_sha256': asset_hash}


def rewrite_pdf_archive(held: Path, destination: Path, xml: bytes, checksum: str,
                        proof: dict[str, Any], asset_hash: str) -> dict[str, Any] | None:
    if (proof.get('format') != 'pdf' or proof.get('transform_version') != VERSION
            or proof.get('reader_policy') != READER_POLICY or proof.get('source_asset_sha256') != asset_hash
            or proof.get('input_sha256') != asset_hash):
        return None
    from library.decode import run

    try:
        rewritten = run('transform', held, {'comicinfo': base64.b64encode(xml).decode(),
                                           'verified_pdf_cbz': checksum}, destination)
    except (LibraryError, FileNotFoundError):
        return None
    if rewritten['status'] != 'validated':
        return None
    return {**proof, 'xml_sha256': hashlib.sha256(xml).hexdigest(),
            'member_order_sha256': rewritten['member_order_sha256'],
            'tool_versions': {**proof['tool_versions'], **rewritten['tool_versions']}}


def readback_archive(output: Path, outcome: dict[str, Any], *, verified_pages: bool = False) -> FileIdentity:
    """Verify the synced CBZ and retain its digest and in-flight file identity."""
    from library.decode import run

    stamp = fingerprint(output)
    if not 0 < stamp[2] <= MAX_CBZ_FILE:
        raise LibraryError('File size limit or empty generated CBZ')
    parsed = run('readback', output, {'decode_pages': outcome['format'] == 'pdf' and not verified_pages})
    if parsed['status'] != 'validated':
        raise LibraryError(f'CBZ readback could not validate the output: {parsed.get("reason") or parsed["status"]}')
    checks = (
        ('reader_policy', READER_POLICY, 'reader policy'),
        ('page_manifest', outcome['page_manifest'], 'page names or content'),
        ('member_order_sha256', outcome['member_order_sha256'], 'archive member order'),
        ('ancillary_manifest', outcome.get('ancillary_manifest'), 'ancillary files'),
        ('xml_sha256', outcome['xml_sha256'], 'ComicInfo content'),
        ('xml_schema', outcome['tool_versions']['xml_schema'], 'ComicInfo schema'),
        ('schema_sha256', outcome['tool_versions']['schema_sha256'], 'ComicInfo schema checksum'),
    )
    for field, expected, description in checks:
        if parsed.get(field) != expected:
            raise LibraryError(f'CBZ readback mismatch: {description}')
    artifact_hash = sha256(output)
    if fingerprint(output) != stamp:
        raise LibraryError('Generated CBZ changed during readback')
    outcome['artifact_sha256'] = artifact_hash
    del outcome['member_order_sha256']
    return stamp


def transform_archive(source: Path, destination: Path, xml: bytes, asset_hash: str, *,
                      source_identity: FileIdentity | None = None,
                      check_capacity: Callable[[], None] = lambda: None) -> dict[str, Any]:
    outcome = build_archive(source, destination, xml, asset_hash, source_identity=source_identity,
                            check_capacity=check_capacity)
    readback_archive(destination / 'book.cbz', outcome)
    return outcome

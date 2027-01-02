"""Bounded validation in a stage subprocess."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from library.primitives import LibraryError
from library.primitives import now
from library.reader_inputs import SOURCE_UNAVAILABLE_ERRNOS, signature_format

MAX_FILE = 2 * 1024 ** 3
MAX_EXPANDED = 2 * 1024 ** 3
MAX_PAGES = 2000
MAX_ARCHIVE_MEMBERS = MAX_PAGES + 100
MAX_COMICINFO_BYTES = 1024 ** 2
# One generated ComicInfo entry, two filename copies per member, and bounded ZIP64 headers.
MAX_CBZ_FILE = MAX_EXPANDED + MAX_COMICINFO_BYTES + (MAX_ARCHIVE_MEMBERS + 1) * (2 * 65_535 + 128) + 128
READER_POLICY = 'single-comic-4'
GENERIC_ARCHIVE_SUFFIXES = {'.zip': '.cbz', '.rar': '.cbr'}
COMIC_SUFFIXES = frozenset(('.pdf', '.cbz', '.cbr', *GENERIC_ARCHIVE_SUFFIXES))


from library.reader_inputs import sha256 as sha256, fingerprint as fingerprint


def inspect_file(path: Path, *, stable_seconds: float = 2, expected_sha256: str | None = None,
                 barcode: bool = False, publication: bool = False,
                 managed_intake: bool = False) -> dict[str, Any]:
    try:
        path = path.absolute()
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise LibraryError('Symlink in reception path')
        first = fingerprint(path)
        suffix = path.suffix.lower()
        generic_archive = suffix in GENERIC_ARCHIVE_SUFFIXES
        if publication and suffix != '.cbz':
            raise LibraryError('Publication readback requires a CBZ')
        size_limit = MAX_CBZ_FILE if publication else MAX_FILE
        if first[2] == 0 or (first[2] > size_limit and not generic_archive):
            raise LibraryError('File size limit or empty file')
        if suffix not in COMIC_SUFFIXES:
            return {'status': 'pending', 'reason': 'Unsupported or ambiguous suffix', 'reader_policy': READER_POLICY}
        if re.search(r'(?:^|[ ._-])(?:part|pt)[ ._-]?\d+(?:[ ._-]|$)', path.name, re.I):
            return {'status': 'pending', 'reason': 'Multipart representation', 'reader_policy': READER_POLICY}
        time.sleep(stable_seconds)
        if fingerprint(path) != first:
            raise LibraryError('Reception bytes are not stable')
        intake_cbz = False
        if managed_intake and barcode and suffix == '.cbz' and expected_sha256 is None and not publication:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
                intake_cbz = signature_format(handle.read(8)) == '.cbz'
        asset_hash = sha256(path) if not (generic_archive or intake_cbz) else None
        if expected_sha256 is not None and asset_hash is not None and asset_hash != expected_sha256:
            raise LibraryError('Telegram file SHA-256 differs from the receipt')
        from library.decode import run
        operation = 'validate_publication' if publication else 'validate_generic' if generic_archive else 'validate'
        outcome = run(operation, path)
        if outcome.get('status') == 'pending':
            return {**outcome, 'reader_policy': READER_POLICY}
        if outcome.get('reader_policy') != READER_POLICY:
            raise LibraryError('Reader policy differs from controller')
        if outcome.get('status') == 'bundle':
            return outcome
        if generic_archive and outcome.get('status') == 'rejected':
            return outcome
        input_hash = outcome.pop('input_sha256', None)
        if intake_cbz:
            if not isinstance(input_hash, str) or not re.fullmatch('[0-9a-f]{64}', input_hash):
                raise LibraryError('Reader did not return the reception digest')
            asset_hash = input_hash
        if asset_hash is None:
            asset_hash = sha256(path)
            if expected_sha256 is not None and asset_hash != expected_sha256:
                raise LibraryError('Telegram file SHA-256 differs from the receipt')
        if input_hash != asset_hash:
            raise LibraryError('Reader did not inspect the identified reception bytes')
        if barcode and outcome.get('status') == 'validated':
            evidence = scan_barcodes(path, asset_hash, outcome, intake_cbz=intake_cbz)
            if evidence.get('status') == 'rejected':
                raise LibraryError(evidence['reason'])
            outcome['barcode'] = evidence
        if (fingerprint(path) != first or sha256(path) != asset_hash
                or intake_cbz and fingerprint(path) != first):
            raise LibraryError('Reception changed during validation')
        return {**outcome, 'sha256': asset_hash, 'size': first[2]}
    except (LibraryError, OSError, ValueError) as exc:
        if (expected_sha256 is not None and isinstance(exc, OSError)
                and exc.errno in SOURCE_UNAVAILABLE_ERRNOS):
            raise
        return {'status': 'rejected', 'reason': str(exc),
                'reader_policy': None if str(exc) == 'Reader policy differs from controller' else READER_POLICY}


def scan_barcodes(path: Path, asset_hash: str, asset: dict[str, Any], *,
                  intake_cbz: bool = False) -> dict[str, Any]:
    from library.decode import run
    from library.file_pages import BARCODE_METHOD

    operation = 'intake_barcode_pages' if intake_cbz else 'barcode_pages'
    manifest = asset.get('page_manifest', [])
    if intake_cbz and (asset.get('format') != 'cbz' or not manifest or len(manifest) != asset.get('pages')):
        raise LibraryError('Validated CBZ page manifest unavailable')
    try:
        result = run(operation, path, {'format': asset['format'], 'pages': asset['pages'], 'asset_sha256': asset_hash,
                                      'manifest': manifest})
    except (LibraryError, OSError, ValueError):
        result = {'method': BARCODE_METHOD, 'codes': [], 'incomplete': True}
    return {**result, 'asset_sha256': asset_hash, 'scanned_at': now()}

def refresh_intake_barcode(asset: dict[str, Any], result: dict[str, Any]) -> None:
    """A fresh intake scan replaces incomplete evidence and starts its own retry budget."""
    key = result['sha256']
    prior = current_barcode(asset, key)
    fresh = current_barcode(result, key)
    if not fresh or not prior.get('incomplete') or fresh is prior:
        return
    from library.file_evidence import printed_evidence

    retained = prior.get('codes', [])
    codes = retained + [hit for hit in fresh.get('codes', []) if hit not in retained]
    asset['barcode'] = {**fresh, 'codes': codes}
    if codes != retained:
        asset['printed'] = printed_evidence(key, asset['barcode'], [], asset.get('printed'))


def current_barcode(asset: dict[str, Any], asset_id: str) -> dict[str, Any]:
    from library.file_pages import BARCODE_METHOD

    barcode: dict[str, Any] = asset.get('barcode', {})
    return barcode if barcode.get('asset_sha256') == asset_id and barcode.get('method') == BARCODE_METHOD else {}

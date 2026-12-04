"""Verify an explicit duplicate-only edit of a reader-facing CBZ."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TypedDict

from library.primitives import LibraryError
from library.readers import MAX_CBZ_FILE, fingerprint, inspect_file


class RemovedPage(TypedDict):
    name: str
    sha256: str


def compare_duplicates(before: Path, expected_sha256: str, after: Path,
                       corrected_sha256: str) -> list[RemovedPage]:
    original = inspect_file(before, stable_seconds=0, expected_sha256=expected_sha256, publication=True)
    edited = inspect_file(after, stable_seconds=0, expected_sha256=corrected_sha256, publication=True)
    if any(item.get('status') != 'validated' for item in (original, edited)):
        raise LibraryError('Both editions must pass the bounded CBZ reader')
    if any(original.get(key) != edited.get(key) for key in
           ('source_comicinfo_base64', 'ancillary_manifest', 'omitted_ancillary_manifest')):
        raise LibraryError('External reading edit changed non-page content')
    remaining = edited['page_manifest']
    names = {page['name'] for page in remaining}
    prior = original['page_manifest']
    if not remaining or len(remaining) >= len(prior) or [page for page in prior if page['name'] in names] != remaining:
        raise LibraryError('External reading edit is not an unchanged ordered subset of pages')
    kept = {page['sha256'] for page in remaining}
    removed: list[RemovedPage] = [
        {'name': page['name'], 'sha256': page['sha256']} for page in prior if page['name'] not in names
    ]
    if any(page['sha256'] not in kept for page in removed):
        raise LibraryError('Removed pages must have duplicate bytes in the same edition')
    return removed


def snapshot(source: Path, destination: Path, expected_sha256: str) -> tuple[int, int, int, int, int]:
    before = fingerprint(source)
    if not 0 < before[2] <= MAX_CBZ_FILE:
        raise LibraryError('External reading edit exceeds the CBZ size bound')
    checksum = hashlib.sha256()
    remaining = before[2]
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with (os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as current,
          os.fdopen(os.open(destination, flags, 0o600), 'wb') as copy):
        opened = os.fstat(current.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != before:
            raise LibraryError('External reading edit changed before readback')
        while remaining:
            block = current.read(min(1024**2, remaining))
            if not block:
                raise LibraryError('External reading edit shortened during readback')
            copy.write(block)
            checksum.update(block)
            remaining -= len(block)
        copy.flush()
        os.fsync(copy.fileno())
    if checksum.hexdigest() != expected_sha256 or fingerprint(source) != before:
        raise LibraryError('External reading edit changed during readback')
    return before

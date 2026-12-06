"""Physical input identity and dependency errors shared by reader transports."""
from __future__ import annotations

import errno
import hashlib
import os
import stat
from pathlib import Path
from library.primitives import LibraryError

FileIdentity = tuple[int, int, int, int, int]

SOURCE_UNAVAILABLE_ERRNOS = frozenset((errno.ENOENT, errno.EACCES, errno.ESTALE, errno.ENOTDIR, errno.EIO))


def signature_format(header: bytes) -> str | None:
    if header.startswith(b'%PDF-'):
        return '.pdf'
    if header.startswith(b'PK\x03\x04'):
        return '.cbz'
    if header.startswith(b'Rar!\x1a\x07'):
        return '.cbr'
    return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        while data := handle.read(1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def fingerprint(path: Path) -> FileIdentity:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise LibraryError('Not a regular file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify_source_identity(path: Path, checksum: str, retained: object = None) -> FileIdentity:
    """Use a digest tied to the exact intake identity, or verify the source once."""
    before = fingerprint(path)
    if retained not in (before, list(before)) and (sha256(path) != checksum or fingerprint(path) != before):
        raise LibraryError('Origin bytes changed')
    return before


def same_file_identity(expected: object, current: list[int]) -> bool:
    """Compare retained fingerprints at the same path across a remount."""
    return isinstance(expected, list) and len(expected) == len(current) == 5 and expected[1:] == current[1:]

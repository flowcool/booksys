"""Compare CBZ page images in reading order."""
from __future__ import annotations

import io
import warnings
from bisect import bisect_left
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TypedDict

from PIL import Image, ImageStat

from library.primitives import LibraryError
from library.reader_inputs import fingerprint

SAME_ALBUM_THRESHOLD = 0.80


class PageImage(TypedDict):
    width: int
    height: int
    hash: str | None


def read_page_images(path: Path) -> list[PageImage]:
    """Return page dimensions and hex hashes, with null for low-contrast pages."""
    from library.reader_worker import PAGE_SUFFIXES, inspect_archive

    pages: dict[str, PageImage] = {}

    def hash_member(name: str, data: bytes) -> None:
        if PurePosixPath(name).suffix.lower() not in PAGE_SUFFIXES:
            return
        with warnings.catch_warnings(), io.BytesIO(data) as stream:
            warnings.simplefilter('error')
            with Image.open(stream) as image:
                if image.format not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                    raise LibraryError('Misleading image suffix')
                image.verify()
            stream.seek(0)
            with Image.open(stream) as image:
                width, height = image.size
                image.draft('L', (72, 72))
                with image.convert('L') as grey, grey.resize((9, 8), Image.Resampling.BOX) as sample:
                    digest = _gradient_hash(sample)
        pages[name] = {'width': width, 'height': height, 'hash': digest}

    before = fingerprint(path)
    inspected = inspect_archive(path, '.cbz', sink=hash_member, decode_pages=False)
    if inspected['status'] != 'validated':
        raise LibraryError(inspected['reason'])
    if fingerprint(path) != before:
        raise LibraryError('Scan changed during comparison')
    return [pages[entry['name']] for entry in inspected['page_manifest']]


def _gradient_hash(sample: Image.Image) -> str | None:
    if ImageStat.Stat(sample).stddev[0] < 12:
        return None
    pixels = sample.tobytes()
    bits = 0
    for row_start in range(0, len(pixels), 9):
        for i in range(row_start, row_start + 8):
            bits = (bits << 1) | (pixels[i] > pixels[i + 1])
    return f'{bits:016x}'


def match_share(left: Sequence[PageImage], right: Sequence[PageImage]) -> float:
    """Return the ordered match share, or zero with too few usable pages."""
    left_hashes = [int(digest, 16) for page in left if (digest := page['hash']) is not None]
    right_hashes = [int(digest, 16) for page in right if (digest := page['hash']) is not None]
    if min(len(left_hashes), len(right_hashes)) < 4:
        return 0.0

    # Keep the earliest right-page end for each chain length. Walk backwards
    # so a chain cannot use the current left page twice.
    chain_ends: list[int] = []
    for left_hash in left_hashes:
        for index in range(len(right_hashes) - 1, -1, -1):
            if (left_hash ^ right_hashes[index]).bit_count() > 10:
                continue
            length = bisect_left(chain_ends, index)
            if length == len(chain_ends):
                chain_ends.append(index)
            else:
                chain_ends[length] = index
    return len(chain_ends) / max(len(left_hashes), len(right_hashes))

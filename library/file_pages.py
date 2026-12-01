"""Read a bounded selection from a validated comic inside the reader process."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import subprocess
from typing import Any, Iterator
import zipfile

from PIL import Image, ImageOps

from library.bibliographic import isbn13
from library.primitives import LibraryError

MAX_BYTES = 64 * 1024**2
MAX_PIXELS = 45_000_000
BARCODE_METHOD = 'ean13-zxing-3.0.0-boundary-v1'


def boundary(count: int) -> list[int]:
    return sorted(set(range(1, min(count, 2) + 1)) | set(range(max(1, count - 2), count + 1)))


def selected_pages(path: Path, format: str, manifest: list[dict[str, Any]],
                   pages: list[int]) -> Iterator[tuple[int, str, bytes]]:
    if format == 'pdf':
        for page in pages:
            data = subprocess.run(['pdftoppm', '-q', '-f', str(page), '-l', str(page),
                                   '-scale-to', '2400', '-singlefile', '-png', str(path)],
                                  timeout=35, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  check=True).stdout
            if not 0 < len(data) <= MAX_BYTES:
                raise LibraryError('PDF evidence page exceeds byte limit')
            yield page, f'PDF page {page}', data
        return

    if format == 'cbz':
        archive: Any = zipfile.ZipFile(path)
    elif format == 'cbr':
        import rarfile  # type: ignore[import-untyped]

        rarfile.USE_EXTRACT_HACK = False
        archive = rarfile.RarFile(path)
    else:
        raise LibraryError('Unsupported evidence archive format')
    with archive:
        for page in pages:
            entry = manifest[page - 1]
            if not 0 < entry['size'] <= MAX_BYTES:
                raise LibraryError('Evidence member exceeds byte limit')
            with archive.open(entry['name']) as stream:
                data = stream.read(entry['size'] + 1)
            if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
                raise LibraryError('Evidence member differs from the validated page')
            yield page, entry['name'], data


def raster(data: bytes, pixels: int) -> Image.Image:
    with Image.open(io.BytesIO(data)) as original:
        if original.width * original.height > MAX_PIXELS:
            raise LibraryError('Evidence page exceeds pixel limit')
        image = ImageOps.exif_transpose(original).convert('RGB')
    image.thumbnail((pixels, pixels), Image.Resampling.LANCZOS)
    return image


def barcode_hits(data: bytes, page: int, member: str) -> list[dict[str, Any]]:
    import zxingcpp  # type: ignore[import-not-found]

    image = raster(data, 2600)
    # Match the pilot's JPEG preparation before decoding.
    jpeg = io.BytesIO()
    image.save(jpeg, 'JPEG', quality=91)
    jpeg.seek(0)
    with Image.open(jpeg) as prepared:
        hits = zxingcpp.read_barcodes(prepared, formats=zxingcpp.BarcodeFormat.EAN13,
                                     try_rotate=True, try_downscale=True, try_invert=True)
    return [{'ean': hit.text, 'isbn': isbn13(hit.text), 'page': page, 'member': member,
             'position': str(hit.position)} for hit in hits if hit.valid]

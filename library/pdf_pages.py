"""PDF pages extracted by Poppler, with JPEG rendering as a fallback."""
from __future__ import annotations

from collections import Counter
import hashlib
import math
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable

import pikepdf

from library.primitives import LibraryError
from library.readers import MAX_EXPANDED, MAX_PAGES

PDF_IMAGE_EXTRACTION_TIMEOUT = 600
RESOLUTION = 150.0
# The readback refuses 100 million pixels. JPEG refuses a side of 65,536 pixels.
MAX_PIXELS = 99_000_000
MAX_SIDE = 65_000
# Only retain formats accepted by CBZ readback; render other PDF image formats.
IMAGE_SUFFIXES = ('.jpg', '.png')


def run_poppler(argv: list[str], *, step: str, timeout: int) -> bytes:
    """Keep the tool, operation and safe error category without logging PDF data."""
    tool = argv[0]
    with tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(argv, timeout=timeout, stdout=subprocess.PIPE, stderr=errors, check=False)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f'{tool} timed out after {timeout} seconds during {step}') from None
        except FileNotFoundError:
            raise LibraryError(f'{tool} executable not found during {step}') from None
        if result.returncode == 0:
            return result.stdout
        errors.seek(0)
        diagnostic = errors.read(8192).lower()
    # Poppler can echo input paths and PDF-controlled strings. Copy only known categories.
    causes = (
        (b'incorrect password', 'incorrect password'),
        (b'out of memory', 'out of memory'),
        (b'no space left', 'output storage full'),
        (b'permission denied', 'permission denied'),
        (b"couldn't open file", 'could not open input'),
        (b'could not write image', 'could not write image'),
        (b'syntax error', 'PDF syntax error'),
    )
    cause = next((label for marker, label in causes if marker in diagnostic), '')
    exit_status = f'exit code {result.returncode}' if result.returncode > 0 else f'signal {-result.returncode}'
    message = f'{tool} failed during {step} ({exit_status})'
    raise LibraryError(f'{message}: {cause}' if cause else message)


def inspect_pdf(path: Path) -> dict[str, Any]:
    with pikepdf.open(path) as pdf:
        count = len(pdf.pages)
    if not 0 < count <= MAX_PAGES:
        raise LibraryError('Empty PDF or page count limit')
    return {'status': 'validated', 'format': 'pdf', 'pages': count, 'embedded': {}}


def page_size(page: pikepdf.Page) -> tuple[float, float]:
    left, bottom, right, top = (float(value) for value in page.mediabox)
    return abs(right - left), abs(top - bottom)


def single_image_page(page: pikepdf.Page) -> bool:
    """Whether the page only draws one upright image that fills it. Its image file is then the page."""
    if any(page.obj.get(key) for key in ('/Annots', '/Rotate', '/CropBox')):
        return False
    width, height = page_size(page)
    across, up, x, y = 1.0, 1.0, 0.0, 0.0  # The current scale and origin.
    saved: list[tuple[float, ...]] = []
    drawn: list[tuple[float, ...]] = []
    for step in pikepdf.parse_content_stream(page):
        operands, name = step.operands, str(step.operator)
        if name == 'q':
            saved.append((across, up, x, y))
        elif name == 'Q' and saved:
            across, up, x, y = saved.pop()
        elif name == 'cm':
            a, b, c, d, e, f = (float(value) for value in operands)
            if b or c:
                return False
            across, up, x, y = across * a, up * d, x + across * e, y + up * f
        elif name == 'Do':
            image = page.resources['/XObject'][str(operands[0])]
            if image.get('/Subtype') != '/Image' or any(
                    key in image for key in ('/ImageMask', '/Mask', '/SMask', '/Decode')):
                return False
            drawn.append((across, up, x, y))
        elif name not in ('w', 'G', 'g', 'RG', 'rg'):
            return False
    left, bottom = float(page.mediabox[0]), float(page.mediabox[1])
    return len(drawn) == 1 and all(abs(actual - expected) <= 0.01 * size for actual, expected, size in zip(
        drawn[0], (width, height, left, bottom), (width, height, width, height)))


def extraction_ranges(path: Path, count: int) -> list[tuple[int, int]]:
    """Page ranges whose image files can be the pages. The list decodes no image, extraction decodes them all.

    A web page printed to PDF repeats one long image on many pages. Its extraction takes minutes and gives no page.
    """
    listing = run_poppler(['pdfimages', '-list', str(path)], step='listing PDF images', timeout=60)
    rows = [line.split() for line in listing.decode('ascii', 'replace').splitlines()[2:]]
    pages = [int(row[0]) for row in rows]
    objects = [row[10] for row in rows if row[10] != '[inline]']
    if pages == list(range(1, count + 1)) and len(objects) == len(set(objects)):
        return [(1, count)]
    single = {page for page, images in Counter(pages).items() if images == 1}
    ranges: list[tuple[int, int]] = []
    with pikepdf.open(path) as pdf:
        for page in sorted(single):
            if not single_image_page(pdf.pages[page - 1]):
                continue
            if ranges and ranges[-1][1] == page - 1:
                ranges[-1] = (ranges[-1][0], page)
            else:
                ranges.append((page, page))
    return ranges


def render_pdf_page(path: Path, index: int) -> bytes:
    with pikepdf.open(path) as pdf:
        width, height = page_size(pdf.pages[index - 1])
    resolution = RESOLUTION
    if width and height:
        resolution = min(RESOLUTION, 72 * MAX_SIDE / max(width, height),
                         72 * math.sqrt(MAX_PIXELS / (width * height)))
    return run_poppler(['pdftoppm', '-r', f'{resolution:g}', '-jpeg', '-jpegopt', 'quality=90',
        '-f', str(index), '-l', str(index), '-singlefile', str(path)],
        step=f'rendering PDF page {index}', timeout=300)


def convert_pdf_pages(path: Path, sink: Callable[[str, bytes], None],
                      *, indices: list[int] | None = None) -> dict[str, Any]:
    count = inspect_pdf(path)['pages']
    wanted = indices if indices is not None else list(range(1, count + 1))
    if not wanted or wanted != sorted(set(wanted)) or any(type(i) is not int or not 1 <= i <= count for i in wanted):
        raise LibraryError('Invalid PDF page selection')
    manifest = []
    expanded = 0
    with tempfile.TemporaryDirectory() as directory:
        prefix = Path(directory) / 'img'
        for first, last in extraction_ranges(path, count):
            run_poppler(['pdfimages', '-all', '-p', '-f', str(first), '-l', str(last), str(path), str(prefix)],
                        step='extracting PDF images', timeout=PDF_IMAGE_EXTRACTION_TIMEOUT)
        # Poppler names each file img-<page>-<number>.
        images = list(Path(directory).iterdir())
        by_page: dict[int, list[Path]] = {}
        for image in images:
            by_page.setdefault(int(image.stem.split('-')[1]), []).append(image)
        extracted = {page: files[0] for page, files in by_page.items()
                     if len(files) == 1 and files[0].suffix in IMAGE_SUFFIXES}
        if len(extracted) != count or len(images) != count:
            with pikepdf.open(path) as pdf:
                extracted = {page: image for page, image in extracted.items()
                             if single_image_page(pdf.pages[page - 1])}
        for index in wanted:
            if index in extracted:
                image = extracted[index]
                data, extension = image.read_bytes(), image.suffix
            else:
                data, extension = render_pdf_page(path, index), '.jpg'
            expanded += len(data)
            if expanded > MAX_EXPANDED:
                raise LibraryError('PDF converted output size limit')
            name = f'{index:06d}{extension}'
            sink(name, data)
            manifest.append({'name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)})
    return {'status': 'validated', 'format': 'pdf', 'pages': len(wanted), 'page_manifest': manifest,
            'ancillary_manifest': {}, 'tool_versions': {'pikepdf': pikepdf.__version__}}

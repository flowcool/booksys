"""PDF pages extracted by Poppler, with JPEG rendering as a fallback."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable

import pikepdf

from library.primitives import LibraryError
from library.readers import MAX_EXPANDED, MAX_PAGES

PDF_IMAGE_EXTRACTION_TIMEOUT = 600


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


def render_pdf_page(path: Path, index: int) -> bytes:
    return run_poppler(['pdftoppm', '-r', '150', '-jpeg', '-jpegopt', 'quality=90',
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
        run_poppler(['pdfimages', '-all', str(path), str(prefix)],
                    step='extracting PDF images', timeout=PDF_IMAGE_EXTRACTION_TIMEOUT)
        images = sorted(Path(directory).iterdir())
        extracted = len(images) == count and all(p.suffix in ('.jpg', '.png', '.jp2', '.tif') for p in images)
        for index in wanted:
            if extracted:
                image = images[index - 1]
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

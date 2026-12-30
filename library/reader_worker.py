"""Internal decode entry point. Never extract or execute archive contents."""
from __future__ import annotations

import io
import base64
import json
import hashlib
import os
import resource
import re
import stat
import struct
import sys
import warnings
import zipfile
import subprocess
import platform
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from xml.etree import ElementTree

from PIL import Image

from library.primitives import LibraryError
from library.reader_inputs import fingerprint, sha256, signature_format
from library.readers import (MAX_ARCHIVE_MEMBERS, MAX_COMICINFO_BYTES, MAX_EXPANDED,
                             MAX_FILE, MAX_PAGES, READER_POLICY)

MAX_MEMBER = 64 * 1024 ** 2
ZIP64_SENTINEL = 0xffff
PAGE_SUFFIXES = frozenset(('.jpg', '.jpeg', '.png', '.webp', '.gif'))
MULTIPLE_IMAGE_GROUPS = 'Multiple image groups: possible multi-work archive'
# rarfile 4.5 decodes comments (at most 256 KiB) through a temporary RAR.
RAR_COMMENT_SCRATCH = 1024 ** 2
# Reject images above 100 million decoded pixels (about 400 MB as RGBA) before retaining their pixels; the decoder address space is 1.5 GiB.
Image.MAX_IMAGE_PIXELS = 100_000_000


class PendingFile(LibraryError):
    """A recognized representation outside the V1 single-work scope."""


def metadata(data: bytes) -> dict[str, str]:
    if len(data) > MAX_COMICINFO_BYTES or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise LibraryError('Unsafe or oversized XML')
    root = ElementTree.fromstring(data)
    if root.tag != 'ComicInfo':
        raise LibraryError('Unknown embedded metadata schema')
    fields = ('Title', 'Series', 'Number', 'Volume', 'Writer', 'Penciller', 'Publisher',
              'Year', 'LanguageISO', 'ISBN', 'GTIN', 'Genre', 'AgeRating', 'Summary', 'Web',
              'EditionDate', 'EditionRevision')
    return {key: str(root.findtext(key)) for key in fields if root.findtext(key)}


def is_macos_metadata(path: PurePosixPath) -> bool:
    return '__MACOSX' in path.parts[:-1] or path.name.startswith('._')


def member(name: str, path: PurePosixPath, data: bytes, output: dict[str, Any], *, decode_pages: bool) -> None:
    if path.name == '.picasa.ini':
        if len(data) > 64 * 1024:
            raise LibraryError('Oversized Picasa ancillary file')
        output.setdefault('ignored_ancillary', []).append(name)
        return
    # Ignore text notes and one thumbnail database of any name (20 archives of one series carry '<series> - NN - NNN.db').
    if path.suffix.lower() in ('.txt', '.nfo', '.sfv', '.url', '.csv', '.csv#') and len(data) <= 64 * 1024:
        output.setdefault('ignored_ancillary', []).append(name)
        return
    if path.suffix.lower() == '.db' and len(data) <= 4 * 1024**2:
        if any(PurePosixPath(n).suffix.lower() == '.db' for n in output.get('ignored_ancillary', [])):
            raise LibraryError('Several ancillary database files')
        output.setdefault('ignored_ancillary', []).append(name)
        return
    if path.name == 'ComicInfo.xml':
        if output['embedded']:
            raise LibraryError('Several ComicInfo records')
        output['embedded'] = metadata(data)
        output['source_comicinfo_base64'] = base64.b64encode(data).decode('ascii')
    elif path.suffix.lower() in PAGE_SUFFIXES:
        if decode_pages:
            with warnings.catch_warnings():
                warnings.simplefilter('error')
                with Image.open(io.BytesIO(data)) as image:
                    if image.format not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
                        raise LibraryError('Misleading image suffix')
                    image.verify()
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    if not output.get('cover'):
                        image.thumbnail((320, 480))
                        cover = io.BytesIO()
                        image.convert('RGB').save(cover, format='PNG')
                        output['cover'] = base64.b64encode(cover.getvalue()).decode('ascii')
        output['pages'] += 1
        output['folders'].add(str(path.parent))
    else:
        if path.suffix.lower() in ('.pdf', '.zip', '.rar', '.cbz', '.cbr'):
            raise PendingFile('Nested container or multi-work batch')
        raise LibraryError('Nested container or unauthorized archive content')


def chapter_order(folders: set[PurePosixPath]) -> dict[str, int] | None:
    if len(folders) <= 1:
        return {}
    ordered = {}
    for folder in folders:
        match = re.fullmatch(r'(?:chapitre|chapter)[ _.-]+([0-9]+)', folder.name, re.I)
        if not match:
            return None
        ordered[str(folder)] = int(match.group(1))
    numbers = set(ordered.values())
    if (len({folder.parent for folder in folders}) != 1 or len(numbers) != len(folders)
            or max(numbers) - min(numbers) + 1 != len(numbers)):
        return None
    return ordered


def generic_image_folders(names: Iterable[str]) -> set[PurePosixPath]:
    folders = set()
    for name in names:
        path = PurePosixPath(name)
        if is_macos_metadata(path):
            continue
        if path.suffix.lower() in ('.pdf', '.cbz', '.cbr', '.zip', '.rar'):
            return set()
        if path.suffix.lower() in PAGE_SUFFIXES:
            folders.add(path.parent)
    return folders


def generic_image_archive(path: Path, real: str | None) -> set[PurePosixPath]:
    """Read member names only. Defer complete comics and nested containers to bundle intake."""
    from library.bundle_worker import MAX_SOURCE

    if path.stat().st_size > MAX_SOURCE:
        return set()
    if real == '.cbz':
        with zipfile.ZipFile(path) as archive:
            return generic_image_folders(entry.filename for entry in archive.infolist() if not entry.is_dir())
    if real == '.cbr':
        import rarfile  # type: ignore[import-untyped]

        with rarfile.RarFile(path) as archive:
            return generic_image_folders(entry.filename for entry in archive.infolist() if not entry.is_dir())
    return set()


def _single_disk_zip64(handle: BinaryIO, end: int) -> bool:
    locator_offset = end - 20
    if locator_offset < 0:
        return False
    handle.seek(locator_offset)
    locator = handle.read(20)
    if not locator.startswith(b'PK\x06\x07'):
        return False
    disk, record_offset, disks = struct.unpack_from('<IQI', locator, 4)
    if disk or disks != 1:
        raise PendingFile('Multipart ZIP')

    fixed_offset = locator_offset - 56
    if record_offset > fixed_offset:
        raise LibraryError('Invalid ZIP64 end record offset')
    handle.seek(record_offset)
    record = handle.read(56)
    if not record.startswith(b'PK\x06\x06') and record_offset != fixed_offset:
        # A prepended stub can make offsets relative to the start of the ZIP.
        handle.seek(fixed_offset)
        record = handle.read(56)
    if not record.startswith(b'PK\x06\x06'):
        raise LibraryError('Missing ZIP64 end record')
    disk, directory_disk, on_disk, total = struct.unpack_from('<IIQQ', record, 16)
    if disk or directory_disk or on_disk != total:
        raise PendingFile('Multipart ZIP')
    return True


def inspect_archive(path: Path, suffix: str, *, sink: Callable[[str, bytes], None] | None = None,
                    publication: bool = False, decode_pages: bool = True) -> dict[str, Any]:
    output: dict[str, Any] = {'embedded': {}, 'pages': 0, 'folders': set()}
    expanded = 0
    count = 0
    seen: set[str] = set()
    output['page_manifest'] = []
    output['ancillary_manifest'] = {}
    output['omitted_ancillary_manifest'] = {}
    def consume(name: str, data: bytes) -> None:
        if name.casefold() in seen:
            raise LibraryError('Duplicate or case-ambiguous archive member')
        seen.add(name.casefold())
        member_path = PurePosixPath(name)
        if member_path.is_absolute() or '..' in member_path.parts or '\\' in name or ':' in name:
            raise LibraryError('Unsafe archive path')
        if not publication and is_macos_metadata(member_path):
            return
        before = output['pages']
        member(name, member_path, data, output, decode_pages=decode_pages)
        if publication and name == 'ComicInfo.xml':
            from library.xmlmetadata import validate_xml

            schema = validate_xml(data)
            output['xml_sha256'] = hashlib.sha256(data).hexdigest()
            output['xml_schema'] = schema.stem
            output['schema_sha256'] = sha256(schema)
        if output['pages'] > before:
            output['page_manifest'].append({'name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)})
        elif member_path.name == '.picasa.ini':
            output['omitted_ancillary_manifest'][name] = hashlib.sha256(data).hexdigest()
        elif member_path.name != 'ComicInfo.xml':
            output['ancillary_manifest'][name] = hashlib.sha256(data).hexdigest()
        if sink and member_path.name not in ('ComicInfo.xml', '.picasa.ini'):
            sink(name, data)
    if suffix == '.cbz':
        with path.open('rb') as handle:
            tail_offset = max(0, path.stat().st_size - 65557)
            handle.seek(tail_offset)
            tail = handle.read(65557)
            end = tail.rfind(b'PK\x05\x06')
            if end < 0 or end + 22 > len(tail):
                raise LibraryError('Missing ZIP end record')
            disk, directory_disk, on_disk, total = struct.unpack_from('<HHHH', tail, end + 4)
            if disk not in (0, ZIP64_SENTINEL) or directory_disk not in (0, ZIP64_SENTINEL):
                raise PendingFile('Multipart ZIP')
            single_disk_zip64 = _single_disk_zip64(handle, tail_offset + end)
            if not single_disk_zip64 and (disk or directory_disk):
                raise PendingFile('Multipart ZIP')
            if on_disk != total and (not single_disk_zip64 or ZIP64_SENTINEL not in (on_disk, total)):
                raise PendingFile('Multipart ZIP')
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if publication:
                output['member_order_sha256'] = hashlib.sha256(json.dumps(archive.namelist()).encode()).hexdigest()
            member_limit = MAX_ARCHIVE_MEMBERS + (1 if publication else 0)
            if len(entries) > member_limit:
                raise LibraryError('Archive member count limit')
            for entry in entries:
                if entry.volume and not (single_disk_zip64 and entry.volume == ZIP64_SENTINEL):
                    raise PendingFile('Multipart ZIP')
                mode = entry.external_attr >> 16
                if stat.S_ISLNK(mode) or entry.flag_bits & 1:
                    raise LibraryError('Encrypted archive or symlink')
                if entry.is_dir():
                    if '..' in PurePosixPath(entry.filename).parts:
                        raise LibraryError('Unsafe archive directory')
                    continue
                # The generated metadata entry is bounded independently by metadata().
                if not publication or entry.filename != 'ComicInfo.xml':
                    expanded += entry.file_size
                if entry.file_size > MAX_MEMBER or expanded > MAX_EXPANDED:
                    raise LibraryError('Archive expansion limit')
                consume(entry.filename, archive.read(entry))
    else:
        import rarfile
        rarfile.UNRAR_TOOL = os.environ.get('BOOKSYS_UNRAR', 'unrar')
        rarfile.USE_EXTRACT_HACK = False
        rarfile.tool_setup(unrar=True, unar=False, bsdtar=False, sevenzip=False, sevenzip2=False)
        try:
            with rarfile.RarFile(path) as archive:
                if archive.needs_password():
                    raise LibraryError('Encrypted RAR')
                if len(archive.volumelist()) != 1:
                    raise PendingFile('Multipart RAR')
                if any(x.flags & (rarfile.RAR_FILE_SPLIT_BEFORE | rarfile.RAR_FILE_SPLIT_AFTER)
                       for x in archive.infolist()):
                    raise PendingFile('Multipart RAR')
                entries = archive.infolist()
                for entry in entries:
                    count += 1
                    if count > MAX_ARCHIVE_MEMBERS or entry.is_symlink() or entry.file_redir:
                        raise LibraryError('RAR count limit or links')
                    if entry.is_dir():
                        continue
                    if not entry.is_file() or entry.file_size > MAX_MEMBER:
                        raise LibraryError('RAR member type or size limit')
                    expanded += entry.file_size
                    if expanded > MAX_EXPANDED:
                        raise LibraryError('RAR expansion limit')
                # One sequential UnRAR process avoids decoding each solid block
                # once per page. UnRAR validates CRCs and writes only to stdout.
                process = subprocess.Popen([rarfile.UNRAR_TOOL, 'p', '-inul', '-p-', '--', str(path)],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    assert process.stdout is not None
                    for entry in entries:
                        if entry.is_dir():
                            continue
                        data = process.stdout.read(entry.file_size)
                        if len(data) != entry.file_size:
                            raise LibraryError('RAR member length mismatch')
                        consume(entry.filename, data)
                    if process.stdout.read(1):
                        raise LibraryError('UnRAR returned more data than the declared member sizes')
                    if (code := process.wait(timeout=10)) != 0:
                        raise LibraryError(f'UnRAR failed archive validation (status {code})')
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
        except rarfile.NeedFirstVolume as exc:
            raise PendingFile('Multipart RAR') from exc
    if not output['pages'] or output['pages'] > MAX_PAGES:
        raise LibraryError('Empty archive or page count limit')
    chapter_numbers = chapter_order({PurePosixPath(folder) for folder in output['folders']})
    if chapter_numbers is None:
        return {'status': 'pending', 'reason': MULTIPLE_IMAGE_GROUPS}
    if chapter_numbers:
        output['layout'] = 'single-volume-numbered-chapters'

    names = [entry['name'] for entry in output['page_manifest']]
    def natural(name: str) -> tuple[Any, ...]:
        page = PurePosixPath(name)
        value = page.name if chapter_numbers else name
        parts = tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r'(\d+)', value))
        return (chapter_numbers[str(page.parent)], *parts) if chapter_numbers else parts
    ordered_names: dict[tuple[Any, ...], str] = {}
    for name in names:
        key = natural(name)
        if key in ordered_names:
            raise PendingFile('Ambiguous page naming/order: ' +
                repr(ordered_names[key])[:180] + ' and ' + repr(name)[:180])
        ordered_names[key] = name
    output['page_manifest'].sort(key=lambda entry: natural(entry['name']))
    del output['folders']
    return {'status': 'validated', 'format': suffix[1:], **output}


from library.pdf_pages import inspect_pdf, render_pdf_page


def main() -> None:
    path, original_suffix = Path(sys.argv[1]), sys.argv[2]
    operation = sys.argv[3]
    work = Path(sys.argv[4])
    if operation in ('barcode_pages', 'intake_barcode_pages', 'printed_pages'):
        from booksys_core.diagnostics import exception_details
        from library.file_pages import BARCODE_METHOD, barcode_hits, boundary, raster, selected_pages

        request = json.load(sys.stdin)
        intake_cbz = operation == 'intake_barcode_pages'
        manifest = request['manifest']
        if not intake_cbz and sha256(path) != request['asset_sha256']:
            raise LibraryError('Evidence asset hash drift')
        codes = []
        images = []
        incomplete = False
        issue = ''
        barcodes = operation != 'printed_pages'
        pages = boundary(request['pages']) if barcodes else list(range(1, min(2, request['pages']) + 1))
        try:
            for page, name, data in selected_pages(path, request['format'], manifest, pages, barcode=barcodes):
                try:
                    if barcodes:
                        codes.extend(barcode_hits(data, page, name))
                    else:
                        raster(data, 1568).save(work / f'{page}.jpg', 'JPEG', quality=85)
                        images.append({'page': page, 'member': name, 'source_sha256': hashlib.sha256(data).hexdigest()})
                except (LibraryError, OSError, ValueError, RuntimeError) as exc:
                    incomplete = True
                    if not issue:
                        details = exception_details(exc)
                        issue = f'Page {page}: {details.get("message") or details["exception_type"]}'
        except (LibraryError, KeyError, ValueError, TypeError, zipfile.BadZipFile):
            if not intake_cbz:
                raise
            print(json.dumps({'status': 'rejected', 'reason': 'Intake barcode pages differ from the validated CBZ manifest'}))
            return
        print(json.dumps({'status': 'extracted', 'images': images, 'incomplete': incomplete, 'issue': issue}
                         if operation == 'printed_pages' else
                         {'method': BARCODE_METHOD, 'codes': codes, 'incomplete': incomplete}))
        return
    if operation == 'cover_compare':
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        result: dict[str, Any] = {'status': 'pending', 'cover_reason': 'unreadable_image'}
        try:
            from library.cover_sift import similarity
            original = path.read_bytes()
            request = json.loads(sys.stdin.buffer.read(8 * 1024**2))
            reference = base64.b64decode(request['reference'], validate=True)
            if len(original) > MAX_MEMBER or len(reference) > 5 * 1024**2:
                raise ValueError('Cover byte limit exceeded')
            result = {'status': 'compared', **similarity(original, reference),
                      'input_sha256': hashlib.sha256(original).hexdigest(),
                      'reference_sha256': hashlib.sha256(reference).hexdigest()}
        except Exception:
            pass  # Resource failure or invalid input is review, never archive rejection.
        print(json.dumps(result, allow_nan=False))
        return
    if operation == 'bundle':
        request = json.loads(sys.stdin.buffer.read(2 * 1024**2))
        from library.bundle_worker import main as worker
        sys.argv = [sys.argv[0], str(path), str(work), *request.get('parts', [])]
        worker()
        return
    transform = operation == 'transform'
    readback = operation == 'readback'
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    output: dict[str, Any]
    file_hash = hashlib.sha256()
    try:
        cover = json.loads(sys.stdin.buffer.read(2 * 1024**2)) if operation == 'first_page' else {}
        source_identity = cover.get('source_identity')
        if source_identity is not None and list(fingerprint(path)) != source_identity:
            raise PendingFile('Cover source identity drift')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            magic = handle.read(8)
            real = signature_format(magic)
            cpu_limit = 1800 if transform and real == '.pdf' else 240
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
            if operation == 'validate_generic':
                if real != '.pdf':
                    folders = generic_image_archive(path, real)
                    if not folders:
                        print(json.dumps({'status': 'bundle', 'reader_policy': READER_POLICY}))
                        return
                    if chapter_order(folders) is None:
                        raise PendingFile(MULTIPLE_IMAGE_GROUPS)
                if path.stat().st_size > MAX_FILE:
                    raise LibraryError('File size limit or empty file')
            if not (transform or readback) and source_identity is None:
                file_hash.update(magic)
                while chunk := handle.read(1024 * 1024):
                    file_hash.update(chunk)
        if readback:
            if real != '.cbz':
                raise LibraryError('Publication readback requires a CBZ')
            request = json.loads(sys.stdin.buffer.read(2 * 1024**2))
            output = inspect_archive(path, real, publication=True, decode_pages=request['decode_pages'])
        elif real is None or (operation == 'validate_publication' and real != original_suffix.lower()):
            output = {'status': 'pending', 'reason': 'Suffix and actual format differ'}
        else:
            if operation == 'first_page':
                expected = cover['member']
                if source_identity is not None:
                    if cover['reader_policy'] not in ('single-comic-3', READER_POLICY):
                        raise PendingFile('Cover archive policy drift')
                elif cover['asset_sha256'] != file_hash.hexdigest():
                    raise PendingFile('Cover source hash drift')
                destination = work / 'first-page.img'
                if real == '.pdf':
                    if expected is not None:
                        raise PendingFile('Unexpected archive member for PDF cover')
                    if source_identity is None:
                        inspect_pdf(path)
                    data = render_pdf_page(path, 1)
                    if not data or len(data) > MAX_MEMBER:
                        raise PendingFile('PDF cover byte limit or empty output')
                    expected = {'name': '000001.jpg', 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
                    destination.write_bytes(data)
                elif source_identity is not None:
                    from contextlib import closing
                    from library.file_pages import selected_pages

                    if expected is None:
                        raise PendingFile('Cover archive manifest unavailable')
                    with closing(selected_pages(path, real[1:], [expected], [1])) as cover_pages:
                        _, _, data = next(cover_pages)
                    destination.write_bytes(data)
                else:
                    # v4 raised the size limit without changing v3 page order. For an
                    # unversioned manifest, the current reader proves the order below.
                    if expected is None or cover['reader_policy'] not in (None, 'single-comic-3', READER_POLICY):
                        raise PendingFile('Cover archive manifest unavailable or policy drift')

                    def first_member(name: str, data: bytes) -> None:
                        if name == expected['name']:
                            if hashlib.sha256(data).hexdigest() != expected['sha256']:
                                raise PendingFile('Cover member hash drift')
                            destination.write_bytes(data)

                    inspected = inspect_archive(path, real, sink=first_member)
                    if (inspected['status'] != 'validated' or not destination.is_file()
                            or inspected['page_manifest'][0] != expected):
                        raise PendingFile('Cover first-page manifest drift')
                unchanged = (list(fingerprint(path)) == source_identity if source_identity is not None
                             else sha256(path) == cover['asset_sha256'])
                if not unchanged:
                    raise PendingFile('Cover source changed during extraction')
                output = {'status': 'extracted', 'member': expected}
            elif transform:
                from library.xmlmetadata import validate_xml
                request = json.loads(sys.stdin.buffer.read(2 * 1024**2))
                xml = base64.b64decode(request['comicinfo'], validate=True)
                schema = validate_xml(xml)
                verified_pdf_cbz = request.get('verified_pdf_cbz')
                if verified_pdf_cbz and (real != '.cbz' or sha256(path) != verified_pdf_cbz):
                    raise PendingFile('Held PDF archive does not match the committed digest')
                destination = work / 'book.cbz'
                with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_STORED) as archive:
                    def write_member(name: str, data: bytes) -> None:
                        info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                        info.external_attr = 0o100600 << 16
                        archive.writestr(info, data)
                    if verified_pdf_cbz:
                        output = inspect_archive(path, real, sink=write_member, publication=True, decode_pages=False)
                    elif real == '.pdf':
                        from library.pdf_pages import convert_pdf_pages
                        output = convert_pdf_pages(path, write_member)
                    else:
                        output = inspect_archive(path, real, sink=write_member)
                    write_member('ComicInfo.xml', xml)
                    member_order = hashlib.sha256(json.dumps(archive.namelist()).encode()).hexdigest()
                if output['status'] != 'validated':
                    raise PendingFile(output['reason'])
                output['member_order_sha256'] = member_order
                output['tool_versions'] = {**output.get('tool_versions', {}), 'python': platform.python_version(), 'archive_writer': 'stdlib.zipfile',
                    'xml_schema': schema.stem, 'schema_sha256': sha256(schema)}
                if real == '.cbr':
                    import rarfile
                    version = subprocess.run([rarfile.UNRAR_TOOL, '-?'], capture_output=True, timeout=3, check=False)
                    output['tool_versions']['rarfile'] = rarfile.__version__
                    output['tool_versions']['unrar'] = version.stdout.decode(errors='replace').splitlines()[1:3]
                os.chmod(destination, 0o600)
            else:
                output = (inspect_pdf(path) if real == '.pdf' else
                          inspect_archive(path, real, publication=operation == 'validate_publication'))
    except PendingFile as exc:
        output = {'status': 'pending', 'reason': str(exc)}
    except Exception as exc:
        # A render that timed out or ran out of memory says the host was slow or small, not that the file is bad: the
        # file stays pending and is tried again; only a real format failure rejects it.
        unavailable = ('support unavailable' in str(exc)
                       or isinstance(exc, (ImportError, subprocess.TimeoutExpired, TimeoutError, MemoryError)))
        output = {'status': 'pending' if unavailable else 'rejected',
                  'reason': f'{type(exc).__name__}: {exc}'}
    if not (transform or readback):
        output['input_sha256'] = (cover['asset_sha256'] if operation == 'first_page' and output['status'] == 'extracted'
                                  else file_hash.hexdigest())
    output['original_suffix'] = original_suffix
    output['reader_policy'] = READER_POLICY
    print(json.dumps(output))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        from booksys_core.diagnostics import exception_details

        diagnostic = exception_details(exc)
        message = diagnostic.get('message') or diagnostic['exception_type']
        if diagnostic.get('detail'):
            message = f'{message}: {diagnostic["detail"]}'
        print(json.dumps({'error': message}))

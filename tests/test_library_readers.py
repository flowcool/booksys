import hashlib
import io
import os
import shutil
import struct
import zlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import pikepdf

from library.primitives import LibraryError
from library.readers import inspect_file

UNRAR = Path(__file__).resolve().parents[1] / 'tmp/qualification/native/unrar-root/usr/bin/unrar-nonfree'
if UNRAR.exists():
    os.environ.setdefault('BOOKSYS_UNRAR', str(UNRAR))


def rar_bytes(name, content, flags=0):
    def header(kind, flags, body):
        raw = struct.pack('<BHH', kind, flags, 7 + len(body)) + body
        return struct.pack('<H', zlib.crc32(raw) & 0xffff) + raw
    main = header(0x73, 0, b'\x00' * 6)
    name = name.encode()
    body = struct.pack('<IIBIIBBHI', len(content), len(content), 3,
        zlib.crc32(content), 0, 20, 0x30, len(name), 0o100644) + name
    return b'Rar!\x1a\x07\x00' + main + header(0x74, 0x8000 | flags, body) + content + header(0x7b, 0, b'')


def image_bytes() -> bytes:
    output = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(output, format='PNG')
    return output.getvalue()


class ReaderTests(unittest.TestCase):

    def test_intake_reads_barcodes_only_on_naturally_ordered_boundary_pages(self):
        import zxingcpp

        barcode = zxingcpp.create_barcode('9782723499460', zxingcpp.BarcodeFormat.EAN13)
        pixels = zxingcpp.write_barcode_to_image(barcode, scale=4)
        image = Image.frombytes('L', (pixels.shape[1], pixels.shape[0]), memoryview(pixels).tobytes())
        encoded = io.BytesIO()
        image.save(encoded, format='PNG')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.cbz'
            work = root / 'work'
            work.mkdir()
            with zipfile.ZipFile(source, 'w') as archive:
                for page in (10, 4, 1, 7, 2, 5, 6, 3):
                    archive.writestr(f'{page}.png', encoded.getvalue() if page in (2, 3, 10) else image_bytes())
            from library.readers import sha256
            with patch('library.decode.WORK_ROOT', str(work)):
                baseline = inspect_file(source, stable_seconds=0, barcode=True)
                with patch('library.readers.sha256', wraps=sha256) as hash_file:
                    result = inspect_file(source, stable_seconds=0, barcode=True, managed_intake=True)
                hash_file.assert_called_once_with(source)
            baseline['barcode'].pop('scanned_at')
            result['barcode'].pop('scanned_at')
            self.assertEqual(result, baseline)
        self.assertEqual(result['status'], 'validated', result)
        self.assertEqual(result['barcode']['asset_sha256'], result['sha256'])
        self.assertEqual([(hit['page'], hit['member'], hit['isbn']) for hit in result['barcode']['codes']],
                         [(2, '2.png', '9782723499460'), (8, '10.png', '9782723499460')])

    @unittest.skipUnless(shutil.which('pdftoppm'), 'Poppler required')
    def test_pdf_barcode_uses_the_same_pixels_without_png_encoding(self):
        import zxingcpp
        from library.file_pages import barcode_hits, selected_pages

        barcode = zxingcpp.create_barcode('9780000000002', zxingcpp.BarcodeFormat.EAN13)
        pixels = zxingcpp.write_barcode_to_image(barcode, scale=4)
        image = Image.frombytes('L', (pixels.shape[1], pixels.shape[0]), memoryview(pixels).tobytes())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.pdf'
            image.convert('RGB').save(source, 'PDF')
            work = root / 'work'
            work.mkdir()
            _, name, png = next(selected_pages(source, 'pdf', [], [1]))
            _, raw_name, raw = next(selected_pages(source, 'pdf', [], [1], barcode=True))
            self.assertEqual(raw_name, name)
            with Image.open(io.BytesIO(png)) as before, Image.open(io.BytesIO(raw)) as after:
                self.assertEqual((before.format, after.format), ('PNG', 'PPM'))
                self.assertEqual(before.size, after.size)
                self.assertEqual(before.convert('RGB').tobytes(), after.convert('RGB').tobytes())
            expected = barcode_hits(png, 1, name)
            self.assertEqual([hit['isbn'] for hit in expected], ['9780000000002'])
            with patch('library.decode.WORK_ROOT', str(work)):
                result = inspect_file(source, stable_seconds=0, barcode=True)
            self.assertEqual(result['status'], 'validated')
            self.assertFalse(result['barcode']['incomplete'])
            self.assertEqual(result['barcode']['codes'], expected)

    def test_managed_cbz_keeps_digest_and_barcode_proof_at_intake_boundaries(self):
        from library.decode import run
        from library.primitives import LibraryError

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, replacement = root / 'book.cbz', root / 'swap.cbz'
            work = root / 'work'
            work.mkdir()
            for path, tail in ((source, b'x'), (replacement, b'y')):
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('1.png', image_bytes())
                    archive.comment = tail
            self.assertEqual(source.stat().st_size, replacement.stat().st_size)

            def inspect_with(change):
                def altered(operation, path, *args):
                    if change == 'timeout' and operation == 'intake_barcode_pages':
                        raise LibraryError('Decoder timed out')
                    result = run(operation, path, *args)
                    if operation == 'validate':
                        if change == 'member':
                            result['page_manifest'][0]['sha256'] = '0' * 64
                        elif change == 'missing digest':
                            result.pop('input_sha256')
                        elif change == 'missing manifest':
                            result.pop('page_manifest')
                        elif change == 'swap':
                            replacement.replace(source)
                    return result

                with patch('library.decode.WORK_ROOT', str(work)), patch('library.decode.run', side_effect=altered):
                    return inspect_file(source, stable_seconds=0, barcode=True, managed_intake=True)

            for change in ('member', 'missing digest', 'missing manifest', 'swap'):
                with self.subTest(change=change):
                    result = inspect_with(change)
                    self.assertEqual(result['status'], 'rejected')
                    self.assertNotIn('No such file', result['reason'])
            timeout = inspect_with('timeout')
            self.assertEqual(timeout['status'], 'validated', timeout)
            self.assertTrue(timeout['barcode']['incomplete'])

    def test_single_comic_size_boundary(self):
        size = 2_147_483_648
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.cbz'
            work = root / 'work'
            work.mkdir()
            page = image_bytes()
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', page)
            zip_size = source.stat().st_size
            # Keep the ZIP signature at the start and put the readable ZIP
            # after a sparse prefix, so the real decoder can read the page.
            with source.open('r+b') as stream:
                stream.seek(size - zip_size)
                with zipfile.ZipFile(stream, 'w') as archive:
                    archive.writestr('1.png', page)
            self.assertEqual(source.stat().st_size, size)
            with patch('library.decode.WORK_ROOT', str(work)):
                result = inspect_file(source, stable_seconds=0)
                self.assertEqual(result['status'], 'validated', result)
                self.assertEqual(result['size'], size)
            with source.open('r+b') as stream:
                stream.truncate(size + 1)
            with patch('library.readers.sha256', side_effect=AssertionError('Oversize file hashed')):
                result = inspect_file(source, stable_seconds=0)
            self.assertEqual(result['status'], 'rejected')
            self.assertEqual(result['reason'], 'File size limit or empty file')

    def test_publication_readback_allows_generated_overhead_without_widening_intake(self):
        from library.readers import sha256
        from library.transform import transform_archive

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.cbz'
            work, output = root / 'work', root / 'copy'
            work.mkdir()
            output.mkdir()
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', image_bytes())
            input_ceiling = source.stat().st_size
            with patch('library.readers.MAX_FILE', input_ceiling), patch('library.decode.WORK_ROOT', str(work)):
                result = transform_archive(source, output, b'<ComicInfo/>', sha256(source))
                published = output / 'book.cbz'
                self.assertGreater(published.stat().st_size, input_ceiling)
                self.assertEqual(inspect_file(published, stable_seconds=0)['status'], 'rejected')
            self.assertEqual(result['page_manifest'][0]['sha256'], hashlib.sha256(image_bytes()).hexdigest())

    def test_transform_rejects_malformed_input_pages_before_output_readback(self):
        from library.readers import sha256
        from library.transform import transform_archive

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, output = root / 'album.cbz', root / 'output'
            output.mkdir()
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('001.png', image_bytes()[:32])
            with patch('library.decode.WORK_ROOT', str(root)):
                with self.assertRaisesRegex(LibraryError, 'Comic transformation blocked'):
                    transform_archive(source, output, b'<ComicInfo/>', sha256(source))
            self.assertEqual(list(output.iterdir()), [])

    def test_publication_allows_one_metadata_entry_outside_the_payload_budget(self):
        from library.reader_worker import inspect_archive

        page = image_bytes()
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'book.cbz'
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', page)
                archive.writestr('ComicInfo.xml', '<ComicInfo/>')
            with patch('library.reader_worker.MAX_ARCHIVE_MEMBERS', 1), \
                    patch('library.reader_worker.MAX_EXPANDED', len(page)):
                outcome = inspect_archive(source, '.cbz', publication=True)
                self.assertEqual(outcome['status'], 'validated')
                self.assertEqual(outcome['pages'], 1)
                with self.assertRaisesRegex(LibraryError, 'Archive member count limit'):
                    inspect_archive(source, '.cbz')
            with patch('library.reader_worker.MAX_EXPANDED', len(page)):
                with self.assertRaisesRegex(LibraryError, 'Archive expansion limit'):
                    inspect_archive(source, '.cbz')
                with zipfile.ZipFile(source, 'a') as archive:
                    archive.writestr('extra.png', page)
                with self.assertRaisesRegex(LibraryError, 'Archive expansion limit'):
                    inspect_archive(source, '.cbz', publication=True)

    def test_zip_disk_fields_distinguish_single_disk_zip64_from_multipart(self) -> None:
        from library.reader_worker import PendingFile, inspect_archive

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'book.cbz'
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', image_bytes())
                archive.comment = b'c' * 65535
            classic = source.read_bytes()
            end = classic.index(b'PK\x05\x06')
            directory = classic.index(b'PK\x01\x02')
            zip64_end = struct.pack('<4sQHHIIQQQQ', b'PK\x06\x06', 44, 45, 45, 0, 0,
                                    1, 1, end - directory, directory)
            locator = struct.pack('<4sIQI', b'PK\x06\x07', 0, end, 1)
            zip64 = bytearray(classic[:end] + zip64_end + locator + classic[end:])
            locator_offset = end + len(zip64_end)
            classic_end = locator_offset + len(locator)
            struct.pack_into('<HH', zip64, classic_end + 4, 0xffff, 0xffff)
            struct.pack_into('<H', zip64, directory + 34, 0xffff)

            with self.subTest(case='single-disk ZIP64'):
                source.write_bytes(zip64)
                result = inspect_archive(source, '.cbz')
                self.assertEqual((result['status'], result['pages']), ('validated', 1))

            for name, archive_bytes, field, offset, value in (
                ('classic disk', classic, '<H', end + 4, 1),
                ('classic directory disk', classic, '<H', end + 6, 1),
                ('classic entry counts differ', classic, '<H', end + 8, 0),
                ('classic disk without ZIP64 locator', classic, '<H', end + 4, 0xffff),
                ('classic member without ZIP64 locator', classic, '<H', directory + 34, 0xffff),
                ('classic disk with ZIP64 locator', zip64, '<H', classic_end + 4, 1),
                ('ZIP64 member disk', zip64, '<H', directory + 34, 1),
                ('ZIP64 disk', zip64, '<I', end + 16, 1),
                ('ZIP64 directory disk', zip64, '<I', end + 20, 1),
                ('ZIP64 entry counts differ', zip64, '<Q', end + 24, 0),
                ('ZIP64 locator disk', zip64, '<I', locator_offset + 4, 1),
                ('ZIP64 locator with zero disks', zip64, '<I', locator_offset + 16, 0),
                ('ZIP64 locator with two disks', zip64, '<I', locator_offset + 16, 2),
            ):
                with self.subTest(case=name):
                    multipart = bytearray(archive_bytes)
                    struct.pack_into(field, multipart, offset, value)
                    source.write_bytes(multipart)
                    with self.assertRaisesRegex(PendingFile, '^Multipart ZIP$'):
                        inspect_archive(source, '.cbz')

    def test_strict_gtin_cbz_round_trip_records_both_hashes(self):
        from library.admission import projection, publication_comicinfo
        from library.readers import sha256
        from library.transform import transform_archive
        from library.xmlmetadata import GTIN_SCHEMA_PATH

        isbn = '9780306406157'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, staging, destination = root / 'original.cbz', root / 'work', root / 'copy'
            staging.mkdir()
            destination.mkdir()
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', image_bytes())
                archive.writestr('ComicInfo.xml', '<ComicInfo><Title>Original</Title></ComicInfo>')
            original_hash = sha256(source)
            asset = {'sha256': original_hash, 'work_result': {'status': 'identified',
                     'work': {'title': 'Edition', 'isbn': isbn}},
                     'barcode': {'asset_sha256': original_hash, 'codes': [{'ean': isbn}]}}
            desired = projection({'assets': {original_hash: asset}}, original_hash)
            xml = publication_comicinfo(asset, desired, original_hash)
            with patch('library.decode.WORK_ROOT', str(staging)):
                proof = transform_archive(source, destination, xml, original_hash)
                reopened = inspect_file(destination / 'book.cbz', stable_seconds=0, publication=True)
                intake = inspect_file(source, stable_seconds=0)
                self.assertEqual(intake['status'], 'validated')
                self.assertEqual(intake['embedded']['Title'], 'Original')
                self.assertEqual(reopened['embedded']['GTIN'], isbn)
                self.assertEqual(reopened['schema_sha256'], sha256(GTIN_SCHEMA_PATH))
                self.assertEqual(reopened['xml_sha256'], hashlib.sha256(xml).hexdigest())
                self.assertEqual(proof['xml_sha256'], reopened['xml_sha256'])
                self.assertEqual(proof['tool_versions']['xml_schema'], 'ComicInfo-2.1-draft')
                self.assertEqual(proof['tool_versions']['schema_sha256'], reopened['schema_sha256'])
                self.assertEqual(sha256(source), original_hash)
                invalid = root / 'invalid.cbz'
                with zipfile.ZipFile(invalid, 'w') as archive:
                    archive.writestr('1.png', image_bytes())
                    archive.writestr('ComicInfo.xml', xml.replace(isbn.encode(), b'9780306406158'))
                self.assertEqual(inspect_file(invalid, stable_seconds=0)['status'], 'validated')
                rejected = inspect_file(invalid, stable_seconds=0, publication=True)
                self.assertEqual(rejected['status'], 'rejected')
                self.assertIn('canonical checksum-valid ISBN-13', rejected['reason'])

    def test_only_transform_raises_the_decoder_file_limit(self):
        import subprocess
        import sys
        from library.decode import run
        from library.readers import MAX_CBZ_FILE

        launch = subprocess.Popen
        probe = """
import errno, json, os, resource, sys
limit, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
with open(os.path.join(sys.argv[1], 'probe'), 'wb') as output:
    output.truncate(limit)
    try:
        output.truncate(limit + 1)
    except OSError as error:
        assert error.errno == errno.EFBIG
    else:
        raise AssertionError('The sparse output exceeded its file limit')
print(json.dumps({'limit': limit}))
"""

        def inspect_limit(argv, **kwargs):
            return launch([sys.executable, '-c', probe, argv[-1]], **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'volume.cbz'
            source.write_bytes(b'fixture')
            with patch('library.decode.WORK_ROOT', folder), patch('library.decode.subprocess.Popen', inspect_limit):
                limit = run('transform', source)['limit']
                self.assertEqual(limit, MAX_CBZ_FILE)
                self.assertGreater(limit, 2 * 1024**3)
                for operation in ('validate', 'validate_publication', 'bundle'):
                    self.assertEqual(run(operation, source)['limit'], 1024**3)
                self.assertEqual(run('printed_pages', source)['limit'], 64 * 1024**2)

    def test_pdf_transform_checks_extraction_and_identifies_an_extraction_timeout(self):
        import subprocess
        from library.pdf_pages import convert_pdf_pages

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'volume.pdf'
            with pikepdf.new() as document:
                document.add_blank_page()
                document.save(source)

            for timeout_extraction in (False, True):
                with self.subTest(timeout_extraction=timeout_extraction):
                    def poppler(argv, *, timeout, **_):
                        if argv[:2] == ['pdfimages', '-list']:
                            row = b'1 0 image 9 9 rgb 3 8 jpeg no 7 0 72 72 1K 1%'
                            return subprocess.CompletedProcess(argv, 0, stdout=b'header\n------\n' + row + b'\n')
                        if argv[0] == 'pdfimages':
                            self.assertEqual(timeout, 600)
                            if timeout_extraction:
                                Path(argv[-1] + '-000.jpg').write_bytes(b'incomplete output')
                                raise subprocess.TimeoutExpired(argv, timeout)
                            return subprocess.CompletedProcess(argv, 0, stdout=b'')
                        self.assertEqual(argv[0], 'pdftoppm')
                        self.assertEqual(timeout, 300)
                        return subprocess.CompletedProcess(argv, 0, stdout=image_bytes())

                    pages = {}
                    with patch('library.pdf_pages.subprocess.run', side_effect=poppler) as run:
                        if timeout_extraction:
                            with self.assertRaisesRegex(TimeoutError, 'pdfimages timed out after 600 seconds during extracting PDF images'):
                                convert_pdf_pages(source, pages.__setitem__)
                            self.assertEqual(pages, {})
                            self.assertEqual(run.call_count, 2)
                            continue
                        result = convert_pdf_pages(source, pages.__setitem__)
                    self.assertEqual(pages, {'000001.jpg': image_bytes()})
                    self.assertEqual(result['pages'], 1)

    @unittest.skipUnless(shutil.which('pdfimages') and shutil.which('pdftoppm'), 'Poppler required')
    def test_pdf_with_jpeg2000_page_passes_cbz_readback(self):
        from library.readers import sha256
        from library.transform import transform_archive

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, staging, destination = root / 'volume.pdf', root / 'work', root / 'copy'
            staging.mkdir()
            destination.mkdir()
            image = io.BytesIO()
            Image.new('RGB', (72, 72), 'red').save(image, format='JPEG2000')
            with pikepdf.new() as document:
                page = document.add_blank_page(page_size=(72, 72))
                picture = pikepdf.Stream(document, image.getvalue(), Type=pikepdf.Name.XObject,
                    Subtype=pikepdf.Name.Image, Width=72, Height=72, ColorSpace=pikepdf.Name.DeviceRGB,
                    BitsPerComponent=8, Filter=pikepdf.Name.JPXDecode)
                page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=picture))
                page.obj.Contents = document.make_stream(b'q 72 0 0 72 0 0 cm /Im0 Do Q')
                document.save(source)

            original_hash = sha256(source)
            with patch('library.decode.WORK_ROOT', str(staging)):
                proof = transform_archive(source, destination, b'<ComicInfo/>', original_hash)
            self.assertEqual(proof['pages'], 1)
            self.assertEqual(sha256(source), original_hash)
            with zipfile.ZipFile(destination / 'book.cbz') as archive:
                self.assertEqual(archive.namelist(), ['000001.jpg', 'ComicInfo.xml'])
                with Image.open(io.BytesIO(archive.read('000001.jpg'))) as rendered:
                    self.assertEqual(rendered.format, 'JPEG')
                    self.assertEqual(rendered.size, (150, 150))

    @unittest.skipUnless(shutil.which('pdfimages') and shutil.which('pdftoppm'), 'Poppler required')
    def test_pdf_does_not_extract_one_long_image_again_for_each_page(self):
        from library import pdf_pages

        def jpeg(size, color):
            output = io.BytesIO()
            Image.new('RGB', size, color).save(output, format='JPEG')
            return output.getvalue()

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'printed.pdf'
            with pikepdf.new() as document:
                def image(size, color):
                    return document.make_indirect(pikepdf.Stream(
                        document, jpeg(size, color), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image,
                        Width=size[0], Height=size[1], ColorSpace=pikepdf.Name.DeviceRGB, BitsPerComponent=8,
                        Filter=pikepdf.Name.DCTDecode))

                def page(picture, matrix):
                    document.add_blank_page(page_size=(72, 72))
                    document.pages[-1].obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=picture))
                    document.pages[-1].obj.Contents = document.make_stream(b'q %s cm /Im0 Do Q' % matrix)

                long = image((72, 216), 'red')
                for offset in (b'-144', b'-72', b'0'):
                    page(long, b'72 0 0 216 0 ' + offset)
                document.save(source)
                self.assertEqual(pdf_pages.extraction_ranges(source, 3), [])
                with patch.object(pdf_pages, 'run_poppler', wraps=pdf_pages.run_poppler) as run:
                    pages = {}
                    pdf_pages.convert_pdf_pages(source, pages.__setitem__)
                self.assertFalse([call for call in run.call_args_list if '-all' in call.args[0]])
                self.assertEqual(list(pages), ['000001.jpg', '000002.jpg', '000003.jpg'])
                for data in pages.values():
                    with Image.open(io.BytesIO(data)) as rendered:
                        self.assertEqual(rendered.size, (150, 150))
                whole = image((72, 72), 'blue')
                page(whole, b'72 0 0 72 0 0')
                document.save(source)
            self.assertEqual(pdf_pages.extraction_ranges(source, 4), [(4, 4)])
            pages = {}
            pdf_pages.convert_pdf_pages(source, pages.__setitem__)
            self.assertEqual(pages['000004.jpg'], jpeg((72, 72), 'blue'))

    @unittest.skipUnless(shutil.which('pdfimages') and shutil.which('pdftoppm'), 'Poppler required')
    def test_pdf_keeps_page_images_beside_a_watermark_and_limits_a_very_large_page(self):
        from library.pdf_pages import convert_pdf_pages

        def jpeg(size, color):
            output = io.BytesIO()
            Image.new('RGB', size, color).save(output, format='JPEG')
            return output.getvalue()

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'volume.pdf'
            strip, logo = jpeg((72, 50), 'red'), jpeg((20, 5), 'blue')
            with pikepdf.new() as document:
                def page(size, *drawings, extra=b''):
                    document.add_blank_page()
                    current = document.pages[-1]
                    current.MediaBox = [0, 0, *size]
                    content = b''
                    for data, matrix in drawings:
                        with Image.open(io.BytesIO(data)) as image:
                            columns, rows = image.size
                        name = current.add_resource(pikepdf.Stream(
                            document, data, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=columns,
                            Height=rows, ColorSpace=pikepdf.Name.DeviceRGB, BitsPerComponent=8,
                            Filter=pikepdf.Name.DCTDecode), pikepdf.Name.XObject)
                        content += b'q ' + matrix + b' cm ' + bytes(name) + b' Do Q '
                    current.Contents = document.make_stream(content + extra)

                full = b'1 0 0 -1 0 500 cm 720 0 0 -500 0 500'
                page((720, 500), (strip, full))
                page((720, 500), (strip, full), (logo, b'100 0 0 25 10 10'))  # A watermark.
                page((720, 500), (logo, b'100 0 0 25 10 10'))  # Only a small logo.
                page((720, 500), (strip, b'720 0 0 -500 0 500'))  # Upside down.
                page((720, 500), (strip, full), extra=b'0 0 50 50 re f')
                page((100, 90000), extra=b'0 0 50 50 re f')
                document.save(source)
            pages = {}
            convert_pdf_pages(source, pages.__setitem__)
            self.assertEqual(pages['000001.jpg'], strip)
            sizes = []
            for name in sorted(pages):
                with Image.open(io.BytesIO(pages[name])) as image:
                    sizes.append(image.size)
            self.assertEqual(sizes[:5], [(72, 50)] + [(1500, 1042)] * 4)
            self.assertLessEqual(max(sizes[5]), 65_001)

    def test_printed_pdf_failure_survives_the_reader_process(self):
        from booksys_core.diagnostics import diagnostic_text
        from library.decode import run

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.pdf'
            source.write_bytes(b'%PDF-fixture')
            poppler = root / 'pdftoppm'
            poppler.write_text('#!/bin/sh\n'
                               'printf "%s\\n" "Command Line Error: Incorrect password" '
                               '"private-token-sample" >&2\nexit 1\n')
            poppler.chmod(0o700)
            asset = {'asset_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                     'format': 'pdf', 'pages': 1, 'manifest': []}
            with patch('library.decode.WORK_ROOT', folder), patch.dict(os.environ, {'PATH': folder}):
                with self.assertRaisesRegex(LibraryError, r'pdftoppm.*page 1.*exit code 1.*incorrect password') as failed:
                    run('printed_pages', source, asset)
            self.assertNotIn('private-token-sample', str(failed.exception))
            from booksys_core.diagnostics import exception_details
            queue_error = diagnostic_text({'reason': 'reader_unavailable',
                                           'message': exception_details(failed.exception)['message']})
            self.assertIn('page 1 (exit code 1): incorrect password', queue_error)
            self.assertNotIn('private-token-sample', queue_error)

    def test_only_printed_pdf_evidence_gets_the_longer_wall_clock_budget(self):
        from library.decode import run

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'book.pdf'
            source.write_bytes(b'%PDF-fixture')
            with patch('library.decode.WORK_ROOT', folder), patch('library.decode.subprocess.Popen') as launch:
                child = launch.return_value
                child.returncode = 0
                child.communicate.return_value = (b'{}', b'')
                for operation, format, timeout in [('printed_pages', 'pdf', 90),
                                                   ('printed_pages', 'cbz', 45), ('barcode_pages', 'pdf', 45)]:
                    with self.subTest(operation=operation, format=format):
                        run(operation, source, {'format': format})
                        self.assertEqual(child.communicate.call_args.kwargs['timeout'], timeout)

    def test_readback_names_the_failed_check(self):
        from library.transform import readback_archive

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'book.cbz'
            output.write_bytes(b'fixture')
            result = {'status': 'pending', 'reason': 'ZIP CRC mismatch'}
            with patch('library.decode.run', return_value=result):
                with self.assertRaisesRegex(LibraryError, 'CBZ readback could not validate the output: ZIP CRC mismatch'):
                    readback_archive(output, {'format': 'pdf'})

    def check_small_ancillary_member(self, name: str) -> None:
        from library.reader_worker import inspect_archive

        content = b'x' * (64 * 1024)
        page = image_bytes()
        retained: dict[str, bytes] = {}
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'volume.cbz'
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('1.png', page)
                archive.writestr(name, content)
            result = inspect_archive(source, '.cbz', sink=retained.__setitem__)
        self.assertEqual(result['ignored_ancillary'], [name])
        self.assertEqual(result['ancillary_manifest'], {name: hashlib.sha256(content).hexdigest()})
        self.assertEqual(retained, {'1.png': page, name: content})

    def test_small_sfv_is_ancillary(self) -> None:
        self.check_small_ancillary_member('checksums.sfv')

    def test_small_url_is_ancillary(self) -> None:
        self.check_small_ancillary_member('shortcut.url')

    def test_small_csv_is_ancillary(self) -> None:
        self.check_small_ancillary_member('table.csv')

    def test_small_csv_with_trailing_hash_is_ancillary(self) -> None:
        self.check_small_ancillary_member('table.csv#')

    def test_oversized_ancillary_members_are_rejected(self) -> None:
        from library.reader_worker import inspect_archive

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'volume.cbz'
            for suffix in ('.sfv', '.url', '.csv', '.csv#'):
                with self.subTest(suffix=suffix):
                    with zipfile.ZipFile(source, 'w') as archive:
                        archive.writestr('1.png', image_bytes())
                        archive.writestr('ancillary' + suffix, b'x' * (64 * 1024 + 1))
                    with self.assertRaisesRegex(LibraryError, '^Nested container or unauthorized archive content$'):
                        inspect_archive(source, '.cbz')

    def test_generic_zip_uses_the_comic_reader_and_publishes_cbz(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.ZIP'
            with zipfile.ZipFile(source, 'w') as archive:
                for name in ('10.png', '2.png'):
                    archive.writestr(name, image_bytes())
                archive.writestr('ComicInfo.xml', '<ComicInfo><Title>Volume</Title></ComicInfo>')
                for name in ('note.txt', 'release.nfo', 'thumbs.db', '.picasa.ini'):
                    archive.writestr(name, 'ancillary')
            manifest = self.check_generic_archive(root, source, '.cbz')
            self.assertEqual([page['name'] for page in manifest], ['2.png', '10.png'])

    @unittest.skipUnless(shutil.which('unrar'), 'native UnRAR required')
    def test_generic_rar_uses_the_comic_reader_and_publishes_cbz(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'volume.rar'
            source.write_bytes(rar_bytes('T01/1.png', image_bytes()))
            manifest = self.check_generic_archive(root, source, '.cbr')
            self.assertEqual([page['name'] for page in manifest], ['T01/1.png'])

    def check_generic_archive(self, root, source, comic_suffix):
        from library.decode import run
        from library.transform import transform_archive

        original = source.read_bytes()
        comic = source.with_suffix(comic_suffix)
        comic.write_bytes(original)
        work = root / 'work'
        work.mkdir()
        with patch('library.decode.WORK_ROOT', str(work)):
            result = inspect_file(source, stable_seconds=0)
            self.assertEqual(result['status'], 'validated', result)
            self.assertEqual(result['original_suffix'], source.suffix)
            self.assertEqual({**result, 'original_suffix': comic_suffix}, inspect_file(comic, stable_seconds=0))
            manifest = result['page_manifest']
            cover = root / 'cover'
            cover.mkdir()
            first_page = run('first_page', source, {'asset_sha256': result['sha256'],
                'reader_policy': result['reader_policy'], 'member': manifest[0]}, destination=cover)
            self.assertEqual(first_page['status'], 'extracted', first_page)
            self.assertEqual(first_page['member'], manifest[0])
            output = root / 'copy'
            output.mkdir()
            transform_archive(source, output, b'<ComicInfo/>', result['sha256'])
            self.assertEqual(inspect_file(output / 'book.cbz', stable_seconds=0)['page_manifest'], manifest)
        self.assertEqual(source.read_bytes(), original)
        return manifest

    def test_cover_extracts_the_same_first_page_from_a_legacy_manifest(self):
        from library.decode import run

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'book.cbz'
            with zipfile.ZipFile(source, 'w') as archive:
                for name in ('10.png', '2.png'):
                    archive.writestr(name, image_bytes())
            with patch('library.decode.WORK_ROOT', str(root)):
                result = inspect_file(source, stable_seconds=0)
                first, second = result['page_manifest']
                for policy in ('single-comic-3', None):
                    with self.subTest(policy=policy):
                        request = {'asset_sha256': result['sha256'], 'reader_policy': policy}
                        extracted = run('first_page', source, {**request, 'member': first})
                        self.assertEqual(extracted['status'], 'extracted', extracted)
                        drift = run('first_page', source, {**request, 'member': second})
                        self.assertEqual(drift['status'], 'pending', drift)

    def test_intake_uses_actual_format_and_omits_macos_metadata(self) -> None:
        from library.decode import run
        from library.transform import transform_archive

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            work = root / 'work'
            work.mkdir()
            page = image_bytes()
            name = 'pages/01.png'
            with patch('library.decode.WORK_ROOT', str(work)):
                for suffix, macos_metadata in (('.cbr', False), ('.CBZ', True), ('.rar', True)):
                    with self.subTest(suffix=suffix):
                        source = root / ('volume' + suffix)
                        with zipfile.ZipFile(source, 'w') as archive:
                            archive.writestr(name, page)
                            if macos_metadata:
                                archive.writestr('__MACOSX/._x', b'sidecar')
                                archive.writestr('._page.jpg', b'sidecar')
                                archive.writestr('pages/__MACOSX/preview.zip', b'metadata')
                        result = inspect_file(source, stable_seconds=0)
                        self.assertEqual(result['status'], 'validated', result)
                        self.assertEqual(result['format'], 'cbz')
                        self.assertEqual(result['original_suffix'], suffix)
                        self.assertEqual(result['pages'], 1)
                        self.assertEqual(result['ancillary_manifest'], {})
                        cover = root / ('cover' + suffix)
                        cover.mkdir()
                        first_page = run('first_page', source, {'asset_sha256': result['sha256'],
                            'reader_policy': result['reader_policy'], 'member': result['page_manifest'][0]},
                            destination=cover)
                        self.assertEqual(first_page['status'], 'extracted', first_page)
                        self.assertEqual((cover / 'first-page.img').read_bytes(), page)
                        output = root / ('copy' + suffix)
                        output.mkdir()
                        transformed = transform_archive(source, output, b'<ComicInfo/>', result['sha256'])
                        self.assertEqual(transformed['original_suffix'], suffix)
                        with zipfile.ZipFile(output / 'book.cbz') as archive:
                            self.assertCountEqual(archive.namelist(), [name, 'ComicInfo.xml'])
                            self.assertEqual(archive.read(name), page)

    def test_generic_multi_volume_and_unknown_signature_stay_pending(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            page = image_bytes()
            source = root / 'volumes.zip'
            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('Series/T01/01.png', page)
                archive.writestr('Series/T02/01.png', page)
                for number in range(2, 2002):
                    archive.writestr(f'Series/T02/{number:04}.png', page)
            work = root / 'work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                result = inspect_file(source, stable_seconds=0)
                self.assertEqual(result['status'], 'pending', result)
                self.assertIn('possible multi-work archive', result['reason'])
                unknown = root / 'unknown.cbr'
                unknown.write_bytes(b'unknown signature')
                result = inspect_file(unknown, stable_seconds=0)
                self.assertEqual(result['status'], 'pending', result)
                self.assertEqual(result['reason'], 'Suffix and actual format differ')

                nested = root / 'nested.cbz'
                with zipfile.ZipFile(nested, 'w') as archive:
                    archive.writestr('01.png', page)
                    archive.writestr('volumes.cbz', source.read_bytes())
                result = inspect_file(nested, stable_seconds=0)
                self.assertEqual(result['status'], 'pending', result)
                self.assertEqual(result['reason'], 'Nested container or multi-work batch')



    def test_symlinks_encryption_corruption_and_limits_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder, patch('library.decode.WORK_ROOT', folder):
            root = Path(folder)
            path = root / 'album.cbz'
            with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                with archive.open('big.png', 'w') as member:
                    for _ in range(65):
                        member.write(b'0' * 1024**2)
            self.assertEqual(inspect_file(path, stable_seconds=.01)['status'], 'rejected')
            with zipfile.ZipFile(path, 'w') as archive:
                link = zipfile.ZipInfo('link.png')
                link.external_attr = 0o120777 << 16
                archive.writestr(link, 'elsewhere')
            self.assertEqual(inspect_file(path, stable_seconds=.01)['status'], 'rejected')
            symlink = root / 'link.cbz'
            symlink.symlink_to(path)
            self.assertEqual(inspect_file(symlink, stable_seconds=.01)['status'], 'rejected')
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr('001.png', image_bytes())
            raw = bytearray(path.read_bytes())
            raw[6] |= 1
            offset = raw.index(b'PK\x01\x02')
            raw[offset + 8] |= 1
            path.write_bytes(raw)
            self.assertEqual(inspect_file(path, stable_seconds=.01)['status'], 'rejected')
            pdf_path = root / 'encrypted.pdf'
            with pikepdf.new() as pdf:
                pdf.add_blank_page()
                pdf.save(pdf_path, encryption=pikepdf.Encryption(owner='owner', user='password'))
            self.assertEqual(inspect_file(pdf_path, stable_seconds=.01)['status'], 'rejected')
            path.write_bytes(b'PK\x03\x04broken')
            self.assertEqual(inspect_file(path, stable_seconds=.01)['status'], 'rejected')







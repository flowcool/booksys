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
            with patch('library.decode.WORK_ROOT', str(work)):
                result = inspect_file(source, stable_seconds=0, barcode=True)
        self.assertEqual(result['status'], 'validated', result)
        self.assertEqual(result['barcode']['asset_sha256'], result['sha256'])
        self.assertEqual([(hit['page'], hit['member'], hit['isbn']) for hit in result['barcode']['codes']],
                         [(2, '2.png', '9782723499460'), (8, '10.png', '9782723499460')])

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
            self.assertEqual(result, inspect_file(comic, stable_seconds=0))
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

    def test_generic_multi_volume_and_mismatched_suffix_stay_pending(self):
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
                with zipfile.ZipFile(source, 'w') as archive:
                    archive.writestr('01.png', page)
                for suffix in ('.rar', '.cbr'):
                    wrong_suffix = source.with_suffix(suffix)
                    wrong_suffix.write_bytes(source.read_bytes())
                    result = inspect_file(wrong_suffix, stable_seconds=0)
                    self.assertEqual(result['status'], 'pending', result)
                    self.assertEqual(result['reason'], 'Suffix and actual format differ')



    def test_symlinks_encryption_corruption_and_limits_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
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







"""RAR bundles hold untrusted bytes. Only a complete, intact set may give its comics."""
import io
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
import zipfile
import zlib

from rarfile import BadRarFile

from library.bundle_worker import extract
from library.primitives import LibraryError

FIRST, SPLIT_BEFORE, SPLIT_AFTER, NEXT_VOLUME = 0x0100, 0x01, 0x02, 0x01


def block(kind, flags, body, data=b''):
    rest = struct.pack('<BHH', kind, flags, len(body) + 7) + body
    return struct.pack('<H', zlib.crc32(rest) & 0xffff) + rest + data


def member(name, data, *, size=None, crc=None, flags=0):
    """One stored member, or one part of a member that continues in another volume."""
    raw = name.encode()
    body = struct.pack('<IIBIIBBHI', len(data), len(data) if size is None else size, 3,
                       zlib.crc32(data) if crc is None else crc, 0, 20, 0x30, len(raw), 0o100644) + raw
    return block(0x74, 0x8000 | flags, body, data)


def volume(*members, flags=0, end=0):
    return b'Rar!\x1a\x07\x00' + block(0x73, flags, b'\x00' * 6) + b''.join(members) + block(0x7b, end, b'')


def comic(text):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('01.txt', text)
    return data.getvalue()


@unittest.skipUnless(shutil.which('unrar'), 'native UnRAR required')
class RarBundleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.output = self.root / 'output'
        self.output.mkdir()

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def halves(self, data, *, last_end=0):
        """One comic that starts in the first volume and ends in the second one."""
        half = len(data) // 2
        first = member('A.cbz', data[:half], size=len(data), flags=SPLIT_AFTER)
        last = member('A.cbz', data[half:], size=len(data), crc=zlib.crc32(data), flags=SPLIT_BEFORE)
        return [self.write('set.part1.rar', volume(first, flags=0x11 | FIRST, end=NEXT_VOLUME)),
                self.write('set.part2.rar', volume(last, flags=0x11, end=last_end))]

    def test_single_archive_gives_each_comic_unchanged(self):
        comics = {'A.cbz': comic('one'), 'B.cbz': comic('two')}
        notes = member('notes.txt', b'ignored')
        source = self.write('set.rar', volume(*(member(name, data) for name, data in comics.items()), notes))
        result = extract(source, self.output)
        found = {item['member']: item['file'] for item in result['members']}
        self.assertEqual({name: (self.output / found[name]).read_bytes() for name in comics}, comics)
        self.assertIsNone(found['notes.txt'])
        self.assertNotIn('volume_end_verified', result)

    def test_complete_volume_set_gives_the_split_comic(self):
        data = comic('split over two volumes')
        parts = self.halves(data)
        result = extract(parts[0], self.output, parts)
        self.assertTrue(result['volume_end_verified'])
        item, = result['members']
        self.assertEqual((self.output / item['file']).read_bytes(), data)

    def test_incomplete_set_is_refused(self):
        with self.subTest('one volume alone'), self.assertRaisesRegex(LibraryError, '(?i)multipart bundle RAR'):
            extract(self.halves(comic('split'))[0], self.output)
        with self.subTest('last volume announces another one'):
            parts = self.halves(comic('split'), last_end=NEXT_VOLUME)
            with self.assertRaisesRegex(BadRarFile, 'Cannot open next volume'):
                extract(parts[0], self.output, parts)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_damaged_volume_fails_the_integrity_check(self):
        data = comic('split')
        parts = self.halves(data)
        content = bytearray(parts[1].read_bytes())
        position = bytes(content).index(data[len(data) // 2:])
        content[position + 3] ^= 0xff
        parts[1].write_bytes(content)
        with self.assertRaisesRegex(LibraryError, 'integrity check'):
            extract(parts[0], self.output, parts)
        self.assertEqual(list(self.output.iterdir()), [])


if __name__ == '__main__':
    unittest.main()

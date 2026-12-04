from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library.primitives import LibraryError
from library.reading import Candidate, ReadingPublisher


class ReadingPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.root = base / 'reading'
        self.root.mkdir(mode=0o755)
        self.source = base / 'book.cbz'
        self.publisher = ReadingPublisher(self.root, base, check_mount=lambda: None)

    def candidate(self, data: bytes = b'first', *, title: str = 'The first', asset: str = 'a',
                  family: str = 'BD', series: str = 'Old series', issue: str = '1') -> Candidate:
        self.source.write_bytes(data)
        return Candidate(asset * 64, hashlib.sha256(data).hexdigest(), self.source,
                         family, series, issue, title)

    def test_existing_tome_keeps_its_path_and_new_tome_joins_the_series(self) -> None:
        first = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(first, target)
        self.publisher.publish(first, target)

        updated = self.candidate(b'edited CBZ', title='Corrected title')
        self.assertEqual(self.publisher.target(updated), target)
        self.publisher.publish(updated, target)
        self.assertEqual((self.root / target).read_bytes(), b'edited CBZ')

        second = self.candidate(b'new arrival', title='The second', asset='b', issue='2')
        next_target = 'bd/Old series/T02 - The second.cbz'
        self.publisher.publish(second, next_target)
        self.assertEqual(len(list((self.root / 'bd/Old series').glob('*.cbz'))), 2)
        self.assertEqual((self.root / next_target).read_bytes(), b'new arrival')

    def test_conflicting_issue_and_unmanaged_destination_are_preserved(self) -> None:
        first = self.candidate()
        target = self.root / 'bd/Old series/T01 - The first.cbz'
        target.parent.mkdir(parents=True, mode=0o755)
        target.parent.parent.chmod(0o755)
        target.write_bytes(b'local collection')
        with self.assertRaisesRegex(LibraryError, 'Unmanaged reading'):
            self.publisher.publish(first, target.relative_to(self.root).as_posix())
        self.assertEqual(target.read_bytes(), b'local collection')

        target.unlink()
        self.publisher.publish(first, target.relative_to(self.root).as_posix())
        conflict = self.candidate(b'alternate version', title='Another label', asset='b')
        with self.assertRaisesRegex(LibraryError, 'different selected copy'):
            self.publisher.publish(conflict, 'bd/Old series/T01 - Another label.cbz')
        self.assertEqual(target.read_bytes(), b'first')

    def test_reconciles_exact_output_after_interrupting_before_final_journal(self) -> None:
        from unittest.mock import patch

        book = self.candidate(family='Manga')
        target = 'manga/Old series/T01 - The first.cbz'
        original_save = self.publisher.save
        def fail_final_readback(records: dict[str, object]) -> None:
            from typing import cast
            from library.reading import Record
            typed = cast(dict[str, Record], records)
            if all(not record['pending'] for record in typed.values()):
                raise OSError('interrupted after link')
            original_save(typed)

        with patch.object(self.publisher, 'save', side_effect=fail_final_readback):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.publisher.publish(book, target)
        self.assertEqual((self.root / target).read_bytes(), b'first')
        self.publisher.publish(book, target)
        self.assertEqual((self.root / target).read_bytes(), b'first')
        self.assertEqual(list((self.root / '.booksys').glob('*.part')), [])

    def test_reading_mount_failure_does_not_change_the_committed_copy(self) -> None:
        book = self.candidate(family='Comics')
        def unavailable() -> None:
            raise OSError('reading NFS unavailable')

        publisher = ReadingPublisher(self.root, self.root.parent, check_mount=unavailable)
        with self.assertRaisesRegex(OSError, 'reading NFS unavailable'):
            publisher.publish(book, 'comics/Old series/T01 - The first.cbz')
        self.assertEqual(self.source.read_bytes(), b'first')
        self.assertEqual(list(self.root.iterdir()), [])
        self.publisher.publish(book, 'comics/Old series/T01 - The first.cbz')
        self.assertEqual((self.root / 'comics/Old series/T01 - The first.cbz').read_bytes(), b'first')

    def test_refuses_a_directory_that_allows_a_second_writer(self) -> None:
        self.root.chmod(0o775)
        with self.assertRaisesRegex(LibraryError, 'exclusive ownership'):
            self.publisher.publish(self.candidate(), 'bd/Old series/T01 - The first.cbz')

    def test_pilot_rejects_an_unapproved_file_hash_without_writing(self) -> None:
        import json
        from types import SimpleNamespace
        from typing import cast
        from unittest.mock import patch

        from library.catalog import Catalog
        from library.reading import ReadingPilot

        book = self.candidate()
        expected_target = 'bd/Old series/T01 - The first.cbz'
        plan = self.root.parent / 'pilot.json'
        plan.write_text(json.dumps({'schema': 1, 'entries': [
            {'asset': book.asset, 'sha256': 'b' * 64, 'target': expected_target}
        ]}))
        catalog = cast(Catalog, SimpleNamespace(directory=self.root.parent))
        with (patch.dict('os.environ', {'BOOKSYS_READING_ALLOWLIST': str(plan)}),
              patch('library.reading.configured', return_value=self.publisher),
              patch('library.reading.candidate', return_value=book)):
            pilot = ReadingPilot(catalog, self.root.parent)
            with self.assertRaisesRegex(LibraryError, 'approved CBZ hash'):
                pilot.step()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_damaged_journal_blocks_reading_without_replacing_files(self) -> None:
        book = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(book, target)
        (self.root / '.booksys/reading.yaml').write_text('issues: [')
        update = self.candidate(b'edited CBZ')
        with self.assertRaisesRegex(LibraryError, 'Invalid reading publication journal'):
            self.publisher.publish(update, target)
        self.assertEqual((self.root / target).read_bytes(), b'first')

    def test_mount_guard_pins_the_exact_writable_nfs_bind(self) -> None:
        from unittest.mock import patch

        from library.reading import require_reading_mount

        mount = Path('/data/booksys/reading')
        source = '192.168.2.117:/volume2/storage/reading'
        mountinfo = f'42 21 0:80 / {mount} rw,relatime - nfs {source} rw,vers=3\n'
        with patch.object(Path, 'read_text', return_value=mountinfo):
            require_reading_mount(mount, source)
            with self.assertRaisesRegex(LibraryError, 'expected writable NFS'):
                require_reading_mount(mount, '192.168.2.117:/volume2/storage')
        with patch.object(Path, 'read_text', return_value=mountinfo.replace('rw,relatime', 'ro,relatime')):
            with self.assertRaisesRegex(LibraryError, 'expected writable NFS'):
                require_reading_mount(mount, source)

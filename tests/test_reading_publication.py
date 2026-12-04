from __future__ import annotations

import hashlib
import os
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
        self.assertEqual(self.publisher.publish(updated, target), 'already_published')
        self.assertEqual((self.root / target).read_bytes(), b'first')

        second = self.candidate(b'new arrival', title='The second', asset='b', issue='2')
        next_target = 'bd/Old series/T02 - The second.cbz'
        self.publisher.publish(second, next_target)
        self.assertEqual(len(list((self.root / 'bd/Old series').glob('*.cbz'))), 2)
        self.assertEqual((self.root / next_target).read_bytes(), b'new arrival')

    def test_finalized_asset_does_not_read_edited_or_deleted_public_file(self) -> None:
        from unittest.mock import patch

        first = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        destination = self.root / target
        self.assertEqual(self.publisher.publish(first, target), 'published')
        recorded = self.publisher.journal.read_bytes()
        destination.write_bytes(b'Komga edit')
        revised = self.candidate(b'edited CBZ', family='Manga', series='Corrected series', issue='17')
        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        stat, lstat = Path.stat, Path.lstat

        def no_public_stat(path: Path, **kwargs):
            self.assertNotIn(path, (destination, destination.parent))
            return stat(path, **kwargs)

        def no_public_lstat(path: Path):
            self.assertNotIn(path, (destination, destination.parent))
            return lstat(path)

        with (patch.object(Path, 'stat', no_public_stat),
              patch.object(Path, 'lstat', no_public_lstat),
              patch('library.reading.sha256', side_effect=AssertionError('unexpected hash'))):
            self.assertEqual(restarted.publish(revised, 'manga/Corrected series/T17 - The first.cbz'),
                             'already_published')
        self.assertEqual(destination.read_bytes(), b'Komga edit')
        destination.unlink()
        destination.parent.rmdir()
        with (patch.object(Path, 'stat', no_public_stat), patch.object(Path, 'lstat', no_public_lstat)):
            self.assertEqual(restarted.publish(revised, None), 'already_published')
        self.assertFalse(destination.parent.exists())
        self.assertFalse((self.root / 'manga').exists())
        self.assertEqual(self.source.read_bytes(), b'edited CBZ')
        self.assertEqual(self.publisher.journal.read_bytes(), recorded)

    def test_uncertain_initial_link_does_not_retry_or_hold_other_issues(self) -> None:
        from unittest.mock import patch

        book = self.candidate()
        relative = 'bd/Old series/T01 - The first.cbz'
        with patch('library.reading.os.link', side_effect=OSError('unstable storage')) as link:
            with self.assertRaisesRegex(OSError, 'unstable storage'):
                self.publisher.publish(book, relative)
            self.assertEqual(self.publisher.publish(book, relative), 'uncertain')
            self.assertEqual(link.call_count, 1)
        self.assertFalse((self.root / relative).exists())
        self.assertTrue(self.publisher.records()[book.issue_key]['pending'])
        self.assertTrue(self.publisher.temporary(book).is_file())

        other = self.candidate(b'next issue', asset='b', issue='2')
        next_target = 'bd/Old series/T02 - The first.cbz'
        self.assertEqual(self.publisher.publish(other, next_target), 'published')
        self.assertEqual((self.root / next_target).read_bytes(), b'next issue')

    def test_an_unmanaged_arrival_at_the_link_boundary_is_preserved(self) -> None:
        from unittest.mock import patch

        book = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        destination = self.root / target
        exclusive_link = os.link

        def concurrent_link(source: Path, path: Path) -> None:
            self.assertEqual(path, destination)
            destination.write_bytes(b'unmanaged')
            exclusive_link(source, path)

        with patch('library.reading.os.link', side_effect=concurrent_link):
            with self.assertRaisesRegex(LibraryError, 'Unmanaged reading target already exists'):
                self.publisher.publish(book, target)
        self.assertEqual(self.publisher.publish(book, target), 'uncertain')
        self.assertEqual(destination.read_bytes(), b'unmanaged')

    def test_same_issue_alternative_and_unmanaged_destination_are_preserved(self) -> None:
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
        self.assertEqual(self.publisher.publish(conflict, 'bd/Old series/T01 - Another label.cbz'),
                         'already_published')
        self.assertEqual(target.read_bytes(), b'first')

    def test_recognized_alternative_finishes_without_committed_copy_checks(self) -> None:
        from unittest.mock import Mock, patch

        from library.reading import select_candidate

        first = self.candidate()
        self.publisher.publish(first, 'bd/Old series/T01 - The first.cbz')
        records = self.publisher.records()
        catalog = Mock()
        catalog.backend.return_value.get.return_value = {'work_result': {
            'status': 'identified',
            'work': {'family': 'BD', 'series': 'Old series', 'number': '01',
                     'title': 'A different edition'},
        }, 'reader_selection': {'review': True}}
        with patch('library.reading.verify_admission', side_effect=AssertionError('unexpected admission')):
            selected = select_candidate(catalog, self.root.parent, 'b' * 64, records,
                                        require_selection=True)
        self.assertEqual(selected, records[first.issue_key])

    def test_interrupted_first_link_does_not_resurrect_a_dropped_file(self) -> None:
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
        destination = self.root / target
        self.assertEqual(destination.read_bytes(), b'first')
        destination.unlink()
        self.assertEqual(self.publisher.temporary(book).stat().st_nlink, 1)
        self.assertEqual(self.publisher.publish(book, target), 'uncertain')
        self.assertFalse(destination.exists())
        self.assertTrue(self.publisher.records()[book.issue_key]['pending'])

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

    def test_pilot_skips_known_asset_and_publishes_following_entry(self) -> None:
        import json
        from dataclasses import replace
        from types import SimpleNamespace
        from typing import cast
        from unittest.mock import patch

        from library.catalog import Catalog
        from library.reading import ReadingPilot, select_candidate

        first = self.candidate()
        first_path = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(first, first_path)
        gone = self.root / first_path
        gone.unlink()
        gone.parent.rmdir()

        new_source = self.root.parent / 'next.cbz'
        data = b'next issue'
        new_source.write_bytes(data)
        second = replace(first, asset='b' * 64, sha256=hashlib.sha256(data).hexdigest(),
                         source=new_source, series='Another series', title='Another')
        second_path = 'bd/Another series/T01 - Another.cbz'
        plan = self.root.parent / 'pilot.json'
        plan.write_text(json.dumps({'schema': 1, 'entries': [
            {'asset': book.asset, 'sha256': book.sha256, 'target': path}
            for book, path in ((first, first_path), (second, second_path))
        ]}))
        catalog = cast(Catalog, SimpleNamespace(directory=self.root.parent))
        def select(*args, **kwargs):
            return second if args[2] == second.asset else select_candidate(*args, **kwargs)

        with (patch.dict('os.environ', {'BOOKSYS_READING_ALLOWLIST': str(plan)}),
              patch('library.reading.configured', return_value=self.publisher),
              patch('library.reading.select_candidate', side_effect=select)):
            pilot = ReadingPilot(catalog, self.root.parent)
            self.assertIsNone(pilot.step())
            self.assertFalse(gone.parent.exists())
            self.assertEqual(pilot.step(), second.asset)
            self.assertEqual((self.root / second_path).read_bytes(), data)
            self.assertIsNone(pilot.step())
            self.assertFalse(gone.parent.exists())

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
              patch('library.reading.select_candidate', return_value=book)):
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

    def test_legacy_pending_replacement_proves_a_prior_publication(self) -> None:
        book = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(book, target)
        revised = self.candidate(b'staged revision')
        records = self.publisher.records()
        records[book.issue_key].update(previous=book.sha256, sha256=revised.sha256, pending=True)
        self.publisher.save(records)
        (self.root / target).unlink()

        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        self.assertEqual(restarted.publish(revised, target), 'already_published')
        alternative = self.candidate(b'other source', asset='c')
        self.assertEqual(restarted.publish(alternative, None), 'already_published')
        self.assertFalse((self.root / target).exists())

        another = self.candidate(b'independent first write', asset='b', issue='2')
        self.assertEqual(restarted.publish(another, 'bd/Old series/T02 - The first.cbz'), 'published')
        self.assertEqual(restarted.records()[book.issue_key], records[book.issue_key])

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


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'),
                     'Requires an isolated PostgreSQL fixture')
class ContinuousReadingTests(unittest.TestCase):
    def test_discovers_after_cutover_and_skips_revised_admission(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        def admit(title: str) -> str:
            state = catalog.working_set('identify', {'assets': [asset_id]})
            state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
                'family': 'BD', 'series': 'Old series', 'number': 4, 'title': title}}
            catalog.save(state, expected=state['revision'])
            # Intent time can precede cutover. The committed copy is stamped later.
            with patch('library.admission.now', return_value='2026-01-01T00:00:00+00:00'):
                admission = AdmissionPublisher(catalog, reception, library, isolated=True)
                first = admission.publish_asset(asset_id)
                self.assertEqual(admission.publish_asset(asset_id), first)
                return first['id']

        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        admit('Before cutover')
        cutoff = datetime.now(timezone.utc)
        work.add('reading', asset_id, input_rev='obsolete', method='reading-copy-v1:old-cutoff')
        normal = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(normal.close)
        normal.step()
        self.assertEqual(list(reading.iterdir()), [])
        self.assertEqual(work.counts('reading'), {'reading': {'ready': 1}})

        initial_operation = admit('After cutover')
        restarted = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(restarted.close)
        restarted.step()
        target = reading / 'bd/Old series/T04 - After cutover.cbz'
        self.assertTrue(target.is_file())
        first = target.read_bytes()
        original_bytes = original.read_bytes()

        def unavailable() -> None:
            raise OSError('Isolated reading storage unavailable')

        with patch.object(publisher, 'check_mount', unavailable):
            updated_operation = admit('Improved metadata')
            self.assertNotEqual(updated_operation, initial_operation)
            work.add('copies', asset_id, input_rev='normal-copy-sha', method='copies')
            copied = work.claim('copies', 'copies')
            assert copied is not None
            self.assertTrue(work.done(copied))
            restarted_again = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(restarted_again.close)
            restarted_again.after = 'f' * 64  # The regular admission sweep has passed this asset.
            restarted_again.step()
        self.assertEqual(target.read_bytes(), first)
        target.write_bytes(b'Komga-edited content')
        restarted_again.step()
        self.assertEqual(target.read_bytes(), b'Komga-edited content')
        with catalog.backend()._database.connection() as db:
            row = db.execute("SELECT state, input_rev FROM work_items WHERE stage='reading' AND item=%s",
                             (asset_id,)).fetchone()
        self.assertEqual(row, ('done', initial_operation))

        # Previously queued work for a revised operation settles without reading its source or target.
        target.unlink()
        target.parent.rmdir()
        work.add('reading', asset_id, input_rev=updated_operation, method=restarted_again.method)
        with patch('library.reading_continuous.select_candidate', side_effect=AssertionError('unexpected source')):
            restarted_again.step()
        self.assertFalse(target.parent.exists())
        self.assertEqual(work.counts('reading'), {'reading': {'done': 1}})
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_external_only_admission_stays_outside_and_unmanaged_copy_is_visible(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        # The admission can read the same synthetic original through either source seam.
        origin_id = catalog.get('assets', asset_id)['origins'][0]
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        native_source = state['origins'][origin_id]['source']
        state['origins'][origin_id]['source'] = 'external:' + str(original.relative_to(reception))
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'Comics', 'series': 'Archived series', 'number': 7, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        cutoff = datetime.now(timezone.utc)
        with patch('library.intake.EXTERNAL_ROOT', reception):
            AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        archived = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(archived.close)
        archived.step()
        self.assertEqual(list(reading.iterdir()), [])

        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id]['source'] = native_source
        state['assets'][asset_id]['work_result']['work']['title'] = 'Other title'
        catalog.save(state, expected=state['revision'])
        AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        target = reading / 'comics/Archived series/T07 - Other title.cbz'
        target.parent.mkdir(parents=True, mode=0o755)
        target.parent.parent.chmod(0o755)
        target.write_bytes(b'local collection')

        native = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(native.close)
        native.step()
        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        self.assertEqual(work.counts('reading'), {'reading': {'waiting': 1}})
        events = work.events('reading', asset_id)
        self.assertIn('Unmanaged reading target already exists', events[0][3])
        self.assertEqual(target.read_bytes(), b'local collection')


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'),
                     'Requires an isolated PostgreSQL fixture')
class IntegralReadingTests(unittest.TestCase):
    def test_exact_integral_uses_its_own_stable_path_beside_numbered_issues(self) -> None:
        from dataclasses import replace
        import json
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading import ReadingPilot, candidate
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        origin_id = catalog.get('assets', asset_id)['origins'][0]
        source = original.parent / 'Old series (2020) #INT005 - Complete.cbz'
        original.rename(source)
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id].update(source='external:' + str(source.relative_to(reception)),
                                          path=str(source.relative_to(reception)))
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'title': 'Complete', 'number': 5, 'integral': True}}
        catalog.save(state, expected=state['revision'])
        with patch('library.intake.EXTERNAL_ROOT', reception):
            AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)

        with self.assertRaises(LibraryError):
            candidate(catalog, library, asset_id)
        book = candidate(catalog, library, asset_id, allow_integrals=True)

        contents = b'numbered tome'
        issue = base / 'numbered.cbz'
        issue.write_bytes(contents)
        numbered = Candidate('f' * 64, hashlib.sha256(contents).hexdigest(),
                             issue, 'BD', 'Old series', '5', 'Numbered')
        publisher.publish(numbered, 'bd/Old series/T05 - Numbered.cbz')
        target = 'bd/Old series/Intégrale 05 - Complete.cbz'
        self.assertEqual(publisher.target(book), target)
        plan = base / 'list.json'
        entry = {'asset': book.asset, 'sha256': book.sha256, 'target': target}
        duplicate = {'asset': 'f' * 64, 'sha256': 'c' * 64,
                     'target': 'bd/Old series/Intégrale 06.cbz'}
        plan.write_text(json.dumps({'schema': 1, 'entries': [entry, duplicate]}))
        with (patch.dict('os.environ', {'BOOKSYS_READING_ALLOWLIST': str(plan)}),
              patch('library.reading.configured', return_value=publisher)):
            pilot = ReadingPilot(catalog, library)
            with self.assertRaisesRegex(LibraryError, 'multiple integrals'):
                pilot.step()
            self.assertFalse((reading / target).exists())
            plan.write_text(json.dumps({'schema': 1, 'entries': [entry]}))
            self.assertEqual(pilot.step(), asset_id)
            self.assertIsNone(pilot.step())
        self.assertEqual((reading / target).read_bytes(), book.source.read_bytes())
        self.assertEqual((reading / 'bd/Old series/T05 - Numbered.cbz').read_bytes(), contents)

        self.assertEqual(publisher.target(replace(book, title='Corrected title')), target)
        self.assertEqual(publisher.target(replace(book, asset='e' * 64, issue='6')), target)

        numbered_label = source.parent / 'Old series (2020) #05.cbz'
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id].update(source='external:' + str(numbered_label.relative_to(reception)),
                                          path=str(numbered_label.relative_to(reception)))
        catalog.save(state, expected=state['revision'])
        with self.assertRaisesRegex(LibraryError, 'confirmed integral marker'):
            candidate(catalog, library, asset_id, allow_integrals=True)

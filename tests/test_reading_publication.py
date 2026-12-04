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
        self.publisher.publish(updated, target)
        self.assertEqual((self.root / target).read_bytes(), b'edited CBZ')

        second = self.candidate(b'new arrival', title='The second', asset='b', issue='2')
        next_target = 'bd/Old series/T02 - The second.cbz'
        self.publisher.publish(second, next_target)
        self.assertEqual(len(list((self.root / 'bd/Old series').glob('*.cbz'))), 2)
        self.assertEqual((self.root / next_target).read_bytes(), b'new arrival')

    def test_confirmed_removal_stays_removed_after_restart_and_metadata_update(self) -> None:
        first = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(first, target)
        (self.root / target).unlink()

        self.publisher.observe_removals('')
        updated = self.candidate(b'edited CBZ', title='Corrected title')
        self.assertEqual(self.publisher.publish(updated, target), 'missing')
        self.publisher.confirm_removal(first.asset, first.sha256, target)

        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        self.assertEqual(restarted.publish(updated, target), 'removed')
        self.assertFalse((self.root / target).exists())
        self.assertEqual(self.source.read_bytes(), b'edited CBZ')

    def test_a_rename_does_not_confirm_removal_and_returned_bytes_can_be_updated(self) -> None:
        first = self.candidate()
        relative = 'bd/Old series/T01 - The first.cbz'
        destination = self.root / relative
        renamed = destination.with_name('Renamed externally.cbz')
        self.publisher.publish(first, relative)
        destination.rename(renamed)

        def unavailable() -> None:
            raise OSError('reading NFS unavailable')

        offline = ReadingPublisher(self.root, self.root.parent, check_mount=unavailable)
        with self.assertRaisesRegex(OSError, 'NFS unavailable'):
            offline.confirm_removal(first.asset, first.sha256, relative)
        self.publisher.observe_removals('')
        self.assertEqual(self.publisher.publish(first, relative), 'missing')
        self.assertEqual(renamed.read_bytes(), b'first')
        renamed.rename(destination)
        with self.assertRaisesRegex(LibraryError, 'exact absent finalized'):
            self.publisher.confirm_removal(first.asset, first.sha256, relative)
        updated = self.candidate(b'edited CBZ')
        self.assertEqual(self.publisher.publish(updated, relative), 'verified')
        self.assertEqual(destination.read_bytes(), b'edited CBZ')

    def test_currently_pending_first_publication_cannot_be_confirmed_removed(self) -> None:
        from unittest.mock import patch

        book = self.candidate()
        relative = 'bd/Old series/T01 - The first.cbz'
        with patch('library.reading.os.link', side_effect=OSError('unstable storage')):
            with self.assertRaisesRegex(OSError, 'unstable storage'):
                self.publisher.publish(book, relative)
        self.publisher.observe_removals('')
        with self.assertRaisesRegex(LibraryError, 'exact absent finalized'):
            self.publisher.confirm_removal(book.asset, book.sha256, relative)
        self.assertEqual(self.publisher.publish(book, relative), 'verified')
        self.assertEqual((self.root / relative).read_bytes(), b'first')

    def test_explicit_import_adopts_only_confirmed_duplicate_page_removal(self) -> None:
        from dataclasses import replace
        from io import BytesIO
        from unittest.mock import patch
        from zipfile import ZipFile

        from PIL import Image

        self.enterContext(patch('library.decode.WORK_ROOT', str(self.root.parent)))

        def image(color: str) -> bytes:
            buffer = BytesIO()
            Image.new('RGB', (4, 4), color).save(buffer, format='PNG')
            return buffer.getvalue()

        repeated = image('red')
        unique = image('blue')
        def archive(path: Path, pages: tuple[tuple[str, bytes], ...]) -> bytes:
            with ZipFile(path, 'w') as content:
                for name, data in pages:
                    content.writestr(name, data)
                content.writestr('ComicInfo.xml', '<ComicInfo><Title>The first</Title></ComicInfo>')
            return path.read_bytes()

        before = archive(self.source, (('1.png', repeated), ('2.png', unique), ('3.png', repeated)))
        original = replace(self.candidate(before), operation='a' * 32)
        relative = 'bd/Old series/T01 - The first.cbz'
        destination = self.root / relative
        self.publisher.publish(original, relative)

        wrong = archive(destination, (('1.png', repeated), ('3.png', repeated)))
        self.assertEqual(self.publisher.publish(original, relative), 'conflict')
        with self.assertRaisesRegex(LibraryError, 'duplicate bytes'):
            self.publisher.import_edit(original, original.sha256, hashlib.sha256(wrong).hexdigest(), relative)
        self.assertEqual(destination.read_bytes(), wrong)

        corrected = archive(destination, (('1.png', repeated), ('2.png', unique)))
        after = hashlib.sha256(corrected).hexdigest()
        self.assertEqual(self.publisher.import_edit(original, original.sha256, after, relative), ['3.png'])
        self.assertEqual((self.root / '.booksys' / 'edited' / (after + '.cbz')).read_bytes(), corrected)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(destination.read_bytes(), corrected)

        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        self.assertEqual(restarted.import_edit(original, original.sha256, after, relative), ['3.png'])
        updated = self.candidate(b'new Booksys bytes')
        self.assertEqual(restarted.publish(updated, relative), 'edited')
        self.assertEqual(destination.read_bytes(), corrected)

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

    def test_pilot_rotates_a_missing_copy_and_retries_after_restoration(self) -> None:
        import json
        from dataclasses import replace
        from types import SimpleNamespace
        from typing import cast
        from unittest.mock import patch

        from library.catalog import Catalog
        from library.reading import ReadingPilot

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
        candidates = {first.asset: first, second.asset: second}
        with (patch.dict('os.environ', {'BOOKSYS_READING_ALLOWLIST': str(plan)}),
              patch('library.reading.configured', return_value=self.publisher),
              patch('library.reading.candidate', side_effect=lambda *args, **kwargs: candidates[args[2]])):
            pilot = ReadingPilot(catalog, self.root.parent)
            self.assertIsNone(pilot.step())
            self.assertFalse(gone.parent.exists())
            self.assertEqual(pilot.step(), second.asset)
            self.assertEqual((self.root / second_path).read_bytes(), data)
            gone.parent.mkdir(mode=0o755)
            gone.write_bytes(b'first')
            gone.chmod(0o644)
            self.assertEqual(pilot.step(), first.asset)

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

    def test_update_does_not_recreate_a_series_removed_during_staging(self) -> None:
        from shutil import copyfileobj
        from unittest.mock import patch

        relative = 'bd/Old series/T01 - The first.cbz'
        destination = self.root / relative
        self.publisher.publish(self.candidate(), relative)
        updated = self.candidate(b'edited CBZ')

        def remove_after_copy(source, output) -> None:
            copyfileobj(source, output)
            destination.unlink()
            destination.parent.rmdir()

        with patch('library.reading.shutil.copyfileobj', side_effect=remove_after_copy):
            with self.assertRaises(FileNotFoundError):
                self.publisher.publish(updated, relative)
        self.assertFalse(destination.parent.exists())

    def test_damaged_journal_blocks_reading_without_replacing_files(self) -> None:
        book = self.candidate()
        target = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(book, target)
        (self.root / '.booksys/reading.yaml').write_text('issues: [')
        update = self.candidate(b'edited CBZ')
        with self.assertRaisesRegex(LibraryError, 'Invalid reading publication journal'):
            self.publisher.publish(update, target)
        self.assertEqual((self.root / target).read_bytes(), b'first')

    def test_continuous_replaces_a_superseded_pending_revision_at_the_same_path(self) -> None:
        from unittest.mock import patch

        first = self.candidate()
        relative = 'bd/Old series/T01 - The first.cbz'
        self.publisher.publish(first, relative)

        update = self.candidate(b'edited CBZ', title='New title')
        target = self.root / relative
        replace = os.replace

        def interrupt_cutover(source: Path, destination: Path) -> None:
            if destination == target:
                raise OSError('interrupted before replacement')
            replace(source, destination)

        with patch('library.reading.os.replace', side_effect=interrupt_cutover):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.publisher.publish(update, relative)
        self.assertEqual(target.read_bytes(), b'first')

        newest = self.candidate(b'corrected again', title='Better title')
        self.publisher.publish(newest, relative, allow_superseded=True)
        self.assertEqual(target.read_bytes(), b'corrected again')
        self.assertEqual(list(target.parent.glob('*.cbz')), [target])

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
    def test_cli_import_binds_a_real_committed_admission_operation(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from unittest.mock import patch
        from zipfile import ZipFile

        import yaml

        from library.admission import AdmissionPublisher
        from library.reading import candidate, main
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset = setup_library(base, self, pages=2)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        state = catalog.working_set('identify', {'assets': [asset]})
        state['assets'][asset]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'number': 4, 'title': 'Duplicate page'}}
        catalog.save(state, expected=state['revision'])
        admission = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset)
        book = candidate(catalog, library, asset)
        self.assertEqual(book.operation, admission['id'])
        self.assertRegex(book.operation, r'^[0-9a-f]{32}$')

        target = publisher.target(book)
        publisher.publish(book, target)
        current = reading / target
        changed = current.with_suffix('.tmp')
        original_bytes = original.read_bytes()
        with ZipFile(current) as source, ZipFile(changed, 'w') as edited:
            for name in source.namelist():
                if name != '002.png':
                    edited.writestr(name, source.read(name))
        changed.chmod(0o644)
        os.replace(changed, current)
        corrected_bytes = current.read_bytes()
        corrected_sha256 = hashlib.sha256(corrected_bytes).hexdigest()

        output = StringIO()
        argv = ['reading', '--state', str(catalog.directory), '--library', str(library),
                '--import-edit', asset, book.sha256, corrected_sha256, target]
        with (patch('library.reading.configured', return_value=publisher),
              patch('sys.argv', argv), redirect_stdout(output)):
            main()
        self.assertEqual(json.loads(output.getvalue())['removed_pages'], ['002.png'])
        receipt = yaml.safe_load((reading / '.booksys/reading-edits.yaml').read_text())
        self.assertEqual(receipt['issues'][book.issue_key]['operation'], admission['id'])
        self.assertEqual(current.read_bytes(), corrected_bytes)
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_discovers_commits_after_cutover_and_an_update_at_the_same_path(self) -> None:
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

        def admit(title: str) -> None:
            state = catalog.working_set('identify', {'assets': [asset_id]})
            state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
                'family': 'BD', 'series': 'Old series', 'number': 4, 'title': title}}
            catalog.save(state, expected=state['revision'])
            # Intent time can precede cutover. The committed copy is stamped later.
            with patch('library.admission.now', return_value='2026-01-01T00:00:00+00:00'):
                admission = AdmissionPublisher(catalog, reception, library, isolated=True)
                first = admission.publish_asset(asset_id)
                self.assertEqual(admission.publish_asset(asset_id), first)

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

        admit('After cutover')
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
            admit('Improved metadata')
            work.add('copies', asset_id, input_rev='normal-copy-sha', method='copies')
            copied = work.claim('copies', 'copies')
            assert copied is not None
            self.assertTrue(work.done(copied))
            restarted_again = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(restarted_again.close)
            restarted_again.after = 'f' * 64  # The regular admission sweep has passed this asset.
            restarted_again.step()
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(work.counts('reading'), {'reading': {'ready': 1}})
        from library.primitives import LibraryLockBusy
        with patch.object(publisher, 'observe_removals', side_effect=LibraryLockBusy('reading audit contended')):
            restarted_again.step()
        restarted_again.step()
        self.assertNotEqual(target.read_bytes(), first)
        self.assertEqual(list(target.parent.glob('*.cbz')), [target])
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
        with self.assertRaisesRegex(LibraryError, 'different selected copy'):
            publisher.target(replace(book, asset='f' * 64, issue='6'))

        numbered_label = source.parent / 'Old series (2020) #05.cbz'
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id].update(source='external:' + str(numbered_label.relative_to(reception)),
                                          path=str(numbered_label.relative_to(reception)))
        catalog.save(state, expected=state['revision'])
        with self.assertRaisesRegex(LibraryError, 'confirmed integral marker'):
            candidate(catalog, library, asset_id, allow_integrals=True)

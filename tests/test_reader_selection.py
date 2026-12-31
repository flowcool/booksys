"""Reader selection through admission and the catalogue presentation."""
import io
import json
import os
import random
import shutil
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from library.admission import AdmissionPublisher, settle_pending_classified
from library.business_stages import BusinessStages
from library.cli import main, parser, run
from library.codec import value_digest
from library.existing_reader_copies import ExistingReaderCopies
from library.intake import receive
from library.metadata import Providers
from library.operational_state import CopyOperations
from library.primitives import LibraryError
from library.publication import manifest, publication_lock, rename_atomic
from library.readers import sha256
from library.reading import ReadingPublisher
from library.reading_continuous import ReadingContinuous
from library.stage_tasks import StageTasks
from library.work_actor import WorkActor
from library.work_items import WorkItems, WorkWait
from test_library_bundles import comic, inputs as bundle_inputs
from test_library_intake import SOURCE
from test_library_publish import setup_library
from test_library_readers import image_bytes, rar_bytes
from tests.postgres_fixture import create_catalog
from tests.reading_journal_fixture import set_publications, snapshot


class ReaderSelectionTests(unittest.TestCase):
    def copies(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        store, reception, _, key = setup_library(root, self)
        return store, reception, key, AdmissionPublisher(store, reception, root / 'library', isolated=True)

    @staticmethod
    def scan_images(seeds=range(5), *, width=90, height=80, compression=6):
        pages = []
        for seed in seeds:
            rng = random.Random(seed)
            with Image.frombytes('L', (9, 8), bytes(rng.randrange(256) for _ in range(72))) as base:
                with base.resize((width, height), Image.Resampling.NEAREST) as image, io.BytesIO() as data:
                    image.save(data, 'PNG', compress_level=compression)
                    pages.append(data.getvalue())
        return pages

    def add_copy(self, store, reception, index, pages, extension='png'):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.comment = f'container-{index}'.encode()
            for position, page in enumerate(pages, 1):
                archive.writestr(f'{position:03}.{extension}', page)
        return self.add_file(store, reception, index, 'cbz', data.getvalue())

    def scan_pair(self, first_pages, second_pages, *, second_family='BD'):
        store, reception, _, admission = self.copies()
        first = self.add_copy(store, reception, 2, first_pages)
        second = self.add_copy(store, reception, 3, second_pages)
        work = {'family': 'BD', 'series': 'Synthetic series', 'number': 7, 'title': 'Synthetic album'}
        self.identify(store, first, work, '107')
        self.identify(store, second, {**work, 'family': second_family}, '107')
        root = admission.root.parent / 'reading'
        root.mkdir(mode=0o755)
        publisher = ReadingPublisher(root, store.directory, check_mount=lambda: None)
        now = datetime.now(timezone.utc)
        service = ReadingContinuous(store, admission.root, publisher, now, backfill=True)
        self.addCleanup(service.close)
        return store, admission, service, first, second

    def add_file(self, store, reception, index, suffix, data):
        name = f'album-{index}.{suffix}'
        path = reception / 'package' / name
        path.write_bytes(data)
        state = receive(store, reception, {'items': {SOURCE: {'title': 'Album'}}},
            {'submissions': {SOURCE: {'status': 'queued', 'name': 'tracked', 'package_id': 1}}},
            [{'pid': 1, 'name': 'tracked', 'folder': 'package', 'links': [
                {'fid': index, 'name': name, 'status': 0, 'size': path.stat().st_size}]}],
            stable_seconds=.01)
        store.save(state, expected=state['revision'])
        return sha256(path)

    def identify(self, store, key, work, reference=None, edition=None):
        state = store.working_set('admit', {'assets': [key]})
        asset = state['assets'][key]
        asset['work_result'] = {'status': 'identified', 'work': work}
        if reference:
            asset['work_result']['concordant_candidates'] = [
                {'source': 'bedetheque', 'edition_ref': reference}]
        if edition:
            asset['edition'] = edition
        store.save(state, expected=state['revision'])

    def test_classified_identities_follow_asset_revisions(self):
        from library.postgres import DeadlineConnection
        from library.reader_selection import identity
        from library.store import Store

        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()] * 2)
        for key, title in ((first, 'First work'), (second, 'Second work')):
            self.identify(store, key, {'title': title})
            self.assertEqual(publisher.publish_asset(key)['status'], 'classified')
        backend = store.backend()
        scanner = Store(store.directory, authority=backend.authority, database=backend._database)
        execute = DeadlineConnection.execute

        def assert_scan(keys, changed, *, include_excluded=False):
            expected = [(key, identity(summary)) for key, summary in
                        scanner.classified_works(include_excluded=include_excluded)]
            self.assertEqual([key for key, _ in expected], keys)
            with patch.object(DeadlineConnection, 'execute', autospec=True, side_effect=execute) as queries, \
                    patch('library.reader_selection.identity', wraps=identity) as normalize:
                self.assertEqual(scanner.classified_identities(include_excluded=include_excluded), expected)
            reads = [call.args[2][0] for call in queries.call_args_list if 'a.reader_identity' in call.args[1]]
            self.assertEqual(reads, [changed] if changed else [])
            self.assertEqual(normalize.call_count, len(changed))

        assert_scan([first, second], [first, second])
        assert_scan([first, second], [])
        self.identify(store, first, {'title': 'Revised work'}, '123', 'revised edition')
        assert_scan([first, second], [first])
        state = store.working_set('admit', {'assets': [second]})
        state['assets'][second]['disposition'] = 'exclude'
        store.save(state, expected=state['revision'])
        assert_scan([first], [])
        assert_scan([first, second], [second], include_excluded=True)
        third = self.add_copy(store, reception, 3, [image_bytes()] * 3)
        self.identify(store, third, {'title': 'Third work'})
        self.assertEqual(publisher.publish_asset(third)['status'], 'classified')
        assert_scan([first, third], [third])
        assert_scan([first, second, third], [], include_excluded=True)

    def strand_copy(self, publisher, key, phase):
        def crash(at, operation):
            if at == phase:
                raise RuntimeError('publication interrupted')
        writer = AdmissionPublisher(publisher.store, publisher.reception, publisher.root,
                                    isolated=True, local_recovery=True, fault=crash)
        with self.assertRaisesRegex(RuntimeError, 'publication interrupted'):
            writer.publish_asset(key)
        operation, = [op for op in writer.operations.for_asset(key, writer.operation_applies)
                      if op['phase'] == phase]
        return operation

    def strand_replacement(self, publisher, key):
        self.identify(publisher.store, key, {'title': 'Original work'})
        publisher.publish_asset(key)
        previous = publisher.store.get('assets', key)['admission']
        self.identify(publisher.store, key, {'title': 'Replacement work'})
        return previous, self.strand_copy(publisher, key, 'published')

    def strand_after_previous_move(self, publisher, key):
        store = publisher.store
        self.assertEqual(publisher.publish_asset(key)['status'], 'holding')
        previous = store.get('assets', key)['admission']
        self.identify(store, key, {'title': 'Replacement work'})
        with patch.object(store, 'prepare', side_effect=RuntimeError('catalogue write interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'catalogue write interrupted'):
                publisher.publish_asset(key)
        stranded, = [op for op in publisher.operations.pending_classified_records() if op['asset'] == key]
        self.assertEqual(stranded['phase'], 'published')
        self.assertTrue(stranded['conflict'])
        self.assertEqual(stranded['previous'], previous)
        self.assertEqual(store.get('assets', key)['admission'], previous)
        self.assertFalse((publisher.root / previous['target']).exists())
        self.assertEqual(manifest(publisher.recovery / stranded['id']), previous['manifest'])
        self.assertEqual(manifest(publisher.root / stranded['target']), stranded['manifest'])
        self.assertFalse((publisher.recovery / (stranded['id'] + '-unadmitted')).exists())
        return previous, stranded

    def assert_published_rollback(self, publisher, previous, stranded):
        self.assertEqual(publisher.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertFalse((publisher.root / stranded['target']).exists())
        self.assertFalse((publisher.recovery / stranded['id']).exists())
        self.assertEqual(manifest(publisher.recovery / (stranded['id'] + '-unadmitted')), stranded['manifest'])
        self.assertEqual(publisher.store.get('assets', stranded['asset'])['admission'], previous)
        self.assertEqual(manifest(publisher.root / previous['target']), previous['manifest'])

    def test_stale_first_holding_copy_is_retained_and_worker_commits_current_copy(self):
        store, reception, key, publisher = self.copies()
        stranded = self.strand_copy(publisher, key, 'published')
        self.assertEqual(stranded['status'], 'holding')
        self.assertIsNone(stranded['previous'])
        target = publisher.root / stranded['target']
        self.assertEqual(manifest(target), stranded['manifest'])

        state = store.working_set('admit', {'assets': [key]})
        state['assets'][key]['work_result'] = {'status': 'review', 'work': {}, 'reason': 'New evidence'}
        store.save(state, expected=state['revision'])
        backend = store.backend()
        StageTasks.upgrade(backend)
        tasks = StageTasks(backend)
        work = WorkItems(backend._database, max_attempts={'copies': 3})
        self.addCleanup(work.close)
        stages = BusinessStages(store, reception, publisher.root,
                                Providers(store.directory / 'cache'), isolated=True)
        actor = WorkActor(backend, work, 'copies', lambda task, stamp: stages.execute(task, now=stamp),
                          receipt=stages.receipt)
        now = datetime.now(timezone.utc)

        with patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'metadata,copies'}):
            stages.discover(tasks, now=now, keys=[key])
            first = work.claim('copies', 'interrupted-worker', now=now)
            self.assertIsNotNone(first)
            self.assertTrue(work.retry(first, 'inputs changed', timedelta(0), now=now))
            self.assertEqual(actor.step(now=now), 'done')

        fresh = store.get('assets', key)['admission']
        self.assertEqual(fresh['target'], stranded['target'])
        self.assertNotEqual(fresh['operation'], stranded['id'])
        self.assertEqual(publisher.operations.get(fresh['operation'])['phase'], 'committed')
        self.assertEqual(publisher.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertEqual(manifest(target), fresh['manifest'])
        self.assertNotEqual(fresh['manifest']['fiche.md'], stranded['manifest']['fiche.md'])
        self.assertEqual(manifest(publisher.recovery / (stranded['id'] + '-unadmitted')), stranded['manifest'])

    def test_worker_recovers_a_replacement_interrupted_after_the_previous_move(self):
        store, _, key, publisher = self.copies()
        previous, stranded = self.strand_after_previous_move(publisher, key)
        prepared = []
        worker = AdmissionPublisher(store, publisher.reception, publisher.root,
                                    isolated=True, local_recovery=True, prepared=prepared)
        worker.reconcile(asset=key)
        self.assertEqual([row.value['id'] for row in prepared[0].completions], [stranded['id']])
        self.assertEqual(manifest(publisher.root / stranded['target']), stranded['manifest'])
        self.assertEqual(manifest(publisher.recovery / stranded['id']), previous['manifest'])

    def test_first_holding_rollback_resumes_after_target_move(self):
        store, _, key, publisher = self.copies()
        stranded = self.strand_copy(publisher, key, 'published')
        self.identify(store, key, {'title': 'Current work'})
        target = publisher.root / stranded['target']
        retained = publisher.recovery / (stranded['id'] + '-unadmitted')

        def crash_after_rename(source, destination, **options):
            rename_atomic(source, destination, **options)
            if destination == retained:
                raise RuntimeError('rollback interrupted')

        with patch('library.admission.rename_atomic', side_effect=crash_after_rename):
            with self.assertRaisesRegex(RuntimeError, 'rollback interrupted'):
                publisher.reconcile(asset=key)

        self.assertEqual(publisher.operations.get(stranded['id']), stranded)
        self.assertIsNone(store.get('assets', key).get('admission'))
        self.assertFalse(target.exists())
        self.assertEqual(manifest(retained), stranded['manifest'])
        publisher.reconcile(asset=key)
        publisher.reconcile(asset=key)
        self.assertEqual(publisher.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertEqual(manifest(retained), stranded['manifest'])
        self.assertIsNone(store.get('assets', key).get('admission'))

    def test_first_holding_rollback_refuses_changed_owner_missing_drift_or_collision(self):
        for damage, reason in (
                ('owner', 'Admission differs from its committed operation'),
                ('missing', 'Published admission target is missing'),
                ('drifted', 'Managed file drift'),
                ('retained-drift', 'Managed file drift'),
                ('collision', 'Unadmitted recovery target already exists'),
                ('unexpected-recovery', 'Unexpected previous admission recovery')):
            with self.subTest(damage=damage):
                store, _, key, publisher = self.copies()
                stranded = self.strand_copy(publisher, key, 'published')
                self.identify(store, key, {'title': 'Current work'})
                target = publisher.root / stranded['target']
                retained = publisher.recovery / (stranded['id'] + '-unadmitted')
                recovery = publisher.recovery / stranded['id']
                if damage == 'owner':
                    state = store.working_set('admit', {'assets': [key]})
                    state['assets'][key]['admission'] = {
                        **{field: stranded[field] for field in ('status', 'target', 'manifest', 'signature')},
                        'operation': 'a' * 32,
                    }
                    with self.assertRaisesRegex(LibraryError, reason):
                        store.save(state, expected=state['revision'])
                    self.assertEqual(manifest(target), stranded['manifest'])
                    continue
                elif damage == 'missing':
                    target.rename(publisher.recovery / 'outside-this-journal')
                elif damage == 'drifted':
                    (target / 'fiche.md').write_bytes(b'changed')
                elif damage == 'retained-drift':
                    target.rename(retained)
                    (retained / 'fiche.md').write_bytes(b'changed')
                elif damage == 'collision':
                    shutil.copytree(target, retained)
                else:
                    shutil.copytree(target, recovery)
                current = store.get('assets', key).get('admission')
                before = [manifest(path) if path.exists() else None for path in (target, retained, recovery)]
                with self.assertRaisesRegex(LibraryError, reason):
                    publisher.reconcile(asset=key)
                self.assertEqual(publisher.operations.get(stranded['id']), stranded)
                self.assertEqual(store.get('assets', key).get('admission'), current)
                self.assertEqual([manifest(path) if path.exists() else None
                                  for path in (target, retained, recovery)], before)

    def test_stale_periodical_replacement_restores_previous_holding_before_retry(self):
        store, reception, key, publisher = self.copies()
        self.assertEqual(publisher.publish_asset(key)['status'], 'holding')
        previous = store.get('assets', key)['admission']

        def periodical(number):
            state = store.working_set('admit', {'assets': [key]})
            state['assets'][key]['work_result'] = {
                'status': 'periodical', 'work': {'series': 'Fillette', 'number': number},
            }
            store.save(state, expected=state['revision'])

        periodical('12')
        with patch.object(store, 'prepare', side_effect=RuntimeError('catalogue write interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'catalogue write interrupted'):
                publisher.publish_asset(key)
        stranded, = [operation for operation in publisher.operations.for_asset(key, publisher.operation_applies)
                     if operation['phase'] == 'published']
        self.assertEqual(stranded['status'], 'periodical')
        self.assertEqual(stranded['previous'], previous)
        self.assertFalse((publisher.root / previous['target']).exists())
        self.assertEqual(manifest(publisher.recovery / stranded['id']), previous['manifest'])
        periodical('13')

        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
        worker.reconcile(asset=key)
        self.assert_published_rollback(publisher, previous, stranded)
        fresh = worker.publish_asset(key)
        self.assertEqual(fresh['phase'], 'committed')
        self.assertEqual(fresh['status'], 'periodical')
        self.assertEqual(Path(fresh['target']).parts[:3], ('Périodiques', 'Fillette', '13'))
        self.assertEqual(store.get('assets', key)['admission']['operation'], fresh['id'])
        self.assertEqual(manifest(publisher.root / fresh['target']), fresh['manifest'])
        self.assertEqual(manifest(publisher.recovery / (stranded['id'] + '-unadmitted')), stranded['manifest'])
        self.assertEqual(manifest(publisher.recovery / fresh['id']), previous['manifest'])

    def test_stale_holding_replacement_restores_classified_copy_before_retry(self):
        store, reception, key, publisher = self.copies()
        self.identify(store, key, {'title': 'Original work'})
        self.assertEqual(publisher.publish_asset(key)['status'], 'classified')
        previous = store.get('assets', key)['admission']

        state = store.working_set('admit', {'assets': [key]})
        state['assets'][key]['work_result'] = {'status': 'review', 'work': {}}
        store.save(state, expected=state['revision'])
        with patch.object(store, 'prepare', side_effect=RuntimeError('catalogue write interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'catalogue write interrupted'):
                publisher.publish_asset(key)
        stranded, = [op for op in publisher.operations.for_asset(key, publisher.operation_applies)
                     if op['phase'] == 'published']
        self.assertEqual(stranded['status'], 'holding')
        self.assertEqual(stranded['previous'], previous)
        self.assertFalse((publisher.root / previous['target']).exists())
        self.assertEqual(manifest(publisher.recovery / stranded['id']), previous['manifest'])

        self.identify(store, key, {'title': 'Current work'})
        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
        worker.reconcile(asset=key)
        self.assert_published_rollback(publisher, previous, stranded)

        fresh = worker.publish_asset(key)
        self.assertEqual(fresh['phase'], 'committed')
        self.assertNotEqual(fresh['id'], stranded['id'])
        self.assertEqual(store.get('assets', key)['admission']['operation'], fresh['id'])
        self.assertEqual(manifest(publisher.root / fresh['target']), fresh['manifest'])
        self.assertEqual(manifest(publisher.recovery / fresh['id']), previous['manifest'])

    def test_published_rollback_restores_previous_holding_copy(self):
        store, _, key, publisher = self.copies()
        previous, stranded = self.strand_after_previous_move(publisher, key)
        self.identify(store, key, {'title': 'Current work'})

        with publication_lock(store.directory, publisher.root):
            self.assertTrue(settle_pending_classified(store, publisher.root, publisher.operations))
            self.assertFalse(settle_pending_classified(store, publisher.root, publisher.operations))

        self.assert_published_rollback(publisher, previous, stranded)
        with zipfile.ZipFile(publisher.root / previous['target'] / 'book.cbz') as book:
            self.assertIsNone(book.testzip())

    def test_automatic_retirement_reclaims_revised_private_cbz_after_restart(self):
        from datetime import datetime, timezone

        from library.reading import ReadingPublisher, candidate
        from library.reading_continuous import ReadingContinuous
        from reading_relocation_fixture import record_move
        from library.reading_retirement import ReadingRetirement, main as retirement_main, receipt_for

        store, reception, key, publisher = self.copies()
        work = {'family': 'BD', 'series': 'Fixture', 'number': 1, 'title': 'First'}
        self.identify(store, key, work, '12345')
        first = publisher.publish_asset(key)
        reading_root = publisher.root.parent / 'reading'
        reading_root.mkdir(mode=0o755)
        reading = ReadingPublisher(reading_root, store.directory, check_mount=lambda: None, paused=True)
        book = candidate(store, publisher.root, key)
        legacy = 'bd/Fixture/T01 - First.cbz'
        public = reading_root / legacy
        public.parent.mkdir(parents=True, mode=0o755)
        public.parent.parent.chmod(0o755)
        public.parent.chmod(0o755)
        edited = b'edited Komga file'
        reading.private.mkdir(mode=0o700)
        set_publications(reading, {book.issue_key: {'asset': key, 'sha256': book.sha256, 'target': legacy,
                                      'previous': '', 'pending': False}})
        immutable = snapshot(reading)

        self.identify(store, key, {**work, 'title': 'Revised'}, '12345')
        current = publisher.publish_asset(key)
        current_digest = current['manifest']['book.cbz']
        published_digest = first['manifest']['book.cbz']
        self.assertNotEqual(current_digest, published_digest)
        path = publisher.root / current['target']
        with self.assertRaisesRegex(LibraryError, 'Exact completed reading handoff is missing'):
            ReadingRetirement(store, reception, publisher.root, reading).run(
                key, current['id'], current_digest, action='retire-and-reclaim', published_sha=current_digest)
        self.assertEqual(manifest(path), current['manifest'])

        # The worker may restart after publication and before it schedules retirement.
        worker = ReadingContinuous(store, publisher.root, reading, datetime.now(timezone.utc), reception=reception)
        self.addCleanup(worker.close)
        worker.retire_step()
        self.assertEqual(worker.retirement_work.counts('reading-retire'), {'reading-retire': {'done': 1}})
        self.assertEqual(manifest(path), {'fiche.md': current['manifest']['fiche.md']})
        self.assertFalse(public.exists())
        admission = store.get('assets', key)['admission']
        receipt = receipt_for(publisher.root, admission)
        self.assertEqual(receipt['reading']['sha256'], published_digest)
        self.assertEqual(receipt['manifest']['book.cbz'], current_digest)
        self.assertEqual(publisher.publish_asset(key)['id'], current['id'])

        public.write_bytes(edited)
        original_inode = public.stat().st_ino
        effective = reading_root / 'bd/Fixture/Fixture v01 - Revised.cbz'
        public.rename(effective)
        record_move(reading, book.issue_key, legacy, str(effective.relative_to(reading_root)))
        self.assertEqual(effective.read_bytes(), edited)
        self.assertEqual(effective.stat().st_ino, original_inode)
        self.assertFalse(public.exists())
        self.assertEqual(snapshot(reading).records, immutable.records)
        self.assertEqual(receipt_for(publisher.root, admission), receipt)
        worker.retire_step()
        arguments = ['reading_retirement', '--state', str(store.directory), '--reception', str(reception),
                     '--library', str(publisher.root), 'restore', key, current['id'], current_digest,
                     '--published-sha256', published_digest]
        output = io.StringIO()
        with patch('sys.argv', arguments), patch('library.reading_retirement.configured', return_value=reading), \
                redirect_stdout(output):
            retirement_main()
        self.assertEqual(json.loads(output.getvalue())['status'], 'restored')
        self.assertEqual(manifest(path), current['manifest'])
        self.assertFalse(public.exists())

    def test_first_automatic_reclaim_proves_identical_public_bytes(self):
        from library.reading import ReadingPublisher, candidate
        from reading_relocation_fixture import record_move
        from library.reading_retirement import ReadingRetirement, main as retirement_main, receipt_for, seal_for

        store, reception, key, publisher = self.copies()
        self.identify(store, key, {'family': 'BD', 'series': 'Fixture', 'number': 1, 'title': 'First'}, '12345')
        current = publisher.publish_asset(key)
        private = publisher.root / current['target'] / 'book.cbz'
        original = reception / 'package/album.cbz'
        original_bytes = original.read_bytes()
        expected = current['manifest']['book.cbz']
        root = publisher.root.parent / 'reading'
        root.mkdir(mode=0o755)
        reading = ReadingPublisher(root, store.directory, check_mount=lambda: None)
        book = candidate(store, publisher.root, key)
        public = root / reading.target(book)
        reading.publish(book, None)
        same_bytes = public.read_bytes()
        retirement = ReadingRetirement(store, reception, publisher.root, reading)
        args = (key, current['id'], expected)

        with patch.object(retirement, '_reconstruct', side_effect=AssertionError('unexpected reconstruction')):
            reservations = reading.records()
            legacy = public.with_name('T01 - First.cbz')
            public.rename(legacy)
            set_publications(reading, {book.issue_key: {**reservations[book.issue_key], 'target': str(legacy.relative_to(root))}})
            legacy.rename(public)
            record_move(reading, book.issue_key, str(legacy.relative_to(root)), str(public.relative_to(root)))
            with self.assertRaisesRegex(AssertionError, 'unexpected reconstruction'):
                retirement.run(*args, action='retire-and-reclaim')
            from library.reading_relocation import ReadingRelocation
            ReadingRelocation(reading).journal.unlink()
            set_publications(reading, reservations, {})

            public.unlink()
            with self.assertRaises(FileNotFoundError):
                retirement.run(*args, action='retire-and-reclaim')
            public.write_bytes(b'changed')
            public.chmod(0o644)
            with self.assertRaisesRegex(LibraryError, 'bytes changed'):
                retirement.run(*args, action='retire-and-reclaim')
            public.write_bytes(same_bytes)
            original.write_bytes(b'changed')
            with self.assertRaisesRegex(LibraryError, 'bytes changed'):
                retirement.run(*args, action='retire-and-reclaim')
            original.write_bytes(original_bytes)
            alias = public.with_name(public.name.upper())
            alias.write_bytes(b'case collision')
            with self.assertRaisesRegex(AssertionError, 'unexpected reconstruction'):
                retirement.run(*args, action='retire-and-reclaim')
            alias.unlink()
            with patch.object(retirement.operations, 'has_nonterminal', return_value=True):
                with self.assertRaisesRegex(LibraryError, 'Admission recovery is pending'):
                    retirement.run(*args, action='retire-and-reclaim')
            with patch('library.reading_retirement.atomic_yaml', side_effect=RuntimeError('before receipt')):
                with self.assertRaisesRegex(RuntimeError, 'before receipt'):
                    retirement.run(*args, action='retire-and-reclaim')
            self.assertEqual(private.read_bytes(), same_bytes)
            self.assertIsNone(receipt_for(publisher.root, store.get('assets', key)['admission']))
            reclaimed = retirement.run(*args, action='retire-and-reclaim')

        self.assertEqual(reclaimed['status'], 'reclaimed')
        self.assertFalse(private.exists())
        self.assertEqual(public.read_bytes(), same_bytes)
        self.assertEqual(original.read_bytes(), original_bytes)
        retained = Path(reclaimed['recovery_path'])
        self.assertFalse(retained.exists())
        receipt = receipt_for(publisher.root, store.get('assets', key)['admission'])
        self.assertEqual(receipt['proof_method'], 'identical_public_cbz')
        self.assertIsNotNone(seal_for(retained.parent, receipt))

        arguments = ['reading_retirement', '--state', str(store.directory), '--reception', str(reception),
                     '--library', str(publisher.root), 'restore', *args]
        output = io.StringIO()
        with patch('sys.argv', arguments), patch('library.reading_retirement.configured', return_value=reading), \
                redirect_stdout(output):
            retirement_main()
        self.assertEqual(json.loads(output.getvalue())['status'], 'restored')
        self.assertEqual(private.read_bytes(), same_bytes)

    def test_interrupted_automatic_reclaim_uses_reconstruction(self):
        from library.reading import ReadingPublisher, candidate
        from library.reading_retirement import ReadingRetirement, atomic_yaml, retirement_path

        for boundary in ('receipt', 'move', 'seal'):
            with self.subTest(boundary=boundary):
                store, reception, key, publisher = self.copies()
                self.identify(store, key, {'family': 'BD', 'series': 'Fixture', 'number': 1, 'title': 'First'}, '12345')
                current = publisher.publish_asset(key)
                expected = current['manifest']['book.cbz']
                root = publisher.root.parent / 'reading'
                root.mkdir(mode=0o755)
                reading = ReadingPublisher(root, store.directory, check_mount=lambda: None)
                book = candidate(store, publisher.root, key)
                public = root / reading.target(book)
                reading.publish(book, None)
                retirement = ReadingRetirement(store, reception, publisher.root, reading)
                private = publisher.root / current['target'] / 'book.cbz'
                retained = retirement_path(publisher.root, current['id']) / 'book.cbz'
                args = (key, current['id'], expected)
                move = retirement._move

                def interrupt_write(path, *args, **kwargs):
                    atomic_yaml(path, *args, **kwargs)
                    if boundary == 'receipt' and path.name == 'receipt.yaml':
                        raise RuntimeError('interrupted after receipt')
                    if boundary == 'seal' and path.name == 'reclaimed.yaml':
                        public.write_bytes(b'changed after seal')

                def interrupt_move(*paths):
                    move(*paths)
                    if boundary == 'move':
                        raise RuntimeError('interrupted after move')

                error = LibraryError if boundary == 'seal' else RuntimeError
                with patch('library.reading_retirement.atomic_yaml', side_effect=interrupt_write), \
                        patch.object(retirement, '_move', side_effect=interrupt_move):
                    with self.assertRaises(error):
                        retirement.run(*args, action='retire-and-reclaim')
                self.assertEqual(sha256(private if boundary == 'receipt' else retained), expected)
                unlink = Path.unlink

                def interrupt_after_unlink(path, *args, **kwargs):
                    unlink(path, *args, **kwargs)
                    if path == retained:
                        raise RuntimeError('interrupted after unlink')

                with patch.object(retirement, '_reconstruct', wraps=retirement._reconstruct) as rebuild, \
                        patch.object(Path, 'unlink', autospec=True, side_effect=interrupt_after_unlink):
                    with self.assertRaisesRegex(RuntimeError, 'after unlink'):
                        retirement.run(*args, action='retire-and-reclaim')
                    rebuild.assert_called_once()
                self.assertEqual(retirement.run(*args, action='retire-and-reclaim')['status'], 'reclaimed')
                self.assertFalse(retained.exists())
                self.assertFalse(private.exists())
                self.assertEqual(sha256(reception / 'package/album.cbz'), key)

    def test_exact_reading_handoff_allows_reversible_private_retirement(self):
        from library.reading import ReadingPublisher, candidate
        from library.reading_retirement import ReadingRetirement

        store, reception, key, publisher = self.copies()
        work = {'family': 'BD', 'series': 'Fixture', 'number': 1, 'title': 'First'}
        self.identify(store, key, work, '12345')
        current = publisher.publish_asset(key)
        path = publisher.root / current['target']
        expected = current['manifest']['book.cbz']
        reading_root = publisher.root.parent / 'reading'
        reading_root.mkdir(mode=0o755)
        reading = ReadingPublisher(reading_root, store.directory, check_mount=lambda: None)
        book = candidate(store, publisher.root, key)
        target = reading.target(book)
        reading.publish(book, target)
        reader_file = reading_root / target
        reader_file.write_bytes(b'operator edit')
        retirement = ReadingRetirement(store, reception, publisher.root, reading)
        args = (key, current['id'], expected)

        records = reading.records()
        receipt, = records.values()
        receipt['pending'] = True
        set_publications(reading, records)
        with self.assertRaisesRegex(LibraryError, 'Exact completed reading handoff is missing'):
            retirement.run(*args, action='retire')
        self.assertEqual(manifest(path), current['manifest'])
        receipt['pending'] = False
        set_publications(reading, records)

        self.assertEqual(retirement.run(*args)['status'], 'provisional')
        self.assertEqual(manifest(path), current['manifest'])
        retired = retirement.run(*args, action='retire')
        self.assertEqual(retired['status'], 'retired')
        self.assertEqual(manifest(path), {'fiche.md': current['manifest']['fiche.md']})
        os.link(retired['recovery_path'], path / 'book.cbz')
        self.assertEqual(retirement.run(*args, action='retire')['status'], 'retired')
        self.assertFalse((path / 'book.cbz').exists())
        self.assertEqual(publisher.publish_asset(key)['id'], current['id'])
        self.assertEqual(retirement.run(*args, action='restore')['status'], 'restored')
        self.assertEqual(manifest(path), current['manifest'])
        self.assertEqual(retirement.run(*args, action='retire')['status'], 'retired')
        retained = Path(retired['recovery_path'])
        displaced = retained.with_name('test-displaced.cbz')
        retained.rename(displaced)
        with self.assertRaisesRegex(LibraryError, 'missing without a reconstruction seal'):
            publisher.publish_asset(key)
        displaced.rename(retained)
        self.assertGreater(retirement.run(*args, action='reclaim-preview')['potential_reclaim_bytes'], 0)
        original_unlink = Path.unlink

        def stop_after_seal(path, *args, **kwargs):
            if path == retained:
                raise RuntimeError('stopped after sealing')
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', autospec=True, side_effect=stop_after_seal):
            with self.assertRaisesRegex(RuntimeError, 'stopped after sealing'):
                retirement.run(*args, action='reclaim')
        self.assertEqual(sha256(retained), expected)
        self.assertEqual(retirement.run(*args, action='reclaim')['status'], 'reclaimed')
        self.assertFalse(retained.exists())
        self.assertEqual(retirement.run(*args, action='reclaim')['status'], 'reclaimed')
        self.assertEqual(retirement.run(*args, action='rebuild-check')['status'], 'rebuilt_and_verified')
        self.assertFalse(retained.exists())

        duplicate = self.add_copy(store, reception, 2, [image_bytes()])
        self.identify(store, duplicate, work, '12345')
        self.assertEqual(publisher.publish_asset(duplicate)['duplicate_of'], key)
        self.identify(store, key, {**work, 'title': 'Revised'}, '12345')
        self.assertEqual(reader_file.read_bytes(), b'operator edit')
        reader_file.unlink()
        restarted = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
        self.assertEqual(restarted.publish_asset(key)['id'], current['id'])
        self.assertEqual(store.get('assets', key)['work_result']['work']['title'], 'Revised')
        self.assertEqual(manifest(path), {'fiche.md': current['manifest']['fiche.md']})
        self.assertFalse(retained.exists())
        self.assertFalse(reader_file.exists())
        seal = retained.with_name('reclaimed.yaml').read_bytes()

        def stop_after_restore(source, target, **kwargs):
            rename_atomic(source, target, **kwargs)
            if target == path / 'book.cbz':
                raise RuntimeError('stopped after restoring')

        with patch('library.reading_retirement.rename_atomic', side_effect=stop_after_restore):
            with self.assertRaisesRegex(RuntimeError, 'stopped after restoring'):
                retirement.run(*args, action='restore')
        self.assertEqual(manifest(path), current['manifest'])
        self.assertEqual(sha256(path / 'book.cbz'), expected)
        self.assertEqual(retirement.run(*args, action='restore')['status'], 'restored')
        self.assertEqual(retirement.run(*args, action='retire')['status'], 'restored')
        with self.assertRaisesRegex(LibraryError, 'requires a previously retired'):
            retirement.run(*args, action='reclaim')
        self.assertEqual(retained.with_name('reclaimed.yaml').read_bytes(), seal)
        self.assertEqual(restarted.publish_asset(key)['id'], current['id'])
        self.assertFalse(reader_file.exists())

    def test_first_classified_rollback_retains_copy_and_allows_fresh_admission(self):
        store, _, key, publisher = self.copies()
        self.identify(store, key, {'title': 'First classification'})
        stranded = self.strand_copy(publisher, key, 'published')
        self.assertEqual(stranded['status'], 'classified')
        self.assertIsNone(stranded['previous'])
        self.identify(store, key, {'title': 'Corrected classification'})
        target = publisher.root / stranded['target']
        retained = publisher.recovery / (stranded['id'] + '-unadmitted')

        with publication_lock(store.directory, publisher.root):
            self.assertTrue(settle_pending_classified(store, publisher.root, publisher.operations))
            self.assertFalse(settle_pending_classified(store, publisher.root, publisher.operations))

        self.assertEqual(publisher.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertIsNone(store.get('assets', key).get('admission'))
        self.assertFalse(target.exists())
        self.assertEqual(manifest(retained), stranded['manifest'])
        fresh = publisher.publish_asset(key)
        self.assertEqual(fresh['phase'], 'committed')
        self.assertNotEqual(fresh['id'], stranded['id'])
        self.assertEqual(store.get('assets', key)['admission']['operation'], fresh['id'])
        self.assertEqual(manifest(publisher.root / fresh['target']), fresh['manifest'])
        self.assertEqual(manifest(retained), stranded['manifest'])

    def test_published_rollback_resumes_after_each_move(self):
        for restored in (False, True):
            with self.subTest(restored=restored):
                store, _, key, publisher = self.copies()
                previous, stranded = self.strand_after_previous_move(publisher, key)
                self.identify(store, key, {'title': 'Current work'})
                old_target = publisher.root / previous['target']
                recovery = publisher.recovery / stranded['id']
                target = publisher.root / stranded['target']
                retained = publisher.recovery / (stranded['id'] + '-unadmitted')
                crash_target = old_target if restored else retained
                if restored:
                    old_target.parent.rmdir()

                def crash_after_rename(source, destination, **options):
                    rename_atomic(source, destination, **options)
                    if destination == crash_target:
                        raise RuntimeError('rollback interrupted')

                with publication_lock(store.directory, publisher.root):
                    with patch('library.admission.rename_atomic', side_effect=crash_after_rename):
                        with self.assertRaisesRegex(RuntimeError, 'rollback interrupted'):
                            settle_pending_classified(store, publisher.root, publisher.operations)

                    self.assertEqual(publisher.operations.get(stranded['id']), stranded)
                    self.assertEqual(store.get('assets', key)['admission'], previous)
                    self.assertFalse(target.exists())
                    self.assertEqual(manifest(retained), stranded['manifest'])
                    self.assertEqual(old_target.exists(), restored)
                    self.assertEqual(recovery.exists(), not restored)
                    self.assertEqual(manifest(old_target if restored else recovery), previous['manifest'])
                    self.assertTrue(settle_pending_classified(store, publisher.root, publisher.operations))

                self.assert_published_rollback(publisher, previous, stranded)

    def test_published_rollback_refuses_previous_recovery_drift_or_divergence(self):
        for duplicate, reason in ((False, 'Previous admission recovery failed verification.*Managed file drift'),
                                  (True, 'Admission recovery divergence')):
            with self.subTest(duplicate=duplicate):
                store, _, key, publisher = self.copies()
                previous, stranded = self.strand_after_previous_move(publisher, key)
                self.identify(store, key, {'title': 'Current work'})
                old_target = publisher.root / previous['target']
                recovery = publisher.recovery / stranded['id']
                target = publisher.root / stranded['target']
                retained = publisher.recovery / (stranded['id'] + '-unadmitted')
                if duplicate:
                    shutil.copytree(recovery, old_target)
                else:
                    (recovery / 'fiche.md').write_bytes(b'changed')
                recovery_manifest = manifest(recovery)

                with publication_lock(store.directory, publisher.root):
                    with self.assertRaisesRegex(WorkWait, rf"{stranded['id']} \(published\).*{reason}"):
                        settle_pending_classified(store, publisher.root, publisher.operations)

                self.assertEqual(publisher.operations.get(stranded['id']), stranded)
                self.assertEqual(store.get('assets', key)['admission'], previous)
                self.assertEqual(manifest(target), stranded['manifest'])
                self.assertFalse(retained.exists())
                self.assertEqual(manifest(recovery), recovery_manifest)
                if duplicate:
                    self.assertEqual(manifest(old_target), previous['manifest'])
                else:
                    self.assertFalse(old_target.exists())

    def test_published_rollback_unblocks_other_copy_and_regenerates_stale_task(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        self.identify(store, second, {'title': 'Other work'})
        previous, stranded = self.strand_after_previous_move(publisher, first)
        backend = store.backend()
        StageTasks.upgrade(backend)
        tasks = StageTasks(backend)
        work = WorkItems(backend._database, max_attempts={'copies': 3})
        self.addCleanup(work.close)
        stages = BusinessStages(store, reception, publisher.root,
                                Providers(store.directory / 'cache'), isolated=True)
        actor = WorkActor(backend, work, 'copies', lambda task, stamp: stages.execute(task, now=stamp))
        now = datetime.now(timezone.utc)
        later = now + timedelta(seconds=1)

        with patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'copies'}):
            stages.discover(tasks, now=now, keys=[second])
            stages.discover(tasks, now=later, keys=[first])
            self.identify(store, first, {'title': 'Current work'})

            self.assertEqual(actor.step(now=later), 'done')
            self.assertEqual(store.get('assets', second)['admission']['status'], 'classified')
            self.assert_published_rollback(publisher, previous, stranded)

            stages.discover(tasks, now=later, keys=[first])
            self.assertEqual(actor.step(now=later), 'done')

        fresh = store.get('assets', first)['admission']
        self.assertEqual(fresh['status'], 'classified')
        self.assertNotEqual(fresh['signature'], stranded['signature'])
        self.assertNotIn(fresh['operation'], (previous['operation'], stranded['id']))
        self.assertEqual(manifest(publisher.root / fresh['target']), fresh['manifest'])

    def test_published_stale_replacement_is_retained_and_publication_continues(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        self.identify(store, second, {'title': 'Other work'})
        previous, stranded = self.strand_replacement(publisher, first)
        self.identify(store, first, {'title': 'Current work'})
        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)

        self.assertEqual(worker.publish_asset(second)['phase'], 'committed')

        self.assertEqual(worker.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertFalse((publisher.root / stranded['target']).exists())
        self.assertEqual(manifest(publisher.recovery / (stranded['id'] + '-unadmitted')), stranded['manifest'])
        self.assertEqual(store.get('assets', first)['admission'], previous)
        self.assertEqual(manifest(publisher.root / previous['target']), previous['manifest'])

        fresh = worker.publish_asset(first)
        self.assertEqual(fresh['phase'], 'committed')
        self.assertNotIn(fresh['id'], (previous['operation'], stranded['id']))

    def test_published_rollback_resumes_after_the_target_was_moved(self):
        store, _, first, publisher = self.copies()
        previous, stranded = self.strand_replacement(publisher, first)
        self.identify(store, first, {'title': 'Current work'})
        target = publisher.root / stranded['target']
        retained = publisher.recovery / (stranded['id'] + '-unadmitted')

        with publication_lock(store.directory, publisher.root):
            target.rename(retained)
            fiche = retained / 'fiche.md'
            original = fiche.read_bytes()
            fiche.write_bytes(b'changed')
            with self.assertRaisesRegex(WorkWait, rf"{stranded['id']} \(published\).*Managed file drift"):
                settle_pending_classified(store, publisher.root, publisher.operations)
            self.assertEqual(publisher.operations.get(stranded['id']), stranded)
            self.assertEqual(fiche.read_bytes(), b'changed')
            fiche.write_bytes(original)
            self.assertTrue(settle_pending_classified(store, publisher.root, publisher.operations))
            self.assertFalse(settle_pending_classified(store, publisher.root, publisher.operations))

        self.assertEqual(publisher.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertFalse(target.exists())
        self.assertEqual(manifest(retained), stranded['manifest'])
        self.assertEqual(store.get('assets', first)['admission'], previous)
        self.assertEqual(manifest(publisher.root / previous['target']), previous['manifest'])

    def test_published_rollback_refuses_changed_ownership_or_unsafe_paths(self):
        for damage, reason in (('missing', 'Previous admission target is missing'),
                               ('drifted', 'Previous admission target failed verification'),
                               ('collision', 'Unadmitted recovery target already exists')):
            with self.subTest(damage=damage):
                store, _, first, publisher = self.copies()
                previous, stranded = self.strand_replacement(publisher, first)
                self.identify(store, first, {'title': 'Current work'})
                target = publisher.root / stranded['target']
                old_target = publisher.root / previous['target']
                old_recovery = publisher.recovery / 'outside-this-journal'
                retained = publisher.recovery / (stranded['id'] + '-unadmitted')
                state = store.working_set('admit', {'assets': [first]})
                state['assets'][first]['admission']['operation'] = 'a' * 32
                with self.assertRaisesRegex(LibraryError, 'Admission differs from its committed operation'):
                    store.save(state, expected=state['revision'])
                if damage == 'missing':
                    old_target.rename(old_recovery)
                elif damage == 'drifted':
                    (old_target / 'fiche.md').write_text('changed')
                else:
                    shutil.copytree(target, retained)
                current = store.get('assets', first)['admission']
                old_manifest = manifest(old_recovery if damage == 'missing' else old_target)

                with publication_lock(store.directory, publisher.root):
                    with self.assertRaisesRegex(WorkWait, rf"{stranded['id']} \(published\).*{reason}"):
                        settle_pending_classified(store, publisher.root, publisher.operations)

                self.assertEqual(publisher.operations.get(stranded['id']), stranded)
                self.assertEqual(store.get('assets', first)['admission'], current)
                self.assertEqual(manifest(target), stranded['manifest'])
                self.assertEqual(manifest(old_recovery if damage == 'missing' else old_target), old_manifest)
                if damage == 'collision':
                    self.assertEqual(manifest(retained), stranded['manifest'])
                else:
                    self.assertFalse(retained.exists())

    def test_published_replacement_commits_when_inputs_still_match(self):
        store, _, first, publisher = self.copies()
        previous, stranded = self.strand_replacement(publisher, first)

        with publication_lock(store.directory, publisher.root):
            self.assertTrue(settle_pending_classified(store, publisher.root, publisher.operations))

        self.assertEqual(publisher.operations.get(stranded['id'])['phase'], 'committed')
        self.assertEqual(store.get('assets', first)['admission']['operation'], stranded['id'])
        self.assertEqual(manifest(publisher.root / stranded['target']), stranded['manifest'])
        self.assertFalse((publisher.root / previous['target']).exists())
        self.assertEqual(manifest(publisher.recovery / stranded['id']), previous['manifest'])
        self.assertFalse((publisher.recovery / (stranded['id'] + '-unadmitted')).exists())

    def test_new_classified_copy_commits_prior_readback_before_preparing_its_own(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        work = {'series': 'Messalina', 'number': 5, 'title': 'Le cinquième tome'}
        self.identify(store, first, work, '240926')
        self.identify(store, second, work, '240926')
        stranded = self.strand_copy(publisher, first, 'published')
        prepared = []
        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True,
                                    local_recovery=True, prepared=prepared)
        with patch.object(CopyOperations, 'records', side_effect=AssertionError('Full journal read')):
            selected = worker.publish_asset(second)

        self.assertEqual(worker.operations.get(stranded['id'])['phase'], 'committed')
        self.assertEqual(store.get('assets', first)['admission']['operation'], stranded['id'])
        self.assertEqual(selected['duplicate_of'], first)
        result, = prepared
        completion, = result.completions
        self.assertEqual(completion.value['asset'], second)

    def test_new_classified_copy_interrupts_unexposed_classified_transform(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        self.identify(store, first, {'title': 'First work'})
        self.identify(store, second, {'title': 'Second work'})
        stranded = self.strand_copy(publisher, first, 'transforming')
        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
        with patch.object(CopyOperations, 'records', side_effect=AssertionError('Full journal read')):
            new = worker.publish_asset(second)

        self.assertEqual(worker.operations.get(stranded['id']), {**stranded, 'phase': 'interrupted'})
        self.assertFalse((publisher.root / stranded['target']).exists())
        self.assertTrue((publisher.staging / (stranded['id'] + '-transform')).is_dir())
        self.assertEqual(new['phase'], 'committed')

    def test_classified_copy_refreshes_shared_bundle_inputs_after_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            work = root / 'work'
            work.mkdir()
            book = comic()
            reception, _, captured, journal, queue = bundle_inputs(root, [
                ('first.cbz', book), ('second.cbz', book + b'\n'),
            ])
            store = create_catalog(self, root / 'state')
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=.01)
                store.save(state, expected=state['revision'])
                first, second = state['assets']
                self.identify(store, first, {'title': 'First work'})
                self.identify(store, second, {'title': 'Second work'})
                worker = AdmissionPublisher(store, reception, root / 'library', isolated=True, local_recovery=True)
                stranded = self.strand_copy(worker, first, 'published')
                new = worker.publish_asset(second)

            self.assertEqual(worker.operations.get(stranded['id'])['phase'], 'committed')
            self.assertEqual(new['phase'], 'committed')

    def test_unsettled_classified_readback_reports_journal_phase_and_cause(self):
        from library.admission import projection

        for damage, reason in (('missing', 'Published admission target is missing'),
                               ('drifted', 'Managed file drift')):
            with self.subTest(damage=damage):
                store, reception, first, publisher = self.copies()
                second = self.add_copy(store, reception, 2, [image_bytes()])
                self.identify(store, first, {'title': 'First work'})
                self.identify(store, second, {'title': 'Second work'})
                stranded = self.strand_copy(publisher, first, 'published')
                target = publisher.root / stranded['target']
                fiche = (target / 'fiche.md').read_bytes()
                if damage == 'missing':
                    target.rename(publisher.recovery / stranded['id'])
                else:
                    (target / 'fiche.md').write_text('changed')
                worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
                with self.assertRaisesRegex(WorkWait, rf"{stranded['id']} \(published\): {reason}"):
                    worker.publish_asset(second)
                self.assertEqual(worker.operations.get(stranded['id']), stranded)
                self.assertEqual(worker.operations.for_asset(second, worker.operation_applies), [])

                backend = store.backend()
                WorkItems.upgrade(backend._database)
                work = WorkItems(backend._database, max_attempts={'copies': 1})
                self.addCleanup(work.close)
                now = datetime.now(timezone.utc)

                def add(key):
                    state = store.working_set('admit', {'assets': [key]})
                    work.add('copies', key, input_rev=projection(state, key)['signature'], method='copy', now=now)

                business = BusinessStages(store, reception, publisher.root, None, isolated=True)
                actor = WorkActor(backend, work, 'copies',
                                  lambda task, at: business.execute(task, now=at), receipt=business.receipt,
                                  ready=lambda task, _: 'intake_pending' if task.entity == first else '')
                add(second)
                self.assertEqual(actor.step(now=now), 'defer')
                with backend._database.connection() as db:
                    self.assertEqual(db.execute(
                        "SELECT state,attempts,wait_reason FROM work_items WHERE stage='copies' AND item=%s", (second,)
                    ).fetchone(), ('waiting', 0, 'copy_readback_pending'))

                if damage == 'missing':
                    (publisher.recovery / stranded['id']).rename(target)
                else:
                    (target / 'fiche.md').write_bytes(fiche)
                add(first)
                self.assertEqual(actor.step(now=now), 'done')
                self.assertEqual(worker.operations.get(stranded['id'])['phase'], 'committed')
                self.assertEqual(actor.step(now=now + timedelta(minutes=1)), 'done')

    def test_classified_copy_preserves_unrelated_transforming_journal(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        self.identify(store, second, {'title': 'Second work'})
        holding = self.strand_copy(publisher, first, 'transforming')
        worker = AdmissionPublisher(store, reception, publisher.root, isolated=True, local_recovery=True)
        self.assertEqual(worker.publish_asset(second)['phase'], 'committed')
        self.assertEqual(worker.operations.get(holding['id']), holding)

    def test_existing_selection_settles_classified_journal_on_apply_only(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        third = self.add_copy(store, reception, 3, [image_bytes()])
        work = {'series': 'Gaston', 'number': 23, 'title': 'Des boum et des paf'}
        self.identify(store, first, work, '543574')
        self.identify(store, second, {**work, 'number': 22}, '543573')
        self.identify(store, third, {'title': 'Another work'})
        publisher.publish_asset(first)
        publisher.publish_asset(second)
        self.identify(store, second, work, '543574')
        stranded = self.strand_copy(publisher, third, 'published')

        selection = ExistingReaderCopies(store, publisher.root)
        with patch.object(CopyOperations, 'records', side_effect=AssertionError('Full journal read')):
            self.assertEqual(selection.pair(first, second)['status'], 'dry-run')
            self.assertEqual(publisher.operations.get(stranded['id'])['phase'], 'published')
            self.assertEqual(selection.pair(first, second, apply=True)['status'], 'retained')
        self.assertEqual(publisher.operations.get(stranded['id'])['phase'], 'committed')

    def test_equal_pages_keep_the_exposed_reader_copy_and_both_origins(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        work = {'series': 'Messalina', 'number': 5, 'title': 'Le cinquième tome'}
        self.identify(store, first, work, '240926')
        self.identify(store, second, work, '240926')
        exposed = publisher.publish_asset(first)
        self.assertNotEqual(first, second)
        publisher.publish_asset(second)
        publisher.publish_asset(second)

        entry = store.get('assets', second)
        self.assertNotIn('admission', entry)
        self.assertEqual(entry['reader_selection']['duplicate_of'], first)
        self.assertEqual(len(entry['origins']), 1)
        self.assertEqual(list(publisher.root.glob('classified/**/book.cbz')),
                         [publisher.root / exposed['target'] / 'book.cbz'])

    def test_personal_copy_does_not_hold_or_keep_an_incoming_copy(self):
        page = image_bytes()
        for incoming_pages, reference in (([page], '107'), ([page] * 2, '107'), ([page], '108')):
            with self.subTest(pages=len(incoming_pages), reference=reference):
                store, admission, service, personal, incoming = self.scan_pair([page], incoming_pages)
                state = store.working_set('admit', {'assets': [personal, incoming]})
                origin, = state['assets'][personal]['origins']
                original = state['origins'][origin]
                original['source'] = 'external:' + original['path']
                state['assets'][incoming]['work_result']['concordant_candidates'][0]['edition_ref'] = reference
                store.save(state, expected=state['revision'])

                with patch('library.intake.EXTERNAL_ROOT', admission.reception):
                    kept = admission.publish_asset(personal)
                previous = store.get('assets', personal)
                with patch('library.reading.configured', return_value=service.publisher):
                    copy = admission.publish_asset(incoming)
                self.assertEqual(copy.get('status'), 'classified')
                self.assertNotIn('reader_selection', store.get('assets', incoming))
                self.assertEqual(store.get('assets', personal), previous)
                self.assertEqual(manifest(admission.root / kept['target']), kept['manifest'])

    def test_published_short_scan_stays_and_longer_scan_is_reported_as_retained(self):
        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(range(6)), second_family='Comics')
        admission.publish_asset(first)
        self.assertEqual(service.step(), 'done')
        original, = service.publisher.records().values()
        public = service.publisher.root / original['target']
        with zipfile.ZipFile(public, 'a') as archive:
            archive.comment = b'Updated reading metadata'
        self.assertNotEqual(sha256(public), original['sha256'])
        published_bytes = public.read_bytes()

        alternate = admission.publish_asset(second)
        now = datetime.now(timezone.utc)
        service.work.add('reading', second, input_rev=alternate['id'], method=service.method + ':backfill',
                         blocked='reading_alternate_copy_selection', now=now)
        self.assertEqual(service.step(), 'done')
        self.assertEqual(list(service.publisher.records().values()), [original])
        self.assertEqual(public.read_bytes(), published_bytes)
        self.assertEqual(manifest(admission.root / alternate['target']), alternate['manifest'])
        self.assertEqual(store.get('assets', second)['reader_selection']['retained_for'], first)

    def test_preview_sees_the_better_copy_behind_a_review_during_pause(self):
        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(width=180, height=160))
        copies = [admission.publish_asset(key) for key in (first, second)]
        state = store.working_set('admit', {'assets': [second]})
        state['assets'][second]['reader_selection']['review'] = 'work_unconfirmed'
        store.save(state, expected=state['revision'])
        service.work.add('reading', second, input_rev=copies[1]['id'], method=service.method,
                         blocked='reading_alternate_copy_selection')
        service.work.add('reading', first, input_rev=copies[0]['id'], method=service.method,
                         blocked='reading_scan_choice')
        command = ['--state', str(store.directory), 'recheck-reviews', '--library', str(admission.root)]
        with patch('library.reading.require_reading_mount'), patch.dict(
                os.environ, BOOKSYS_READING_PUBLICATION_PAUSE='1', BOOKSYS_READING_ROOT=str(service.publisher.root),
                BOOKSYS_NAS_WRITER_UID=str(os.getuid()), BOOKSYS_READING_NFS_SOURCE='fixture'):
            rows = run(parser().parse_args(command))['reviews']
        waiting, publishing = sorted(rows, key=lambda row: row['asset'] == second)
        label = 'Synthetic series - 7 - Synthetic album'
        self.assertEqual((waiting['asset'], waiting['title'], waiting['action'], waiting['peer'], waiting['peer_title']),
                         (first, label, 'wait', second, label))
        self.assertEqual((publishing['asset'], publishing['action'], publishing['peer']), (second, 'publish', ''))
        self.assertEqual(store.get('assets', second)['reader_selection']['review'], 'work_unconfirmed')
        with patch('library.reading_continuous.read_page_images', side_effect=AssertionError):
            run(parser().parse_args([*command, '--apply']))
        self.assertFalse(service.publisher.records())
        self.assertNotIn('reader_selection', store.get('assets', first))
        self.assertEqual(store.get('assets', second)['reader_selection']['review'], 'pages_differ')
        service.discover(datetime.now(timezone.utc))
        for _ in range(3):
            service.step()
            if service.publisher.records():
                break
        issue, = service.publisher.records()
        published = service.publisher.records()[issue]
        self.assertEqual(publishing['target'], published['target'])
        self.assertEqual(published['asset'], second)
        service.work.add('reading', first, input_rev=copies[0]['id'], method=service.method,
                         blocked='conflict_wait')
        relocated = str(Path(published['target']).with_name('Relocated.cbz'))
        with patch('library.reading.require_reading_mount'), patch.dict(
                os.environ, BOOKSYS_READING_PUBLICATION_PAUSE='1', BOOKSYS_READING_ROOT=str(service.publisher.root),
                BOOKSYS_NAS_WRITER_UID=str(os.getuid()), BOOKSYS_READING_NFS_SOURCE='fixture'):
            for target in (published['target'], relocated):
                if target == relocated:
                    (service.publisher.root / published['target']).rename(service.publisher.root / target)
                    set_publications(service.publisher, {issue: published}, {issue: (target, '')})
                retained, = run(parser().parse_args(command))['reviews']
                self.assertEqual((retained['action'], retained['peer'], retained['target']), ('retain', second, target))
        self.assertEqual(run(parser().parse_args([*command, '--apply'])), {'held': 1, 'released_assets': []})
        self.assertEqual(service.work.counts('reading'), {'reading': {'done': 1, 'blocked': 1}})
        for _ in range(3):
            service.step()
        for copy in copies:
            self.assertEqual(manifest(admission.root / copy['target']), copy['manifest'])

    def test_equal_page_counts_choose_resolution_then_source_file_size(self):
        for width, winner_index in ((180, 1), (90, 0)):
            with self.subTest(width=width):
                store, admission, service, first, second = self.scan_pair(
                    self.scan_images(compression=0), self.scan_images(width=width, compression=9),
                    second_family='Comics' if width == 180 else 'BD')
                self.assertGreater(store.get('assets', first)['size'], store.get('assets', second)['size'])
                copies = [admission.publish_asset(key) for key in (first, second)]
                for _ in range(4):
                    service.step()
                (published,) = service.publisher.records().values()
                self.assertEqual(published['asset'], (first, second)[winner_index])
                self.assertEqual(published['sha256'], copies[winner_index]['manifest']['book.cbz'])
                retained = store.get('assets', (second, first)[winner_index])
                self.assertEqual(retained['reader_selection']['retained_for'], published['asset'])
                for copy in copies:
                    self.assertEqual(manifest(admission.root / copy['target']), copy['manifest'])

    def test_unpublished_scans_with_different_page_counts_choose_resolution(self):
        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(range(6), width=180, height=160))
        copies = [admission.publish_asset(key) for key in (first, second)]
        now = datetime.now(timezone.utc)
        for index, key in enumerate((first, second)):
            service.work.add('reading', key, input_rev=copies[index]['id'], method=service.method,
                             now=now + timedelta(microseconds=index))
        self.assertEqual(service.step(), 'blocked')
        self.assertEqual(service.step(), 'done')
        self.assertEqual(service.step(), 'done')
        self.assertEqual(service.step(), 'idle')
        (published,) = service.publisher.records().values()
        self.assertEqual(published['asset'], second)
        self.assertEqual(store.get('assets', first)['reader_selection']['retained_for'], second)
        for copy in copies:
            self.assertEqual(manifest(admission.root / copy['target']), copy['manifest'])

    def test_same_issue_replacement_at_twenty_percent_survives_expired_claim(self):
        from library.page_images import read_page_images
        from library.work_actor import task_view

        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(width=108))
        original = admission.publish_asset(first)
        self.assertEqual(service.step(), 'done')
        issue, = service.publisher.records()
        old = service.publisher.records()[issue]
        public = service.publisher.root / old['target']
        old_bytes = public.read_bytes()
        alternate = admission.publish_asset(second)
        (admission.root / original['target'] / 'book.cbz').unlink()
        (admission.reception / 'package' / 'album-2.cbz').unlink()
        now = datetime.now(timezone.utc)
        service.discover(now)
        expired = service.claim(now)
        assert expired is not None
        later = now + timedelta(seconds=service.work.lease_seconds + 1)
        retry = None
        replace_file = service.publisher.replace

        def reclaim(*args, **kwargs):
            nonlocal retry
            retry = service.claim(later)
            assert retry is not None
            return replace_file(*args, **kwargs)

        with patch('library.reading_continuous.read_page_images', wraps=read_page_images) as reads:
            with patch.object(service.publisher, 'replace', side_effect=reclaim):
                with service.actor._acting(expired):
                    with self.assertRaisesRegex(LibraryError, 'Stale acting attempt'):
                        service.publish(task_view(expired), now)
            self.assertEqual(public.read_bytes(), old_bytes)
            self.assertEqual(reads.call_count, 2)
            assert retry is not None
            def lost_receipt(*args, **kwargs):
                replace_file(*args, **kwargs)
                raise LibraryError('Client lost replacement receipt')

            with patch.object(service.publisher, 'replace', side_effect=lost_receipt):
                self.assertEqual(service.actor._run(retry, task_view(retry), now=later), 'done')
            self.assertEqual(reads.call_count, 2)
            self.assertEqual(service.publish(task_view(retry), later).outcome, 'done')
            self.assertEqual(reads.call_count, 2)
        self.assertEqual(service.publisher.records()[issue]['asset'], second)
        self.assertEqual(service.publisher.records()[issue]['target'], old['target'])
        self.assertEqual(public.read_bytes(), (admission.root / alternate['target'] / 'book.cbz').read_bytes())
        self.assertEqual(service.publisher.retained(first, old['sha256']).read_bytes(), old_bytes)
        self.assertEqual(store.get('assets', first)['reader_selection']['retained_for'], second)
        self.assertEqual(service.step(), 'idle')
        self.assertEqual(service.work.counts('reading'), {'reading': {'done': 2}})

    def test_weak_lead_with_different_images_publishes_both_books(self):
        store, admission, service, first, second = self.scan_pair(self.scan_images(), self.scan_images(range(5, 10)))
        self.identify(store, second, {'family': 'BD', 'series': 'Synthetic series', 'number': 8,
                                      'title': 'Synthetic album', 'author': 'An author'}, '107')
        admission.publish_asset(first)
        admission.publish_asset(second)
        self.assertEqual(store.get('assets', second)['reader_selection']['review'], 'pages_differ')
        self.assertEqual(service.step(), 'done')
        self.assertEqual(service.step(), 'done')
        self.assertEqual({row['asset'] for row in service.publisher.records().values()}, {first, second})

    def test_scan_skips_an_unreadable_private_peer(self):
        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(width=180, height=160))
        copies = [admission.publish_asset(key) for key in (first, second)]
        (admission.root / copies[1]['target'] / 'book.cbz').write_bytes(b'truncated CBZ')
        now = datetime.now(timezone.utc)
        for index, key in enumerate((first, second)):
            service.work.add('reading', key, input_rev=copies[index]['id'], method=service.method,
                             now=now + timedelta(microseconds=index))
        self.assertEqual(service.step(), 'done')
        self.assertEqual({row['asset'] for row in service.publisher.records().values()}, {first})

    def test_different_pages_with_same_issue_stay_held_after_discovery(self):
        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(range(5, 10)))
        admission.publish_asset(first)
        self.assertEqual(service.step(), 'done')
        admission.publish_asset(second)
        self.assertEqual(service.step(), 'blocked')
        self.assertEqual(service.work.counts('reading'), {'reading': {'done': 1, 'blocked': 1}})
        service.after = ''
        service.discover(datetime.now(timezone.utc), full=True)
        self.assertEqual(service.work.counts('reading'), {'reading': {'done': 1, 'blocked': 1}})

    def test_scan_does_not_wait_for_peer_with_path_conflict(self):
        from library.reading import candidate

        store, admission, service, first, second = self.scan_pair(
            self.scan_images(), self.scan_images(width=180, height=160), second_family='Comics')
        self.identify(store, second, {'family': 'Comics', 'series': 'Synthetic series', 'number': 8,
                                      'title': 'Synthetic album', 'author': 'An author'}, '107')
        copies = [admission.publish_asset(key) for key in (first, second)]
        target = service.publisher.root / candidate(store, admission.root, second).naming().target()
        target.parent.parent.mkdir(mode=0o755)
        target.parent.mkdir(mode=0o755)
        target.write_bytes(b'unmanaged')
        now = datetime.now(timezone.utc)
        for index, key in enumerate((first, second)):
            service.work.add('reading', key, input_rev=copies[index]['id'], method=service.method,
                             now=now + timedelta(microseconds=index))
        self.assertEqual(service.step(), 'blocked')
        self.assertEqual(service.step(), 'blocked')
        service.discover(datetime.now(timezone.utc))
        self.assertEqual(service.step(), 'done')
        self.assertEqual({row['asset'] for row in service.publisher.records().values()}, {first})
        self.assertEqual(target.read_bytes(), b'unmanaged')

    @unittest.skipUnless(all(shutil.which(tool) for tool in ('unrar', 'pdfimages', 'pdftoppm')),
                         'Native comic and PDF tools required')
    def test_gaston_cbr_pdf_cbz_and_pax_pdf_cbz_use_ordered_output(self):
        store, reception, _, publisher = self.copies()
        data = io.BytesIO()
        Image.new('RGB', (20, 20), 'green').save(data, format='PDF')
        pdf = self.add_file(store, reception, 2, 'pdf', data.getvalue())
        gaston = {'series': 'Gaston (2018)', 'number': 23, 'title': 'Des boum et des paf'}
        self.identify(store, pdf, gaston, '543574')
        self.assertFalse(store.get('assets', pdf).get('page_manifest'))
        first = publisher.publish_asset(pdf)
        with zipfile.ZipFile(publisher.root / first['target'] / 'book.cbz') as archive:
            name = first['transformation']['page_manifest'][0]['name']
            page = archive.read(name)
        ext = name.rsplit('.', 1)[1]
        cbr = self.add_file(store, reception, 3, 'cbr', rar_bytes('01.' + ext, page))
        cbz = self.add_copy(store, reception, 4, [page], ext)
        for asset in (cbr, cbz):
            self.identify(store, asset, gaston, '543574')
            self.assertEqual(publisher.publish_asset(asset)['duplicate_of'], pdf)

        pax = {'series': 'Pax Elfica', 'number': 3, 'title': 'L’épée de Bren'}
        archive = self.add_copy(store, reception, 5, [page], ext)
        pdf_path = reception / 'package' / 'album-2.pdf'
        alternate = self.add_file(store, reception, 6, 'pdf', pdf_path.read_bytes() + b'\n')
        self.identify(store, archive, pax, '539084')
        self.identify(store, alternate, pax, '539084')
        publisher.publish_asset(archive)
        self.assertEqual(publisher.publish_asset(alternate)['duplicate_of'], archive)

    @unittest.skipUnless(shutil.which('unrar'), 'Native comic tool required')
    def test_messalina_t04_cbr_and_cbz_match_across_family_paths(self):
        store, reception, first, publisher = self.copies()
        second = self.add_file(store, reception, 2, 'cbr', rar_bytes('1.png', image_bytes()))
        work = {'series': 'Messalina', 'number': 4, 'title': 'Le quatrième tome'}
        self.identify(store, first, {**work, 'family': 'BD'}, '190492')
        self.identify(store, second, work, '190492')
        publisher.publish_asset(first)
        self.assertEqual(publisher.publish_asset(second)['duplicate_of'], first)

    def test_investigation_review_cases_and_proven_editions_stay_visible(self):
        blank = image_bytes()
        black = io.BytesIO()
        Image.new('RGB', (8, 8), 'black').save(black, format='PNG')
        different = black.getvalue()
        fixtures = (
            ('Druuna Genesis', 'Druuna au commencement', 2, 'Genesis', '486511', '486511',
             [blank, different], [blank], 'pages_differ'),
            ('Centaurus without comparable evidence', 'Centaurus', None, 'Centaurus', '459319', '459319',
             [blank], [blank], 'pages_unavailable'),
            ('Hot moms', 'Hot moms', None, 'Hot moms INT', '443857', '443857',
             [blank], [different], 'pages_differ'),
            ('Druuna Creatura', 'Druuna', 3, 'Creatura', '300', '300',
             [blank, different], [different, blank], 'pages_differ'),
            ('Emmanuelle', 'Emmanuelle', 1, 'Emmanuelle', '301', '302',
             [blank], [different], 'pages_differ'),
            ('Emmanuelle equal pages with disjoint references', 'Emmanuelle', 1, 'Emmanuelle', '301', '302',
             [blank], [blank], 'pages_differ'),
            ('Proven distinct editions', 'Double édition', 1, 'Le même ouvrage', '303', '303',
             [blank], [blank], 'distinct_edition'),
        )
        store, reception, _, publisher = self.copies()
        for i, (case, series, number, title, ref_a, ref_b, one, two, reason) in enumerate(fixtures, 1):
            with self.subTest(case=case):
                first = self.add_copy(store, reception, i * 2, one)
                second = self.add_copy(store, reception, i * 2 + 1, two)
                work = {'series': series, 'number': number, 'title': title}
                edition = reason == 'distinct_edition'
                if case.startswith('Emmanuelle equal'):
                    # An independent cohort with the same identification conflict.
                    work['series'] = 'Emmanuelle synthetic second cohort'
                    work['title'] = 'Emmanuelle synthetic second cohort'
                    ref_a, ref_b = '401', '402'
                self.identify(store, first, work, ref_a, 'e1' if edition else None)
                self.identify(store, second, work, ref_b, 'e2' if edition else None)
                publisher.publish_asset(first)
                if reason == 'pages_unavailable':
                    # A copy from before page proofs: neither the operation nor the admission has one.
                    admission = store.get('assets', first)['admission']
                    admission['transformation'].pop('page_manifest')
                    with store.backend()._database.connection(write=True) as db:
                        db.execute('UPDATE copy_proof SET page_manifest=NULL WHERE operation=%s', (admission['operation'],))
                        db.execute('UPDATE copy_operations SET proof_digest=%s WHERE id=%s',
                                   (value_digest(admission['transformation']), admission['operation']))
                published = publisher.publish_asset(second)
                self.assertTrue((publisher.root / published['target'] / 'book.cbz').is_file())
                entry = store.get('assets', second)
                self.assertEqual(entry['reader_selection']['review'], reason)
                self.assertEqual(entry['admission']['status'], 'classified')

    def test_weak_and_strong_leads_reach_scan_choice(self):
        store, reception, _, publisher = self.copies()
        work = {'family': 'BD', 'series': 'Example trilogy', 'number': 2, 'title': 'Second volume'}
        first = self.add_copy(store, reception, 2, [image_bytes()])
        second = self.add_copy(store, reception, 3, [image_bytes()] * 2)
        incoming = self.add_copy(store, reception, 4, [image_bytes()] * 3)
        for key, reference in ((first, '301'), (second, '302'), (incoming, '302')):
            self.identify(store, key, work, reference)
        publisher.publish_asset(first)
        publisher.publish_asset(second)
        publisher.publish_asset(incoming)

        self.assertEqual(store.get('assets', incoming)['reader_selection']['review'], 'pages_differ')

    def test_a_volume_titled_like_its_series_is_not_an_alternate_copy(self):
        store, reception, first, publisher = self.copies()
        work = {'family': 'Manga', 'series': 'Quartet', 'title': 'Quartet'}
        others = [self.add_copy(store, reception, index, [image_bytes()] * index) for index in range(2, 6)]
        self.identify(store, first, {**work, 'number': 1}, '101')
        publisher.publish_asset(first)
        cases = (({**work, 'number': 2}, '102', None),
                 ({**work, 'series': 'Another quartet', 'number': 9}, '103', None),
                 ({**work, 'number': 4}, None, 'pages_differ'),
                 ({**work, 'number': 1}, '105', 'pages_differ'))
        for key, (fields, reference, review) in zip(others, cases):
            with self.subTest(fields=fields, reference=reference):
                self.identify(store, key, fields, reference)
                publisher.publish_asset(key)
                self.assertEqual(store.get('assets', key).get('reader_selection', {}).get('review'), review)

    def test_recheck_applies_only_to_requested_holds_with_settled_admissions(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()] * 2)
        third = self.add_copy(store, reception, 3, [image_bytes()] * 3)
        for key, number, reference in ((first, 1, '101'), (second, 2, '102'), (third, 1, '103')):
            self.identify(store, key, {'series': 'Quartet', 'title': 'Quartet', 'number': number}, reference)
            publisher.publish_asset(key)
        state = store.working_set('admit', {'assets': [second, third]})
        admission = state['assets'][second]['admission']
        for key in (second, third):
            asset = state['assets'][key]
            asset['reader_selection'] = {'review': 'work_unconfirmed', 'signature': asset['admission']['signature']}
        store.save(state, expected=state['revision'])
        unrelated = self.add_copy(store, reception, 4, [image_bytes()] * 4)
        self.identify(store, unrelated, {'title': 'Unrelated work'})
        self.strand_copy(publisher, unrelated, 'prepared')
        command = ['--state', str(store.directory), 'recheck-reviews']
        with self.assertRaises(LibraryError):
            run(parser().parse_args([*command, second, first, '--apply']))
        command.append(second)
        self.assertIn('reader_selection', store.get('assets', second))
        with patch.object(CopyOperations, 'has_nonterminal', return_value=True):
            self.assertEqual(run(parser().parse_args([*command, '--apply'])), {'held': 2, 'released_assets': []})
        with patch('sys.argv', ['booksys', *command, '--apply']), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(output.getvalue()), {'held': 2, 'released_assets': [second]})
        self.assertEqual(store.get('assets', second)['reader_selection']['review'], 'pages_differ')
        self.assertEqual(store.get('assets', second)['admission'], admission)
        self.assertEqual(store.get('assets', third)['reader_selection']['review'], 'work_unconfirmed')

    def test_double_seven_stays_in_holding_without_confirmed_identity(self):
        store, reception, first, publisher = self.copies()
        for key in (first, self.add_copy(store, reception, 2, [image_bytes()]),
                    self.add_copy(store, reception, 3, [image_bytes(), image_bytes()])):
            self.assertEqual(publisher.publish_asset(key)['status'], 'holding')
            self.assertNotIn('reader_selection', store.get('assets', key))

    def test_existing_holding_exposure_is_retained_when_identity_arrives(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        work = {'series': 'Messalina', 'number': 5, 'title': 'Le cinquième tome'}
        self.identify(store, first, work, '240926')
        publisher.publish_asset(first)
        holding = publisher.publish_asset(second)
        self.identify(store, second, work, '240926')
        self.assertEqual(publisher.publish_asset(second)['duplicate_of'], first)
        self.assertTrue((publisher.root / holding['target'] / 'book.cbz').exists())
        self.assertEqual(len(list(publisher.root.glob('classified/**/book.cbz'))), 1)

    def test_apply_precheck_uses_journal_phases_without_loading_records(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = create_catalog(self, root / 'state')
            from tests.copy_fixture import copy_operation
            operations = CopyOperations(store.backend()._database, 'admission')
            for phase in ('committed', 'interrupted', 'capacity_aborted'):
                operations.phase(copy_operation('a' * 64, phase, phase=phase))
            command = ['booksys', '--state', str(store.directory), 'reader-selection', '--isolated',
                       '--library', str(root / 'library'), '--reception', str(root / 'reception'),
                       '--select', 'keep', 'retain', '--apply']
            with (patch('sys.argv', command),
                  patch('library.cli.run', return_value={'status': 'retained'}) as apply,
                  patch.object(CopyOperations, 'records', side_effect=LibraryError('Full journal read'))):
                for phase in ('published', 'interrupted'):
                    with self.subTest(phase=phase), redirect_stdout(io.StringIO()) as output:
                        operations.phase(copy_operation('a' * 64, 'candidate', phase=phase),
                                         expected=None if phase == 'published' else 'published')
                        expected = {'status': 'retained'} if phase == 'interrupted' else {
                            'status': 'blocked', 'reason': 'Reconcile copy journals before a local catalogue write',
                        }
                        self.assertEqual((main(), json.loads(output.getvalue())),
                                         (0 if phase == 'interrupted' else 2, expected))
            apply.assert_called_once()

    def test_selection_cli_defaults_to_read_only_and_recovers_both_directions(self):
        store, reception, first, publisher = self.copies()
        second = self.add_copy(store, reception, 2, [image_bytes()])
        third = self.add_copy(store, reception, 3, [image_bytes()])
        work = {'series': 'Gaston', 'number': 23, 'title': 'Des boum et des paf'}
        published = {}
        for position, key in enumerate((first, second, third), 1):
            self.identify(store, key, {**work, 'number': position})
            published[key] = publisher.publish_asset(key)
        for key in (first, second, third):
            self.identify(store, key, work, '543574')
        command = ['--state', str(store.directory), 'reader-selection', '--isolated',
                   '--library', str(publisher.root), '--reception', str(reception)]
        def cli(*flags):
            return run(parser().parse_args([*command, *flags]))
        revision = store.revision
        groups = cli()['groups']
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['keep'], first)
        self.assertEqual({row['asset'] for row in groups[0]['eligible_to_retain']}, {second, third})
        preview = cli('--select', first, second)
        self.assertEqual(preview['status'], 'dry-run')
        self.assertEqual(store.revision, revision)
        self.assertFalse((publisher.root / '.recovery' / 'reader-selection').exists())
        # Inject interruption after the atomic move and before catalogue commit.
        with patch('library.catalog.Catalog.save', side_effect=LibraryError('interrupted')):
            with self.assertRaisesRegex(LibraryError, 'interrupted'):
                cli('--select', first, second, '--apply')
        self.assertFalse(Path(preview['source']).exists())
        self.assertTrue(Path(preview['target']).exists())
        self.assertEqual(cli('--select', first, second, '--apply')['status'], 'retained')
        self.assertEqual(cli('--select', first, second, '--apply')['status'], 'retained')
        self.assertEqual(store.get('assets', second)['reader_selection']['duplicate_of'], first)
        with self.assertRaisesRegex(LibraryError, 'serves as the default'):
            cli('--select', third, first, '--apply')
        journal = preview['journal']
        self.assertEqual(cli('--restore', journal)['status'], 'dry-run')
        with patch('library.catalog.Catalog.save', side_effect=LibraryError('interrupted')):
            with self.assertRaisesRegex(LibraryError, 'interrupted'):
                cli('--restore', journal, '--apply')
        self.assertEqual(cli('--restore', journal, '--apply')['status'], 'restored')
        self.assertEqual(cli('--restore', journal, '--apply')['status'], 'restored')
        self.assertEqual(store.get('assets', second)['admission']['operation'], published[second]['id'])
        publisher.reconcile()
        self.assertEqual(len(list(publisher.root.glob('classified/**/book.cbz'))), 3)
        self.assertTrue((Path(preview['target']).parent / 'selection.yaml').is_file())

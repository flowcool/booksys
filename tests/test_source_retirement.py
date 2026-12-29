"""Delete adult sources after publication, with synthetic names and files only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from library import content_screen, source_retirement
from library.admission import AdmissionPublisher
from library.business_stages import BusinessStages
from library.operational_state import CopyOperations
from library.origins import resolve_verified_origin
from library.primitives import LibraryError, empty
from library.reading import ReadingPublisher
from library.reading_continuous import RETIRE_METHOD, ReadingContinuous
from library.source_retirement import SourceHeld, SourceRetirement, retire_sources
from library.telegram_paths import SCOPES
from library.telegram_pull import receipt_origin
from library.work_items import WorkItems, WorkWait
from tests.postgres_fixture import create_catalog
from tests.test_operator_names import add, approval, double, row


class SettingTests(unittest.TestCase):
    def test_scope_is_explicit_and_off_by_default(self):
        with patch.dict(os.environ):
            os.environ.pop(source_retirement.SETTING, None)
            self.assertFalse(source_retirement.automatic())
            for value, expected in (('off', False), ('adult', True)):
                os.environ[source_retirement.SETTING] = value
                self.assertEqual(source_retirement.automatic(), expected)
            for value in ('all', '1', ''):
                os.environ[source_retirement.SETTING] = value
                with self.assertRaises(LibraryError):
                    source_retirement.automatic()


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class SourceRetirementTests(unittest.TestCase):
    def setUp(self):
        from test_library_readers import image_bytes

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.archive, self.originals, self.reception, self.library, reading = (
            self.base / name for name in ('archive', 'originals', 'reception', 'library', 'reading'))
        for folder in (self.archive / 'BD_X18', self.originals, self.reception, reading, self.base / 'work'):
            folder.mkdir(parents=True, mode=0o755)
        for target, value in (('library.origins.ARCHIVE_ROOT', self.archive),
                              ('library.intake.EXTERNAL_ROOT', self.originals),
                              ('library.decode.WORK_ROOT', str(self.base / 'work'))):
            self.enterContext(patch(target, value))
        self.enterContext(patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies'}))
        state, self.assets, self.files = empty(), [], []
        for index in (1, 2, 3):
            path = self.archive / 'BD_X18' / f'{index}_file.cbz'
            with zipfile.ZipFile(path, 'w') as book:
                book.comment = str(index).encode()
                book.writestr('001.png', image_bytes())
            manifest = [{'name': '001.png', 'size': len(image_bytes()),
                         'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
            self.files.append(path)
            self.assets.append(add(state, index, digest=hashlib.sha256(path.read_bytes()).hexdigest(),
                                   size=path.stat().st_size, page_manifest=manifest, assertions=[]))
        self.catalog = create_catalog(self, self.base / 'state', state)
        self.reading = ReadingPublisher(reading, self.catalog.directory, check_mount=lambda: None)
        self.enterContext(patch('library.reading.configured', return_value=self.reading))
        self.enterContext(patch('library.source_retirement.configured', return_value=self.reading))
        self.cutoff = datetime.now(timezone.utc)
        self.work = WorkItems(self.catalog.backend()._database)
        self.addCleanup(self.work.close)
        self.retirement = SourceRetirement(self.catalog, self.library, self.reading)

    def record(self, asset):
        return self.catalog.backend().get('assets', asset, media=False)

    def availability(self, asset):
        return [self.catalog.backend().get('origins', oid)['availability'] for oid in self.record(asset)['origins']]

    def service(self, *, sources=True):
        service = ReadingContinuous(self.catalog, self.library, self.reading, self.cutoff,
                                    reception=self.reception, retire_sources=sources)
        self.addCleanup(service.close)
        return service

    def approve(self, *rows):
        from library.operator_names import approve_names

        return approve_names(self.catalog, approval(self.base, *rows), 'review', apply_changes=True)['assets']

    def admit(self, asset):
        return AdmissionPublisher(self.catalog, self.reception, self.library, isolated=True).publish_asset(asset)

    def publish(self, index=0):
        """Take one asset through its ordinary publication, without the retirement queue."""
        asset = self.assets[index]
        self.approve(row(asset, chapter=str(index + 1)))
        self.admit(asset)
        service = self.service(sources=False)
        self.assertEqual(service.step(), 'done')
        return asset

    def retired_private(self, index=0):
        asset = self.publish(index)
        self.assertEqual(self.service(sources=False).retire_step(), 'done')
        self.assertTrue(self.files[index].exists())
        return asset

    def public(self, asset):
        return next(self.reading.root / item['target'] for item in self.reading.records().values()
                    if item['asset'] == asset)

    def save(self, change):
        state = self.catalog.read()
        change(state)
        self.catalog.save(state, expected=state['revision'])

    def refusal(self, asset, *, action='retire'):
        with self.assertRaises(SourceHeld) as caught:
            getattr(self.retirement, action)(asset)
        return caught.exception.hold

    def queue(self, asset):
        with self.catalog.backend()._database.connection() as db:
            return db.execute("SELECT state,wait_reason,input_rev,method FROM work_items "
                              "WHERE stage='reading-retire' AND item=%s", (asset,)).fetchone()

    def block(self, asset):
        def change(state):
            content_screen.exclude(state['assets'][asset])
            state['assets'][asset]['operator_block'] = {'rule': 'rule-1', 'at': self.cutoff.isoformat()}
        self.save(change)

    def test_worker_deletes_the_source_after_the_private_copy(self):
        asset = self.publish()
        source = self.files[0]
        size, before = source.stat().st_size, self.public(asset).read_bytes()
        off = self.service(sources=False)
        self.assertEqual(off.retire_step(), 'done')
        self.assertTrue(source.exists())
        self.assertEqual(self.queue(asset)[3], RETIRE_METHOD)

        # The setting reopens finished private retirements for the source step.
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(source.exists())
        self.assertEqual(self.public(asset).read_bytes(), before)
        self.assertTrue(all(path.exists() for path in self.files[1:]))
        record = self.record(asset)
        receipt, = record['source_retirement']['sources']
        self.assertEqual({name: receipt[name] for name in ('origin', 'size', 'sha256', 'reason')},
                         {'origin': record['origins'][0], 'size': size, 'sha256': asset, 'reason': 'published'})
        self.assertEqual(receipt['reading'], {
            'asset': asset, 'target': 'adult/Sample Saga/Sample Saga c001.cbz',
            'sha256': hashlib.sha256(before).hexdigest()})
        self.assertIsNotNone(datetime.fromisoformat(receipt['at']).tzinfo)
        self.assertNotIn('pending', record['source_retirement'])
        self.assertEqual(self.availability(asset), ['retired'])

        # A later pass, a restart and a disabled setting find nothing to do.
        revision = self.catalog.revision
        for service in (worker, self.service(), self.service(sources=False)):
            service.retirement_full_at = 0
            self.assertEqual(service.retire_step(), 'idle')
        self.assertEqual(self.retirement.retire(asset)['bytes'], 0)
        self.assertEqual(self.catalog.revision, revision)

    def test_new_publication_loses_both_copies_in_one_step(self):
        asset = self.publish()
        self.assertEqual(self.service().retire_step(), 'done')
        self.assertFalse(self.files[0].exists())
        self.assertFalse((self.library / self.record(asset)['admission']['target'] / 'book.cbz').exists())

    def test_no_stage_works_on_a_retired_source(self):
        from library.evidence_stage import obligation
        from library.stage_model import METHODS, Obligation, Task
        from library.stage_runtime import StageRuntime

        asset = self.retired_private()
        self.retirement.retire(asset)
        now = datetime.now(timezone.utc)
        business = BusinessStages(self.catalog, self.reception, self.library, MagicMock())

        def change(state):
            state['assets'][asset]['stage_metadata'] = {'outcome': 'retry', 'method': 'old', 'evidence': 'old',
                                                       'next_at': (now - timedelta(days=1)).isoformat()}
            state['assets'][asset]['work_result']['work']['title'] = 'Another title'
        self.save(change)
        public = self.public(asset).read_bytes()
        with patch.dict('library.stage_model.METHODS', dict.fromkeys(('evidence', 'metadata', 'copies'), 'new')):
            closure = self.catalog.working_set('identify', {'assets': [asset]}, media=False)
            self.assertEqual(business.obligations(closure, asset, now=now), [])
            self.assertIsNone(obligation(self.record(asset), asset, now))
        runtime = StageRuntime(self.base, self.reception, self.base / 'collector', providers=MagicMock(),
                               client=None, browser=None, isolated=True)
        providers = business.providers
        providers.events = []
        with patch.object(runtime, 'queue_gate', return_value=''):
            for stage, expected in (('evidence', ''), ('metadata', ''), ('copies', 'superseded')):
                key = Obligation(stage, asset, 'late', METHODS[stage]).key
                task = Task(key, stage, asset, 'late', METHODS[stage], now.isoformat(), now.isoformat())
                self.assertEqual(runtime.ready(task, now), expected)
                if stage != 'copies':
                    revision = self.catalog.revision
                    self.assertEqual(business.execute(task, now=now).outcome, 'done')
                    self.assertEqual(self.catalog.revision, revision)
        self.assertEqual(providers.mock_calls, [])
        # The manual admission returns the retained operation and converts nothing.
        self.assertEqual(self.admit(asset)['id'], self.record(asset)['admission']['operation'])
        self.assertEqual(self.public(asset).read_bytes(), public)
        self.assertEqual(self.service().step(), 'idle')
        with self.assertRaisesRegex(LibraryError, 'source was deleted'):
            resolve_verified_origin(self.catalog, self.reception, self.catalog.read(), asset)

    def test_refuses_a_reading_file_that_is_not_the_receipt(self):
        asset = self.retired_private()
        public = self.public(asset)
        content = public.read_bytes()
        public.write_bytes(content + b'edited')
        self.assertEqual(self.refusal(asset), 'reading_changed')
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'blocked')
        self.assertEqual(self.queue(asset)[:2], ('blocked', 'reading_changed'))
        public.unlink()
        self.assertEqual(self.refusal(asset), 'reading_missing')
        public.write_bytes(content)
        records = self.reading.records()
        issue, = records
        self.reading.save({issue: {**records[issue], 'pending': True}})
        self.assertEqual(self.refusal(asset), 'reading_unconfirmed')
        self.reading.save({})
        self.assertEqual(self.refusal(asset), 'reading_not_published')
        self.assertTrue(self.files[0].exists())
        self.assertNotIn('source_retirement', self.record(asset))
        self.assertEqual(self.availability(asset), ['validated'])

    def test_refuses_unproven_ownership_and_changed_files(self):
        asset = self.publish()
        self.assertEqual(self.refusal(asset), 'private_copy_present')
        self.assertEqual(self.service(sources=False).retire_step(), 'done')
        source, content = self.files[0], self.files[0].read_bytes()
        for changed, reason in ((content + b'x', 'file_changed'), (content[:-1] + b'x', 'file_changed')):
            source.write_bytes(changed)
            self.assertEqual(self.refusal(asset), reason)
        source.unlink()
        self.assertEqual(self.refusal(asset), 'source_missing')
        elsewhere = self.base / 'elsewhere.cbz'
        elsewhere.write_bytes(content)
        source.symlink_to(elsewhere)
        self.assertEqual(self.refusal(asset), 'unsafe_path')
        source.unlink()
        source.write_bytes(content)
        with patch.object(CopyOperations, 'has_nonterminal', return_value=True):
            self.assertEqual(self.refusal(asset), 'copy_recovery_pending')

        # One foreign or shared origin keeps every file of the asset.
        oid, = self.record(asset)['origins']
        other = self.assets[1]
        self.save(lambda state: state['assets'][other]['origins'].append(oid))
        self.assertEqual(self.refusal(asset), 'source_shared')
        self.save(lambda state: state['assets'][other]['origins'].remove(oid))
        channel, topic = SCOPES['BD_FrBe']
        foreign, origin = receipt_origin({
            'peer': channel, 'topic': topic, 'message': 9, 'path': 'BD_FrBe/9_file.cbz', 'original_name': 'file.cbz',
            'size': len(content), 'sha256': asset, 'completion_proof': 'native',
            'completion_ref': 'receipts/9.json'}, 'BD_FrBe')

        def link(state):
            state['origins'][foreign] = {**origin, 'availability': 'validated', 'sha256': asset}
            state['assets'][asset]['origins'].append(foreign)
        self.save(link)
        self.assertEqual(self.refusal(asset), 'source_unsupported')
        self.assertEqual(source.read_bytes(), content)

    def test_waits_for_other_work_and_starts_again_without_an_operator(self):
        asset = self.retired_private()
        now = datetime.now(timezone.utc)
        self.work.add('evidence', asset, input_rev='r', method='m', now=now)
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'blocked')
        self.assertEqual(self.queue(asset)[:2], ('blocked', 'source_work_pending'))
        worker.retirement_full_at = 0
        self.assertEqual(worker.retire_step(), 'idle')
        item = self.work.claim('evidence', 'worker', now=now)
        self.assertEqual(self.refusal(asset), 'source_work_pending')
        self.work.done(item, now=now)
        worker.retirement_full_at = 0
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(self.files[0].exists())

    def test_a_claim_after_the_intent_cancels_the_deletion(self):
        asset = self.retired_private()
        intend = SourceRetirement._intend

        def then_claim(retirement, key, plan):
            intent = intend(retirement, key, plan)
            self.assertEqual(self.availability(asset), ['retiring'])
            self.work.add('evidence', asset, input_rev='r', method='m')
            self.assertIsNotNone(self.work.claim('evidence', 'worker'))
            return intent

        with patch.object(SourceRetirement, '_intend', autospec=True, side_effect=then_claim):
            self.assertEqual(self.refusal(asset), 'source_work_pending')
        self.assertTrue(self.files[0].exists())
        self.assertEqual(self.availability(asset), ['validated'])
        self.assertNotIn('source_retirement', self.record(asset))

    def test_an_interrupted_deletion_resumes_at_each_step(self):
        for index, target in enumerate(('_serialized', '_settle')):
            asset = self.retired_private(index)
            with self.subTest(target), patch.object(SourceRetirement, target, side_effect=RuntimeError('stop')):
                with self.assertRaisesRegex(RuntimeError, 'stop'):
                    self.retirement.retire(asset)
            self.assertEqual(self.files[index].exists(), target == '_serialized')
            self.assertEqual(self.availability(asset), ['retiring'])
            pending = self.record(asset)['source_retirement']['pending']
            unlinked = []
            unlink = Path.unlink

            def count(path, *args, **kwargs):
                unlinked.append(path)
                return unlink(path, *args, **kwargs)
            with patch.object(Path, 'unlink', count):
                self.assertEqual(self.retirement.retire(asset)['bytes'], pending['sources'][0]['size'])
            self.assertEqual(unlinked.count(self.files[index]), int(target == '_serialized'))
            self.assertEqual(self.availability(asset), ['retired'])
            self.assertEqual(len(self.record(asset)['source_retirement']['sources']), 1)

    def test_a_finished_deletion_settles_even_if_the_reading_file_changed_later(self):
        asset = self.retired_private()
        with patch.object(SourceRetirement, '_settle', side_effect=RuntimeError('stop')), \
                self.assertRaisesRegex(RuntimeError, 'stop'):
            self.retirement.retire(asset)
        self.public(asset).write_bytes(b'edited later')
        self.assertEqual(self.retirement.retire(asset)['kept'], 0)
        self.assertEqual(self.availability(asset), ['retired'])

    def test_nfs_errors_do_not_create_a_false_receipt(self):
        asset = self.retired_private()
        source = self.files[0]
        unlink = Path.unlink

        def lost_reply(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path == source:
                raise FileNotFoundError(path)

        with patch.object(SourceRetirement, '_serialized', side_effect=RuntimeError('stop')), \
                self.assertRaises(RuntimeError):
            self.retirement.retire(asset)
        # An unmounted archive also hides the file. It is not a deletion.
        away = self.base / 'away'
        source.parent.rename(away)
        with self.assertRaises(WorkWait):
            self.retirement.retire(asset)
        self.assertEqual(self.availability(asset), ['retiring'])
        away.rename(source.parent)
        with patch.object(Path, 'unlink', lost_reply):
            self.assertEqual(self.retirement.retire(asset)['status'], 'retired')
        self.assertFalse(source.exists())
        self.assertEqual(self.availability(asset), ['retired'])

    def test_a_read_only_source_waits_before_the_intent(self):
        asset = self.retired_private()
        with patch('library.source_retirement.os.access', return_value=False), self.assertRaises(WorkWait):
            self.retirement.retire(asset)
        self.assertEqual(self.availability(asset), ['validated'])

    def test_the_same_bytes_from_another_message_are_deleted_later(self):
        asset = self.retired_private()
        content = self.files[0].read_bytes()
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'done')
        again = self.archive / 'BD_X18/8_file.cbz'
        again.write_bytes(content)
        channel, topic = SCOPES['BD_X18']
        oid, origin = receipt_origin({
            'peer': channel, 'topic': topic, 'message': 8, 'path': 'BD_X18/8_file.cbz', 'original_name': 'file.cbz',
            'size': len(content), 'sha256': asset, 'completion_proof': 'native',
            'completion_ref': 'receipts/8.json'}, 'BD_X18')
        from library.intake import receive_external

        self.save(lambda state: state['origins'].update({oid: origin}))
        successors = []
        prepared = receive_external(self.catalog, oid, at=self.cutoff, successors=successors)
        self.catalog.backend().commit(prepared.change, expected_revision=prepared.revision, conflict=prepared.conflict)
        self.assertEqual(successors, [])
        self.assertEqual(self.availability(asset), ['retired', 'validated'])
        worker.retirement_full_at = 0
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(again.exists())
        self.assertEqual(len(self.record(asset)['source_retirement']['sources']), 2)

    def test_operator_duplicate_needs_its_kept_copy(self):
        from library.operator_names import restore_duplicate

        kept = self.publish()
        other = self.assets[1]
        self.assertEqual(self.approve(double(other, kept)), {'excluded': [other]})
        public = self.public(kept)
        content = public.read_bytes()
        public.write_bytes(b'edited')
        self.assertEqual(self.refusal(other), 'reading_changed')
        public.write_bytes(content)
        worker = self.service()
        self.assertEqual([worker.retire_step() for _ in range(3)], ['done', 'done', 'idle'])
        self.assertFalse(self.files[1].exists())
        receipt, = self.record(other)['source_retirement']['sources']
        self.assertEqual((receipt['reason'], receipt['reading']['asset']), ('operator_duplicate', kept))
        with self.assertRaisesRegex(LibraryError, 'is complete'):
            restore_duplicate(self.catalog, other, apply_changes=True)

    def duplicate_with_private_copy(self):
        kept = self.publish()
        other = self.assets[1]
        admission = self.admit(other)
        self.assertEqual(self.approve(double(other, kept)), {'excluded': [other]})
        return kept, other, self.library / admission['target'] / 'book.cbz'

    def test_operator_duplicate_loses_its_source_and_private_copy(self):
        kept, other, private = self.duplicate_with_private_copy()
        source_bytes, private_bytes = self.files[1].stat().st_size, private.stat().st_size
        report = retire_sources(self.catalog, self.library)
        self.assertEqual(report['classes'], {'operator_duplicate': {
            'assets': 1, 'source_bytes': source_bytes, 'private_bytes': private_bytes}})
        self.assertEqual(report['refused'], {'private_copy_present': [kept]})
        self.assertTrue(private.exists() and self.files[1].exists())
        listed = self.base / 'lot.txt'
        listed.write_text(other + '\n')
        report = retire_sources(self.catalog, self.library, assets=listed, apply_changes=True)
        self.assertEqual(report['classes']['operator_duplicate']['private_bytes'], private_bytes)
        self.assertFalse(private.exists() or self.files[1].exists())
        self.assertTrue((private.parent / 'fiche.md').exists())
        self.assertTrue(self.files[0].exists() and self.public(kept).exists())
        record = self.record(other)['source_retirement']
        self.assertEqual([len(record['sources']), len(record['private'])], [1, 1])
        self.assertEqual(record['private'][0]['sha256'], self.record(other)['admission']['manifest']['book.cbz'])
        self.assertEqual({row['reading']['asset'] for row in record['sources'] + record['private']}, {kept})
        AdmissionPublisher(self.catalog, self.reception, self.library, isolated=True).reconcile()

    def test_operator_duplicate_resumes_between_its_two_deletions(self):
        from library.operator_names import restore_duplicate

        _, other, private = self.duplicate_with_private_copy()
        unlink = Path.unlink

        def stop(path, *args, **kwargs):
            if path == self.files[1]:
                raise RuntimeError('stop')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', stop), self.assertRaisesRegex(RuntimeError, 'stop'):
            self.retirement.retire(other)
        self.assertEqual((private.exists(), self.files[1].exists()), (False, True))
        self.assertIn('pending', self.record(other)['source_retirement'])
        for apply in (False, True):
            with self.assertRaisesRegex(LibraryError, 'has started'):
                restore_duplicate(self.catalog, other, apply_changes=apply)
        self.assertEqual(self.retirement.retire(other)['kept'], 0)
        self.assertFalse(self.files[1].exists())
        record = self.record(other)['source_retirement']
        self.assertEqual([len(record['sources']), len(record['private']), 'pending' in record], [1, 1, False])

    def test_operator_duplicate_refuses_an_unproven_replacement(self):
        kept, other, private = self.duplicate_with_private_copy()
        records = self.reading.records()
        (issue, own), = records.items()
        for pending in (True, False):
            self.reading.save({issue: own, f'{other}:{other}': {
                **own, 'asset': other, 'target': 'adult/Sample Saga/Sample Saga c002.cbz', 'pending': pending}})
            self.assertEqual(self.refusal(other), 'duplicate_published')
        self.reading.save(records)

        def update(asset, **fields):
            self.save(lambda state: state['assets'][asset].update(fields))
        update(kept, reader_selection={'duplicate_of': self.assets[2]})
        self.assertEqual(self.refusal(other), 'kept_copy_not_eligible')
        self.save(lambda state: state['assets'][kept].pop('reader_selection'))

        # The kept copy changes after the intent, before the deletion.
        intend = SourceRetirement._intend

        def then_exclude(retirement, key, plan):
            intent = intend(retirement, key, plan)
            update(kept, disposition='exclude', disposition_reason='operator_duplicate')
            return intent
        with patch.object(SourceRetirement, '_intend', autospec=True, side_effect=then_exclude):
            self.assertEqual(self.refusal(other), 'kept_copy_not_eligible')
        self.assertTrue(private.exists() and self.files[1].exists())
        self.assertNotIn('source_retirement', self.record(other))

    def test_an_automatic_duplicate_is_not_eligible(self):
        kept = self.publish()
        other = self.assets[1]
        self.save(lambda state: state['assets'][other].update(reader_selection={'duplicate_of': kept}))
        self.assertIn(self.refusal(other), ('private_copy_unproven', 'private_copy_present'))
        self.assertTrue(self.files[1].exists())

    def test_operator_block_deletes_the_source_and_every_private_copy(self):
        asset = self.assets[1]
        first = self.admit(asset)
        self.approve(row(asset, chapter='2'))
        second = self.admit(asset)
        copies = [self.library / second['target'] / 'book.cbz',
                  self.library / '.recovery' / second['id'] / 'book.cbz']
        self.assertNotEqual(first['id'], second['id'])
        self.assertTrue(all(path.exists() for path in copies))
        self.block(asset)
        # The text screen alone never deletes a file.
        screened = self.assets[2]
        self.save(lambda state: content_screen.exclude(state['assets'][screened]))
        self.assertEqual(self.refusal(screened), 'content_screen')
        worker = self.service()
        self.assertEqual([worker.retire_step() for _ in range(2)], ['done', 'idle'])
        self.assertFalse(self.files[1].exists())
        self.assertFalse(any(path.exists() for path in copies))
        self.assertTrue((self.library / second['target'] / 'fiche.md').exists())
        self.assertTrue(self.files[2].exists())
        record = self.record(asset)
        self.assertTrue(content_screen.operator_blocked(record))
        self.assertEqual({item['path'] for item in record['source_retirement']['private']},
                         {str(path.relative_to(self.library)) for path in copies})
        AdmissionPublisher(self.catalog, self.reception, self.library, isolated=True).reconcile()

    def test_a_later_block_removes_older_private_copies_after_publication(self):
        asset = self.assets[0]
        self.admit(asset)
        self.publish()
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'done')
        old = list((self.library / '.recovery').glob('*/book.cbz'))
        self.assertEqual(len(old), 1)
        self.block(asset)
        worker.retirement_full_at = 0
        self.assertEqual([worker.retire_step(), worker.retire_step()], ['done', 'idle'])
        self.assertFalse(old[0].exists())
        self.assertTrue(self.public(asset).exists())

    def test_disabled_setting_holds_queued_work_until_it_returns(self):
        asset = self.retired_private()
        with patch.object(SourceRetirement, 'retire', side_effect=WorkWait('later', reason='nas_unavailable')):
            self.assertEqual(self.service().retire_step(), 'defer')
        off = self.service(sources=False)
        with self.catalog.backend()._database.connection(write=True) as db:
            db.execute("UPDATE work_items SET next_at=now() WHERE stage='reading-retire'")
        self.assertEqual(off.retire_step(), 'blocked')
        self.assertEqual(self.queue(asset)[:2], ('blocked', 'source_retirement_off'))
        self.assertTrue(self.files[0].exists())
        self.assertEqual(self.service().retire_step(), 'done')
        self.assertFalse(self.files[0].exists())

    def test_preview_is_read_only_and_apply_needs_an_exact_lot(self):
        first, second = self.retired_private(0), self.publish(1)
        revision = self.catalog.revision
        for quick in (False, True):
            report = retire_sources(self.catalog, self.library, quick=quick)
            self.assertEqual((report['applied'], report['candidates'], report['bytes']),
                             (False, 2, self.files[0].stat().st_size))
            self.assertEqual([item['asset'] for item in report['eligible']], [first])
            self.assertEqual(report['refused'], {'private_copy_present': [second]})
        self.assertEqual(self.catalog.revision, revision)
        for options in ({}, {'limit': 0}, {'limit': 1, 'quick': True}):
            with self.assertRaises(LibraryError):
                retire_sources(self.catalog, self.library, apply_changes=True, **options)
        listed = self.base / 'lot.txt'
        listed.write_text(second + '\n')
        self.assertEqual(retire_sources(self.catalog, self.library, assets=listed, apply_changes=True)['retired'], [])
        self.assertTrue(self.files[0].exists())
        listed.write_text(first + '\n')
        report = retire_sources(self.catalog, self.library, assets=listed, apply_changes=True)
        self.assertEqual([item['asset'] for item in report['retired']], [first])
        self.assertFalse(self.files[0].exists())
        listed.write_text('not-a-hash')
        with self.assertRaises(LibraryError):
            retire_sources(self.catalog, self.library, assets=listed)


if __name__ == '__main__':
    unittest.main()

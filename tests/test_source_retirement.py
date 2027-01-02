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
from library.reading_retirement import ReadingRetirement
from library.reading_continuous import RETIRE_METHOD, ReadingContinuous
from library.source_retirement import SourceHeld, SourceRetirement, retire_sources
from library.telegram_paths import SCOPES
from library.telegram_pull import receipt_origin
from library.work_items import WorkItems, WorkWait
from tests.postgres_fixture import create_catalog
from tests.reading_journal_fixture import set_publications
from tests.test_operator_names import add, approval, double, row, standard, standard_list


class SettingTests(unittest.TestCase):
    def test_scope_is_explicit_and_off_by_default(self):
        with patch.dict(os.environ):
            os.environ.pop(source_retirement.SETTING, None)
            self.assertFalse(source_retirement.automatic())
            for value, expected in (('off', False), ('adult', True), ('telegram', True)):
                os.environ[source_retirement.SETTING] = value
                self.assertEqual(source_retirement.automatic(), expected)
            for value in ('all', '1', ''):
                os.environ[source_retirement.SETTING] = value
                with self.assertRaises(LibraryError):
                    source_retirement.automatic()

    def test_manual_cli_scope_defaults_to_adult(self):
        from library.cli import parser

        arguments = ['--state', 'state', 'retire-sources', '--library', 'library']
        with patch.dict(os.environ, {source_retirement.SETTING: 'telegram'}):
            self.assertEqual(parser().parse_args(arguments).scope, 'adult')
            self.assertEqual(parser().parse_args(arguments + ['--scope', 'telegram']).scope, 'telegram')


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

    def publish(self, index=0, *, volume=False):
        """Take one asset through its ordinary publication, without the retirement queue."""
        asset = self.assets[index]
        number = str(index + 1)
        self.approve(row(asset, volume=number) if volume else row(asset, chapter=number))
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
            content_screen.exclude(state['assets'][asset], 'rule-1')
        self.save(change)

    def test_hentai_target_is_not_a_public_copy_for_reconstruction(self):
        asset = self.assets[0]
        issue = f'{asset}:{asset}'
        target = 'hentai/S/S c001.cbz'
        public = self.reading.root / target
        public.parent.mkdir(parents=True)
        public.write_bytes(b'copy')
        set_publications(self.reading, {issue: {
            'asset': asset, 'sha256': asset, 'target': target, 'previous': '', 'pending': False}})
        retirement = ReadingRetirement(self.catalog, self.reception, self.library, self.reading)
        self.assertIsNone(retirement._public_copy(issue, self.reading.journal()))

    def test_retirement_rechecks_the_current_channel_flag(self):
        from library.telegram_channels import SETTING, load_channels

        asset = self.retired_private()
        policy = self.base / "channels.yaml"
        with patch.dict(os.environ, {SETTING: str(policy)}):
            for flag in ("false", "true"):
                policy.write_text(f"- {{name: BD_X18, channel: {SCOPES['BD_X18'][0]}, adult: {flag}}}")
                _, adult, _ = load_channels()
                with patch.object(source_retirement, "ADULT_SCOPES", adult):
                    if flag == "false":
                        self.assertEqual(self.refusal(asset), "source_unsupported")
                        self.assertTrue(self.files[0].exists())
                    else:
                        self.assertEqual(self.service().retire_step(), "done")
                        self.assertFalse(self.files[0].exists())

    def test_telegram_scope_retires_only_published_standard_telegram_sources(self):
        from library.intake import external_origins
        from library.operator_names import approve_names
        from test_library_readers import image_bytes

        scope = self.archive / 'BD_FrBe'
        scope.mkdir()
        standard_assets, sources = [], []
        manifest = [{'name': '001.png', 'size': len(image_bytes()), 'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
        for index in (4, 5):
            source = scope / f'{index}_file.cbz'
            with zipfile.ZipFile(source, 'w') as book:
                book.comment = str(index).encode()
                book.writestr('001.png', image_bytes())
            asset = hashlib.sha256(source.read_bytes()).hexdigest()
            self.save(lambda state: add(state, index, scope='BD_FrBe', digest=asset,
                                       size=source.stat().st_size, page_manifest=manifest, assertions=[]))
            standard_assets.append(asset)
            sources.append(source)
        published, duplicate = standard_assets
        approved = standard_list(self.base,
            standard(published, 'bd/Plain Saga/Plain Saga v01.cbz', volume='1'))
        self.assertEqual(approve_names(self.catalog, approved, 'review', apply_changes=True)['assets'],
                         {'approved': [published]})
        self.admit(published)
        worker = self.service(sources=False)
        self.assertEqual(worker.step(), 'done')
        self.assertEqual(worker.retire_step(), 'done')
        approved = standard_list(self.base, standard(duplicate, '', decision='DOUBLON', kept=published))
        self.assertEqual(approve_names(self.catalog, approved, 'review', apply_changes=True)['assets'],
                         {'excluded': [duplicate]})

        listed = self.base / 'lot.txt'
        listed.write_text(f'{published}\n{duplicate}\n')
        self.assertEqual(retire_sources(self.catalog, self.library, assets=listed)['refused_counts'],
                         {'standard_file': 2})
        report = retire_sources(self.catalog, self.library, assets=listed, scope='telegram')
        self.assertEqual(report['scope'], 'telegram')
        self.assertEqual([row['asset'] for row in report['eligible']], [published])
        self.assertEqual(report['refused'], {'standard_file': [duplicate]})
        discovered = retire_sources(self.catalog, self.library, scope='telegram')
        self.assertEqual([row['asset'] for row in discovered['eligible']], [published])
        self.assertNotIn(duplicate, discovered['refused'].get('standard_file', []))

        # A personal copy linked to the published asset stops every source effect.
        personal = self.originals / 'personal.cbz'
        personal.write_bytes(sources[0].read_bytes())
        oid, origin = next(external_origins(self.originals))
        telegram_oid, = self.record(published)['origins']
        def link(state):
            state['origins'][oid] = {**origin, 'availability': 'validated', 'sha256': published}
            state['assets'][published]['origins'].append(oid)
        self.save(link)
        listed.write_text(published + '\n')
        for links in ([telegram_oid, oid], [oid]):
            self.save(lambda state: state['assets'][published].update(origins=links))
            report = retire_sources(self.catalog, self.library, assets=listed, scope='telegram', apply_changes=True)
            self.assertEqual(report['refused'], {'source_unsupported': [published]})
            self.assertTrue(sources[0].is_file() and personal.is_file())
        self.save(lambda state: state['assets'][published].update(origins=[telegram_oid]))

        # Discovery reopens a completed private retirement in the wider scope.
        worker = ReadingContinuous(self.catalog, self.library, self.reading, self.cutoff,
                                   reception=self.reception, retire_sources=True, source_scope='telegram')
        self.addCleanup(worker.close)
        worker.retire_step(claim=False)
        self.assertEqual(self.queue(published)[0], 'ready')
        public = self.public(published).read_bytes()
        report = retire_sources(self.catalog, self.library, assets=listed, scope='telegram', apply_changes=True)
        self.assertEqual([row['asset'] for row in report['retired']], [published])
        self.assertFalse(sources[0].exists())
        self.assertEqual(self.public(published).read_bytes(), public)
        self.assertTrue(sources[1].exists() and personal.exists())
        self.assertEqual(self.availability(published), ['retired'])
        receipt, = self.record(published)['source_retirement']['sources']
        self.assertEqual((receipt['origin'], receipt['sha256']), (telegram_oid, published))
        self.assertEqual(receipt['reading']['sha256'], hashlib.sha256(public).hexdigest())
        self.assertEqual(worker.retire_step(discover=False), 'done')
        self.assertTrue(personal.exists())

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
            'asset': asset, 'target': 'hentai/Sample Saga/Sample Saga c001.cbz',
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
        from library.identification_limit import FIELD
        from library.metadata import enrich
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
        runtime = StageRuntime(self.base, self.reception, self.base / 'collector', providers=MagicMock(),
                               client=None, browser=None, isolated=True)
        providers = business.providers
        providers.events = []
        with patch.object(runtime, 'queue_gate', return_value=''):
            for stage, expected in (('metadata', ''), ('copies', 'superseded')):
                key = Obligation(stage, asset, 'late', METHODS[stage]).key
                task = Task(key, stage, asset, 'late', METHODS[stage], now.isoformat(), now.isoformat())
                self.assertEqual(runtime.ready(task, now), expected)
                if stage != 'copies':
                    revision = self.catalog.revision
                    self.assertEqual(business.execute(task, now=now).outcome, 'done')
                    self.assertEqual(self.catalog.revision, revision)
        self.assertEqual(providers.mock_calls, [])
        # A manual search reads nothing and is not a failed search.
        enrich(self.catalog, asset, providers, [])
        self.assertNotIn(FIELD, self.record(asset))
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
        set_publications(self.reading, {issue: {**records[issue], 'pending': True}})
        self.assertEqual(self.refusal(asset), 'reading_unconfirmed')
        set_publications(self.reading, {})
        self.assertEqual(self.refusal(asset), 'reading_not_published')
        self.assertTrue(self.files[0].exists())
        self.assertNotIn('source_retirement', self.record(asset))
        self.assertEqual(self.availability(asset), ['validated'])

    def test_repair_releases_changed_publication_and_duplicate_holds(self):
        from library.reading_hash_repair import repair_assets
        from library.reader_inputs import sha256
        from reading_relocation_fixture import tag_move

        asset, duplicate, private = self.duplicate_with_private_copy(volume=True)
        records = self.reading.records()
        issue, = records
        target = records[issue]['target']
        original = 'bd/' + target.partition('/')[2]
        public = self.reading.root / original
        public.parent.mkdir(parents=True, mode=0o755)
        public.parent.parent.chmod(0o755)
        (self.reading.root / target).rename(public)
        set_publications(self.reading, {issue: {**records[issue], 'target': original}})
        self.assertEqual(self.service(sources=False).retire_step(), 'done')
        old_receipt = self.retirement_receipt(asset)
        tag_move(self.reading, issue, original, target, public.read_bytes() + b'tagged')
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'blocked')
        self.assertEqual(worker.retire_step(), 'blocked')
        for key in (asset, duplicate):
            self.assertEqual(self.queue(key)[:2], ('blocked', 'reading_changed'))
        untouched = self.assets[2]
        self.work.add('reading-retire', untouched, input_rev='other', method=RETIRE_METHOD, blocked='reading_changed')
        preview, = repair_assets(self.reading, [asset], apply=False)
        self.assertEqual(preview['status'], 'would_repair')
        for key in (asset, duplicate):
            self.assertEqual(self.queue(key)[:2], ('blocked', 'reading_changed'))

        # A stopped process can leave the journal committed before releasing work.
        with patch.object(WorkItems, 'release', side_effect=RuntimeError('stop')):
            with self.assertRaisesRegex(RuntimeError, 'stop'):
                list(repair_assets(self.reading, [asset], apply=True))
        self.assertEqual(self.reading.records()[issue]['sha256'], sha256(self.reading.root / target))
        result, = repair_assets(self.reading, [asset], apply=True)
        self.assertEqual(result['status'], 'already_repaired')
        self.assertEqual(set(result['released']), {asset, duplicate})
        self.assertEqual(self.queue(untouched)[:2], ('blocked', 'reading_changed'))
        for key in (asset, duplicate):
            self.assertEqual(self.queue(key)[:2], ('ready', ''))
        self.assertEqual(worker.retire_step(), 'done')
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(self.files[0].exists() or self.files[1].exists() or private.exists())
        self.assertEqual(self.retirement_receipt(asset), old_receipt)

    def test_retirement_reads_the_repaired_hash_under_the_lock(self):
        from library.reading_hash_repair import repair_hash
        from reading_relocation_fixture import tag_move

        asset = self.publish(volume=True)
        records = self.reading.records()
        issue, = records
        target = records[issue]['target']
        original = 'bd/' + target.partition('/')[2]
        public = self.reading.root / original
        public.parent.mkdir(parents=True, mode=0o755)
        public.parent.parent.chmod(0o755)
        (self.reading.root / target).rename(public)
        set_publications(self.reading, {issue: {**records[issue], 'target': original}})
        tag_move(self.reading, issue, original, target, public.read_bytes() + b'tagged')
        worker = self.service()
        run = worker.retirement.run

        def repair_then_retire(*args, **kwargs):
            self.assertEqual(repair_hash(self.reading, asset, apply=True)['status'], 'repaired')
            return run(*args, **kwargs)

        with patch.object(worker.retirement, 'run', side_effect=repair_then_retire):
            self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(self.files[0].exists() or self.private(asset).exists())
        self.assertEqual(self.retirement_receipt(asset)['reading']['sha256'],
                         self.reading.records()[issue]['sha256'])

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
            unlink = os.unlink

            def count(path, *args, **kwargs):
                unlinked.append(path)
                return unlink(path, *args, **kwargs)
            with patch('library.source_retirement.os.unlink', count):
                self.assertEqual(self.retirement.retire(asset)['bytes'], pending['sources'][0]['size'])
            self.assertEqual(unlinked.count(self.files[index].name), int(target == '_serialized'))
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
        unlink = os.unlink

        def lost_reply(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path == source.name:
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
        with patch('library.source_retirement.os.unlink', lost_reply):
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

    def duplicate_with_private_copy(self, *, volume=False):
        kept = self.publish(volume=volume)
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
        unlink = os.unlink

        def stop(path, *args, **kwargs):
            if path == self.files[1].name:
                raise RuntimeError('stop')
            return unlink(path, *args, **kwargs)
        with patch('library.source_retirement.os.unlink', stop), self.assertRaisesRegex(RuntimeError, 'stop'):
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
            set_publications(self.reading, {issue: own, f'{other}:{other}': {
                **own, 'asset': other, 'target': 'adult/Sample Saga/Sample Saga c002.cbz', 'pending': pending}})
            self.assertEqual(self.refusal(other), 'duplicate_published')
        set_publications(self.reading, records)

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

    def test_a_series_rule_excludes_files_and_the_source_step_deletes_them(self):
        from library.intake import receive_external
        from library.stage_model import Task
        from tests.test_series_blocks import configure

        published = self.publish(0)
        before = self.public(published).read_bytes()
        held, classified = self.assets[1:]
        copies = {held: [self.library / self.admit(held)['target'] / 'book.cbz']}
        self.admit(classified)
        self.approve(row(classified, chapter='3'))
        admission = self.admit(classified)
        copies[classified] = [self.library / admission['target'] / 'book.cbz',
                              self.library / '.recovery' / admission['id'] / 'book.cbz']
        self.assertTrue(all(path.exists() for paths in copies.values() for path in paths))
        configure(self, self.base, 'schema: 1\nrules:\n  - id: rule-1\n    sources: [BD_X18]\n    names: [File]\n')
        now = datetime.now(timezone.utc)

        def commit(prepared):
            self.catalog.backend().commit(prepared.change, expected_revision=prepared.revision,
                                          conflict=prepared.conflict)
        # A new file is excluded at intake.
        source = self.archive / 'BD_X18' / '4_file.cbz'
        source.write_bytes(self.files[0].read_bytes())
        with zipfile.ZipFile(source, 'a') as book:
            book.comment = b'4'
        source.chmod(0o644)
        arrived = hashlib.sha256(source.read_bytes()).hexdigest()
        oid, origin = receipt_origin({
            'peer': SCOPES['BD_X18'][0], 'topic': None, 'message': 4, 'path': 'BD_X18/4_file.cbz',
            'original_name': 'file.cbz', 'size': source.stat().st_size, 'sha256': arrived,
            'completion_proof': 'native', 'completion_ref': 'receipts/4.json'}, 'BD_X18')
        self.save(lambda state: state['origins'].update({oid: origin}))
        commit(receive_external(self.catalog, oid, at=now, successors=[]))
        # A held file is excluded by its metadata task, and a classified file before its first publication.
        current = self.catalog.working_set('identify', {'assets': [held]}, media=False)
        task, = BusinessStages.obligations(current, held, now=now)
        business = BusinessStages(self.catalog, self.reception, self.library, MagicMock())
        commit(business.execute(Task(task.key, 'metadata', held, task.input_revision, task.method, None,
                                     now.isoformat()), now=now).prepared)
        self.assertEqual(self.service(sources=False).step(), 'done')
        blocked = {arrived: source, held: self.files[1], classified: self.files[2]}
        for asset, path in blocked.items():
            self.assertEqual(self.record(asset)['operator_block']['rule'], 'rule-1')
            self.assertTrue(path.exists())

        worker = self.service()
        self.assertEqual([worker.retire_step() for _ in range(5)], ['done'] * 4 + ['idle'])
        for asset, path in blocked.items():
            with self.subTest(asset=list(blocked).index(asset)):
                self.assertFalse(any(item.exists() for item in (path, *copies.get(asset, []))))
                self.assertEqual(self.availability(asset), ['retired'])
                receipt = self.record(asset)['source_retirement']
                self.assertEqual([item['reason'] for item in receipt['sources']], ['operator_block'])
                self.assertEqual({item['path'] for item in receipt.get('private', [])},
                                 {str(item.relative_to(self.library)) for item in copies.get(asset, [])})
        # The rule does not change the published file.
        self.assertNotIn('operator_block', self.record(published))
        self.assertEqual(self.public(published).read_bytes(), before)

    def exclude_title(self, asset):
        from library import operator_names, series_blocks
        from library.stage_model import Task
        from tests.test_series_blocks import configure

        path = configure(self, self.base, 'schema: 1\nrules: [{id: title, titles: [file]}]')
        before = self.catalog.revision
        report = operator_names.preview_series_blocks(self.catalog, path)
        item, = report['rules']['title']['would_delete']['files']
        self.assertEqual(self.catalog.revision, before)
        self.assertEqual(item['asset'], asset)
        series_blocks.refresh()
        now = datetime.now(timezone.utc)
        state = self.catalog.backend().discovery_set(asset)
        task, = BusinessStages.obligations(state, asset, now=now)
        business = BusinessStages(self.catalog, self.reception, self.library, MagicMock())
        result = business.execute(Task(task.key, 'metadata', asset, task.input_revision, task.method, None,
                                       now.isoformat()), now=now).prepared
        self.catalog.backend().commit(result.change, expected_revision=result.revision, conflict=result.conflict)
        self.assertTrue(self.record(asset)['operator_block']['published'])
        return self.reading.root / item['path']

    @patch.dict(os.environ, {source_retirement.SETTING: 'adult'})
    def test_title_resumes_after_public_deletion(self):
        asset = self.publish()
        records = self.reading.records()
        private = self.library / self.record(asset)['admission']['target'] / 'book.cbz'
        public = self.exclude_title(asset)
        with patch.dict(os.environ, {source_retirement.SETTING: 'off'}):
            self.assertEqual(self.refusal(asset), source_retirement.SETTING_OFF)
        public.write_bytes(b'edited')
        unlink = os.unlink

        def interrupt(name, **kwargs):
            if name == 'book.cbz':
                raise RuntimeError('stop')
            unlink(name, **kwargs)

        with patch('library.source_retirement.os.unlink', interrupt), self.assertRaisesRegex(RuntimeError, 'stop'):
            self.retirement.retire(asset)
        self.assertFalse(public.exists())
        self.assertTrue(private.exists() and self.files[0].exists())
        worker = self.service()
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(private.exists() or self.files[0].exists())
        self.assertEqual(self.reading.records(), records)
        self.assertEqual(worker.retire_step(), 'idle')

    @patch.dict(os.environ, {source_retirement.SETTING: 'adult'})
    def test_title_holds_when_public_file_survives(self):
        from library import operator_names

        asset = self.publish()
        self.assertEqual(self.service().retire_step(), 'done')
        public = self.exclude_title(asset)
        with patch.object(SourceRetirement, '_serialized', side_effect=SourceHeld('inputs_changed')):
            self.assertEqual(self.refusal(asset), 'inputs_changed')
        again = operator_names.preview_series_blocks(self.catalog, self.base / "blocks.yaml")
        self.assertNotIn('would_delete', again['rules']['title'])
        self.assertTrue(public.exists())
        self.retirement.retire(asset)
        self.assertFalse(public.exists())

    @patch.dict(os.environ, {source_retirement.SETTING: 'adult'})
    def test_title_after_source_retirement_and_relocation(self):
        from reading_relocation_fixture import tag_move

        asset = self.publish(volume=True)
        self.assertEqual(self.service().retire_step(), 'done')
        self.assertEqual(self.availability(asset), ['retired'])
        records = self.reading.records()
        issue, = records
        target = records[issue]['target']
        original = 'bd/' + target.partition('/')[2]
        public = self.reading.root / original
        public.parent.mkdir(parents=True, mode=0o755)
        public.parent.parent.chmod(0o755)
        (self.reading.root / target).rename(public)
        set_publications(self.reading, {issue: {**records[issue], 'target': original}})
        tag_move(self.reading, issue, original, target, public.read_bytes() + b'tagged')
        self.assertEqual(self.exclude_title(asset), self.reading.root / target)
        self.assertEqual(self.service().retire_step(), 'done')
        self.assertFalse((self.reading.root / target).exists())

    def test_a_blocked_asset_with_a_reading_receipt_keeps_every_file(self):
        asset = self.assets[0]
        self.admit(asset)
        self.publish()
        worker = self.service()
        with patch.object(SourceRetirement, 'retire', side_effect=WorkWait('later', reason='nas_unavailable')):
            self.assertEqual(worker.retire_step(), 'defer')
        self.block(asset)
        files = {path: path.read_bytes() for path in self.base.rglob('*.cbz')}
        self.assertEqual(len([path for path in files if self.library in path.parents]), 1)
        records = self.reading.records()
        (issue, own), = records.items()
        for pending in (True, False):
            set_publications(self.reading, {issue: {**own, 'pending': pending}})
            self.assertEqual(self.refusal(asset), 'blocked_but_published')
        self.assertEqual(retire_sources(self.catalog, self.library)['refused'], {'blocked_but_published': [asset]})
        worker.retirement_full_at = 0
        self.assertEqual(worker.retire_step(), 'blocked')
        self.assertEqual(self.queue(asset)[1:3], ('blocked_but_published', 'operator_block'))
        self.assertEqual({path: path.read_bytes() for path in self.base.rglob('*.cbz')}, files)
        self.assertNotIn('source_retirement', self.record(asset))

    def test_a_receipt_after_the_intent_keeps_a_blocked_asset(self):
        asset = self.assets[1]
        private = self.library / self.admit(asset)['target'] / 'book.cbz'
        self.block(asset)
        self.reading.private.mkdir(mode=0o700, exist_ok=True)
        intend = SourceRetirement._intend

        def then_reserve(retirement, key, plan):
            intent = intend(retirement, key, plan)
            set_publications(self.reading, {f'{asset}:{asset}': {
                'asset': asset, 'sha256': asset, 'target': 'adult/Sample Saga/Sample Saga c002.cbz',
                'previous': '', 'pending': True}})
            return intent
        with patch.object(SourceRetirement, '_intend', autospec=True, side_effect=then_reserve):
            self.assertEqual(self.refusal(asset), 'blocked_but_published')
        self.assertTrue(private.exists() and self.files[1].exists())
        self.assertNotIn('source_retirement', self.record(asset))

    def test_a_directory_replaced_by_a_link_deletes_nothing(self):
        asset = self.retired_private()
        source, content = self.files[0], self.files[0].read_bytes()
        away = self.base / 'away'

        def swap():
            if not away.exists():
                source.parent.rename(away)
                source.parent.symlink_to(away)
        with patch('library.source_retirement.check_effect', side_effect=swap):
            with self.assertRaises(LibraryError):
                self.retirement.retire(asset)
        self.assertEqual((away / source.name).read_bytes(), content)

    def test_the_last_check_sees_a_public_file_changed_by_the_reader(self):
        asset = self.retired_private()
        with patch('library.source_retirement.check_effect',
                   side_effect=lambda: self.public(asset).write_bytes(b'edited')):
            self.assertEqual(self.refusal(asset), 'reading_changed')
        self.assertTrue(self.files[0].exists())
        self.assertNotIn('source_retirement', self.record(asset))

    def test_the_directory_is_synced_before_each_receipt(self):
        from library.primitives import sync_dir

        asset = self.retired_private()
        with patch.object(SourceRetirement, '_settle', side_effect=RuntimeError('stop')), \
                self.assertRaisesRegex(RuntimeError, 'stop'):
            self.retirement.retire(asset)
        self.public(asset).write_bytes(b'edited later')
        synced = []

        def record(path):
            synced.append((path, self.availability(asset)))
            sync_dir(path)
        with patch('library.source_retirement.sync_dir', side_effect=record):
            self.retirement.retire(asset)
        self.assertEqual(synced, [(self.files[0].parent, ['retiring'])])
        self.assertEqual(self.availability(asset), ['retired'])

    def test_the_same_bytes_do_not_restore_a_retired_asset(self):
        asset = self.retired_private()
        content = self.files[0].read_bytes()
        self.retirement.retire(asset)
        again = self.archive / 'BD_X18/8_file.cbz'
        again.write_bytes(content)
        channel, topic = SCOPES['BD_X18']
        oid, origin = receipt_origin({
            'peer': channel, 'topic': topic, 'message': 8, 'path': 'BD_X18/8_file.cbz', 'original_name': 'file.cbz',
            'size': again.stat().st_size, 'sha256': asset, 'completion_proof': 'native',
            'completion_ref': 'receipts/8.json'}, 'BD_X18')

        def link(state):
            state['origins'][oid] = {**origin, 'availability': 'validated', 'sha256': asset}
            state['assets'][asset]['origins'].append(oid)
        self.save(link)
        admission = self.record(asset)['admission']
        reading, = self.reading.records().values()
        retirement = ReadingRetirement(self.catalog, self.reception, self.library, self.reading)

        def run(action):
            return retirement.run(asset, admission['operation'], admission['manifest']['book.cbz'], action=action,
                                  published_sha=reading['sha256'])['status']
        for action in ('restore', 'rebuild-check'):
            with self.assertRaisesRegex(LibraryError, 'source was deleted'):
                run(action)
        for action in ('reclaim', 'reclaim-preview', 'retire-and-reclaim'):
            self.assertEqual(run(action), 'reclaimed')
        self.assertFalse((self.library / admission['target'] / 'book.cbz').exists())

    def test_work_claimed_after_the_intent_never_opens_the_source(self):
        from library.stage_model import METHODS
        from library.stage_runtime import StageRuntime

        published = self.retired_private()
        other = self.assets[1]
        self.approve(double(other, published))
        blocked = self.assets[2]
        self.block(blocked)
        for asset in self.assets:
            with patch.object(SourceRetirement, '_serialized', side_effect=RuntimeError('stop')), \
                    self.assertRaisesRegex(RuntimeError, 'stop'):
                self.retirement.retire(asset)
            self.assertEqual(self.availability(asset), ['retiring'])
        runtime = StageRuntime(self.catalog.directory.parent, self.reception, self.base / 'collector',
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        self.assertEqual(runtime.business.catalog.directory, self.catalog.directory)
        now = datetime.now(timezone.utc)
        reading = self.service(sources=False)
        opened = AssertionError('source opened')
        before = {path: path.read_bytes() for path in self.base.rglob('*.cbz')}
        with patch.object(runtime, 'queue_gate', return_value=''), \
                patch('library.origins.archive_source_stamp', side_effect=opened) as stamp, \
                patch('library.origins.verify_source_identity', side_effect=opened) as verify:
            for asset in self.assets:
                for stage in ('metadata', 'copies', 'reading'):
                    with self.subTest(stage=stage, asset=self.assets.index(asset)):
                        reads = stage == 'reading'
                        work = reading.work if reads else self.work
                        with self.catalog.backend()._database.connection(write=True) as db:
                            db.execute('DELETE FROM work_items WHERE stage=%s', (stage,))
                        work.add(stage, asset, input_rev='late', method=reading.method if reads else METHODS[stage],
                                 now=now)
                        actor = reading.actor if reads else runtime.actor(stage)
                        self.assertEqual(actor.step(now=datetime.now(timezone.utc)), 'done')
            self.assertEqual((stamp.call_count, verify.call_count), (0, 0))
        self.assertEqual({path: path.read_bytes() for path in self.base.rglob('*.cbz')}, before)
        for asset in self.assets:
            self.assertEqual(self.retirement.retire(asset)['kept'], 0)

    def retirement_receipt(self, asset):
        from library.reading_retirement import receipt_for

        return receipt_for(self.library, self.record(asset)['admission'])

    def private(self, asset):
        return self.library / self.record(asset)['admission']['target'] / 'book.cbz'

    def test_an_eligible_source_replaces_the_rebuild_with_the_public_copy(self):
        from collections import Counter
        from library.reader_inputs import sha256

        asset = self.publish()
        source, public = self.files[0], self.public(asset)
        self.assertNotEqual(sha256(public), sha256(self.private(asset)))
        hashed = Counter()

        def count(path):
            hashed[path] += 1
            return sha256(path)
        with patch.object(ReadingRetirement, '_reconstruct', side_effect=AssertionError('rebuilt')), \
                patch('library.source_retirement.sha256', count), patch('library.reader_inputs.sha256', count), \
                patch('library.reading_retirement.sha256', count):
            self.assertEqual(self.service().retire_step(), 'done')
        self.assertFalse(source.exists() or self.private(asset).exists())
        self.assertEqual((hashed[source], hashed[public]), (1, 1))
        receipt = self.retirement_receipt(asset)
        self.assertEqual((receipt['schema'], receipt['proof_method']), (2, 'published_copy'))

    def test_the_rebuild_stays_without_the_setting_or_an_eligible_source(self):
        first, second = self.publish(0), self.publish(1)
        rebuild = ReadingRetirement._reconstruct
        with patch.object(ReadingRetirement, '_reconstruct', autospec=True, side_effect=rebuild) as rebuilt:
            self.assertEqual(self.service(sources=False).retire_step(), 'done')
            self.assertEqual(rebuilt.call_count, 1)
            done, waiting = (first, second) if not self.private(first).exists() else (second, first)
            self.assertNotIn('proof_method', self.retirement_receipt(done))
            oid, = self.record(waiting)['origins']
            self.save(lambda state: state['assets'][self.assets[2]]['origins'].append(oid))  # A shared file.
            with self.catalog.backend()._database.connection(write=True) as db:
                db.execute("DELETE FROM work_items WHERE stage='reading-retire' AND item=%s", (done,))
            self.save(lambda state: state['origins'][self.record(done)['origins'][0]].update(availability='rejected'))
            worker = self.service()
            for _ in range(3):
                worker.retire_step()
            self.assertEqual(self.queue(waiting)[:2], ('blocked', 'source_shared'))
            self.assertEqual(rebuilt.call_count, 2)
        self.assertNotIn('proof_method', self.retirement_receipt(waiting))
        self.assertTrue(all(path.exists() for path in self.files))

    def test_a_changed_or_missing_public_copy_keeps_the_private_copy(self):
        asset = self.publish()
        public, content = self.public(asset), self.public(asset).read_bytes()
        admission = self.record(asset)['admission']
        retirement = ReadingRetirement(self.catalog, self.reception, self.library, self.reading)
        published = hashlib.sha256(content).hexdigest()

        def run():
            return retirement.run(asset, admission['operation'], admission['manifest']['book.cbz'],
                                  action='retire-and-reclaim', published_sha=published, sources=self.retirement)
        public.write_bytes(content + b'x')
        with self.assertRaises(SourceHeld) as caught:
            run()
        self.assertEqual(caught.exception.hold, 'reading_changed')
        public.unlink()
        with self.assertRaises(SourceHeld) as caught:
            run()
        self.assertEqual(caught.exception.hold, 'reading_missing')
        public.write_bytes(content)
        public.chmod(0o644)
        reclaim = ReadingRetirement._reclaim

        def then_edit(*args, **kwargs):
            public.write_bytes(b'edited')
            return reclaim(*args, **kwargs)
        # A change after the hash stops the last step. The retained private CBZ stays.
        with patch.object(ReadingRetirement, '_reclaim', side_effect=then_edit), \
                self.assertRaisesRegex(LibraryError, 'changed during retirement'):
            run()
        retained = self.library / '.recovery/reading-retirement' / admission['operation'] / 'book.cbz'
        self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), admission['manifest']['book.cbz'])
        self.assertTrue(self.files[0].exists())
        public.write_bytes(content)
        with patch.object(ReadingRetirement, '_reconstruct', side_effect=AssertionError('rebuilt')):
            self.assertEqual(run()['status'], 'reclaimed')
        self.assertFalse(retained.exists())

    def test_a_stop_between_the_private_and_source_deletions_resumes(self):
        asset = self.publish()
        admission = self.record(asset)['admission']
        published = next(iter(self.reading.records().values()))['sha256']
        with patch.object(SourceRetirement, 'retire', side_effect=WorkWait('stop', reason='nas_unavailable')):
            self.assertEqual(self.service().retire_step(), 'defer')
        self.assertEqual((self.private(asset).exists(), self.files[0].exists()), (False, True))
        manual = ReadingRetirement(self.catalog, self.reception, self.library, self.reading)

        def run(action):
            return manual.run(asset, admission['operation'], admission['manifest']['book.cbz'], action=action,
                              published_sha=published)['status']
        # The receipt still permits a rebuild while the source is present.
        self.assertEqual(run('rebuild-check'), 'rebuilt_and_verified')
        with self.catalog.backend()._database.connection(write=True) as db:
            db.execute("UPDATE work_items SET next_at=now() WHERE stage='reading-retire'")
        self.assertEqual(self.service().retire_step(), 'done')
        self.assertFalse(self.files[0].exists())
        for action in ('rebuild-check', 'restore'):
            with self.assertRaisesRegex(LibraryError, 'source was deleted'):
                run(action)

    def test_a_private_copy_can_return_while_its_source_is_present(self):
        asset = self.publish()
        admission = self.record(asset)['admission']
        published = next(iter(self.reading.records().values()))['sha256']
        manual = ReadingRetirement(self.catalog, self.reception, self.library, self.reading)
        arguments = (asset, admission['operation'], admission['manifest']['book.cbz'])
        manual.run(*arguments, action='retire-and-reclaim', published_sha=published, sources=self.retirement)
        self.assertEqual(manual.run(*arguments, action='restore', published_sha=published)['status'], 'restored')
        self.assertEqual(hashlib.sha256(self.private(asset).read_bytes()).hexdigest(), arguments[2])

    def test_an_origin_that_joins_after_the_intent_stops_the_deletion(self):
        asset = self.retired_private()
        intend = SourceRetirement._intend

        def then_join(retirement, key, plan):
            intent = intend(retirement, key, plan)

            def join(state):
                state['origins']['f' * 64] = {
                    'source': 'https://example.invalid/item', 'path': 'package/file.cbz', 'pid': 1, 'fid': 1,
                    'size': 1, 'sha256': asset, 'availability': 'validated'}
                state['assets'][asset]['origins'].append('f' * 64)
            self.save(join)
            return intent
        with patch.object(SourceRetirement, '_intend', autospec=True, side_effect=then_join):
            self.assertEqual(self.refusal(asset), 'inputs_changed')
        self.assertTrue(self.files[0].exists())
        self.assertEqual(self.availability(asset), ['validated', 'validated'])

    def test_a_held_asset_returns_only_when_no_other_work_is_left(self):
        asset = self.retired_private()
        oid, = self.record(asset)['origins']
        now = datetime.now(timezone.utc)
        worker = self.service()
        for stage, item in (('intake', 'external-' + oid), ('reading', asset)):
            with self.subTest(stage), self.catalog.backend()._database.connection(write=True) as db:
                db.execute('DELETE FROM work_items WHERE stage=ANY(%s)', ([stage, 'reading-retire'],))
            self.work.add(stage, item, input_rev='r', method='m', now=now)
            with self.catalog.backend()._database.connection(write=True) as db:
                db.execute("UPDATE work_items SET state='blocked', wait_reason='conflict_wait' "
                           'WHERE (stage,item)=(%s,%s)', (stage, item))
            worker.retirement_full_at = 0
            self.assertEqual(worker.retire_step(), 'blocked')
            self.assertEqual(self.queue(asset)[:2], ('blocked', 'source_work_pending'))
            for _ in range(2):
                worker.retirement_full_at = 0
                self.assertEqual(worker.retire_step(), 'idle')
            with self.catalog.backend()._database.connection(write=True) as db:
                db.execute("UPDATE work_items SET state='done', wait_reason='' WHERE (stage,item)=(%s,%s)",
                           (stage, item))
        worker.retirement_full_at = 0
        self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(self.files[0].exists())

    def test_late_intake_of_a_retired_origin_ends_without_file_access(self):
        from library.stage_model import METHODS
        from library.stage_runtime import StageRuntime

        asset = self.retired_private()
        oid, = self.record(asset)['origins']
        runtime = StageRuntime(self.catalog.directory.parent, self.reception, self.base / 'collector',
                               providers=MagicMock(), client=None, browser=None, isolated=True)

        def intake():
            with self.catalog.backend()._database.connection(write=True) as db:
                db.execute("DELETE FROM work_items WHERE stage='intake'")
            self.work.add('intake', 'external-' + oid, input_rev='late', method=METHODS['intake'],
                          now=datetime.now(timezone.utc))
            with patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'intake,metadata,copies'}), \
                    patch.object(runtime, 'queue_gate', return_value=''), \
                    patch('library.origins.external_source_path', side_effect=AssertionError('file access')):
                return runtime.actor('intake').step(now=datetime.now(timezone.utc))
        with patch.object(SourceRetirement, '_serialized', side_effect=RuntimeError('stop')), \
                self.assertRaisesRegex(RuntimeError, 'stop'):
            self.retirement.retire(asset)
        self.assertEqual((self.availability(asset), intake()), (['retiring'], 'done'))
        with self.catalog.backend()._database.connection(write=True) as db:
            db.execute("DELETE FROM work_items WHERE stage='intake'")
        self.retirement.retire(asset)
        self.assertEqual((self.availability(asset), intake()), (['retired'], 'done'))

    def test_the_newest_admission_retires_first_and_the_journal_is_read_once(self):
        from library import reading_journal

        first, second = self.publish(0), self.publish(1)
        worker = self.service()
        now = datetime.now(timezone.utc)
        # The earlier publication has the older queue time.
        for age, asset in ((2, first), (1, second)):
            worker.retirement_work.add('reading-retire', asset, input_rev=self.record(asset)['admission']['operation'],
                                       method='old', now=now - timedelta(hours=age))
        with patch('library.reading_journal.read', side_effect=reading_journal.read) as parsed:
            self.assertEqual(worker.retire_step(), 'done')
            self.assertEqual((self.files[0].exists(), self.files[1].exists()), (True, False))
            self.assertEqual(worker.retire_step(), 'done')
        self.assertFalse(self.files[0].exists())
        self.assertEqual(parsed.call_count, 1)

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
        listed = self.base / 'lot.txt'
        listed.write_text(first + '\n')
        for options in ({}, {'limit': 1}, {'assets': listed, 'limit': 1}, {'assets': listed, 'quick': True}):
            with self.assertRaises(LibraryError):
                retire_sources(self.catalog, self.library, apply_changes=True, **options)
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

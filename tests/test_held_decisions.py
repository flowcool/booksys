from datetime import datetime, timezone
import os
import unittest
from unittest.mock import Mock, patch

from library import operator_names, reading
from library.reading_continuous import ReadingContinuous
from library.work_items import WorkHeld
from library.business_stages import BusinessStages
from library.primitives import empty
from library.telegram_paths import ADULT_SCOPES
from tests.test_operator_names import add


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class HeldReadingPipeline(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        from library.admission import AdmissionPublisher
        from library.work_actor import WorkActor
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = reading.Path(directory.name)
        self.catalog, self.reception, self.source, self.key = setup_library(self.root, self)
        self.library = self.root / 'library'
        self.reading = self.root / 'reading'
        self.reading.mkdir(mode=0o755)
        self.publisher = reading.ReadingPublisher(self.reading, self.catalog.directory, check_mount=lambda: None)
        self.admission = AdmissionPublisher(self.catalog, self.reception, self.library, isolated=True)
        self.now = datetime.now(timezone.utc)
        self.worker = ReadingContinuous(self.catalog, self.library, self.publisher, self.now, backfill=True)
        self.addCleanup(self.worker.close)
        self.stages = BusinessStages(self.catalog, self.reception, self.library, Mock(), isolated=True)
        self.copies = WorkActor(self.catalog.backend(), self.worker.work, 'copies', self.execute)
        settings = patch.dict(os.environ, {'BOOKSYS_BDNEX_INTAKE': '0', 'BOOKSYS_WORK_STAGES': 'metadata,copies'})
        settings.start()
        self.addCleanup(settings.stop)

    def execute(self, task, now):
        return self.stages.execute(task, now=now)

    def record(self, work, **proof):
        state = self.catalog.working_set('identify', {'assets': [self.key]})
        state['assets'][self.key]['work_result'] = {'status': 'identified', 'work': work, **proof}
        self.catalog.save(state, expected=state['revision'])

    def run_reading(self):
        self.worker.discover_changed(self.now, self.publisher.records())
        return self.worker.actor.step(now=self.now)

    def assert_published(self, root):
        row, = self.publisher.records().values()
        self.assertEqual(row['asset'], self.key)
        self.assertFalse(row['pending'])
        self.assertEqual(reading.Path(row['target']).parts[0], root)
        self.assertTrue((self.reading / row['target']).is_file())
        self.assertEqual(self.worker.work.counts('reading'), {'reading': {'done': 1}})

    def test_shelf_renews_a_committed_unknown_family_admission(self):
        work = {'family': None, 'series': 'Example Series', 'number': '1'}
        self.record(work)
        old = self.admission.publish_asset(self.key)
        with patch.object(self.worker, 'method', 'reading-copy-v5:' + self.now.isoformat()):
            self.assertEqual(self.run_reading(), 'blocked')
        self.record(work, field_conflicts={'adult': True})
        self.assertEqual(self.run_reading(), 'defer')
        self.assertEqual(self.copies.step(now=self.now), 'done')
        self.assertEqual(self.run_reading(), 'done')
        self.assert_published('adult')
        new = self.catalog.backend().get('assets', self.key)['admission']
        self.assertNotEqual(new['operation'], old['id'])
        self.assertNotEqual(new['signature'], old['signature'])

    def test_explicit_source_chapter_publishes_after_metadata_and_copies(self):
        from library.stage_tasks import StageTasks
        from library.work_actor import WorkActor

        scope = ADULT_SCOPES[0]
        state = self.catalog.working_set('identify', {'assets': [self.key]})
        asset = state['assets'][self.key]
        fixture = empty()
        add(fixture, 1, scope=scope, digest=self.key, size=self.source.stat().st_size, label='Example Chapter 14.cbz')
        origin, = fixture['origins'].values()
        archive = self.root / 'archive'
        target = archive / origin['path'].split('/', 1)[1]
        target.parent.mkdir(parents=True)
        target.write_bytes(self.source.read_bytes())
        state['origins'].update(fixture['origins'])
        asset['origins'] = list(fixture['origins'])
        self.catalog.save(state, expected=state['revision'])
        store = self.catalog.backend()
        metadata = WorkActor(store, self.worker.work, 'metadata', self.execute)
        with patch.dict(os.environ, {'BOOKSYS_OPERATOR_NAME_SOURCES': scope}), patch('library.origins.ARCHIVE_ROOT', archive):
            job = BusinessStages.obligations(state, self.key, now=self.now)[0]
            self.worker.work.add('metadata', self.key, input_rev='operator-review', method=job.method,
                                 blocked='operator_name_required', now=self.now)
            self.stages.discover(StageTasks(store), keys=[self.key], now=self.now)
            self.assertEqual(metadata.step(now=self.now), 'done')
            self.assertEqual(self.copies.step(now=self.now), 'done')
            self.assertEqual(self.run_reading(), 'done')
        self.assert_published(reading.HENTAI_ROOT)

    def test_concordant_standalone_publishes(self):
        title = 'Example Standalone'
        self.record({'family': 'BD', 'title': title}, concordant_candidates=[
            {'source': source, 'title': title, 'unnumbered': True} for source in ('bnf', 'openlibrary')])
        self.admission.publish_asset(self.key)
        self.assertEqual(self.run_reading(), 'done')
        self.assert_published('bd')
        self.assertIn('_oneshots', next(iter(self.publisher.records().values()))['target'])

    def test_confirmed_destination_keeps_the_second_copy_private(self):
        from dataclasses import replace

        self.record({'family': 'BD', 'series': 'Example Series', 'number': '1'})
        admission = self.admission.publish_asset(self.key)
        private = self.library / admission['target'] / 'book.cbz'
        candidate = reading.Candidate('b' * 64, admission['manifest']['book.cbz'], private,
                                      'BD', 'Example Series', '1', '')
        self.publisher.publish(replace(candidate, issue='legacy', name=candidate.naming()), None)
        before = self.publisher.records()
        published = self.reading / next(iter(before.values()))['target']
        content = published.read_bytes()
        self.assertEqual(self.run_reading(), 'done')
        self.assertEqual(self.worker.work.counts('reading'), {'reading': {'done': 1}})
        self.assertEqual(self.publisher.records(), before)
        self.assertEqual(published.read_bytes(), content)
        self.assertTrue(private.is_file())

    def test_certain_identity_without_cover_comparison_reaches_bdnex(self):
        url = 'https://www.bedetheque.com/BD-Example-Tome-1-First-12345.html'
        row = {'source': 'bedetheque', 'url': url, 'edition_ref': '12345', 'series': 'Example Series', 'number': '1'}
        cover = {'result': 'exempt', 'basis': 'cov', 'album_id': '12345', 'asset_sha256': self.key}
        for album, reserved in (('999', 0), ('12345', 1)):
            with self.subTest(album=album), patch.dict(os.environ, {'BOOKSYS_BDNEX_INTAKE': '1'}):
                self.record({'family': 'BD', 'series': 'Example Series', 'number': '1'}, provenance=[row],
                            concordant_candidates=[row], evidence={'cover_confirmation': {**cover, 'album_id': album}})
                self.admission.publish_asset(self.key)
                self.assertEqual(self.run_reading(), 'blocked')
                self.assertEqual(len(self.publisher.records()), reserved)
                # A free destination is not proof that a rejected cover has been corrected.
                self.worker.discover(self.now, self.publisher.records(), priority=[self.key], full=False)
                self.assertEqual(self.worker.work.counts('reading'), {'reading': {'blocked': 1}})
        row, = self.publisher.records().values()
        self.assertTrue(row['pending'])
        private, = (self.reading / reading.INTAKE_PREFIX / self.key).iterdir()
        self.assertTrue(private.name.startswith('bd-12345--'))

    def test_confirmed_integral_publishes(self):
        self.record({'family': 'BD', 'series': 'Example Series', 'integral': True}, concordant_candidates=[
            {'source': 'bedetheque', 'url': 'https://www.bedetheque.com/BD-Example-INT-12345.html',
             'series': 'Example Series', 'integral': True}])
        self.admission.publish_asset(self.key)
        self.assertEqual(self.run_reading(), 'done')
        self.assert_published('bd')


class HeldDecisions(unittest.TestCase):
    def test_shelf(self):
        store = Mock()
        fields = {'series': 'Example', 'publisher': 'Press', 'number': '2'}
        store.get_many.return_value = {'peer': {'work_result': {'work': {**fields, 'family': 'Manga'}}}}
        records = {reading.issue_key('Manga', 'Example', '1', False):
                   {'asset': 'peer', 'pending': False, 'target': 'manga/Example/v01.cbz'}}
        asset = {'work_result': {'status': 'identified', 'work': fields}}
        self.assertEqual(reading.confirmed_family(store, asset, records), 'Manga')
        fields['publisher'] = 'Another'
        self.assertFalse(reading.confirmed_family(store, asset, records))
        fields['adult'] = True
        self.assertEqual(reading.confirmed_family(store, asset, records), 'BD_X18')

    def test_name(self):
        self.assertEqual(operator_names.numbered_label('Sample_Title_Chapitre_053.pdf'), ('Sample Title', '53'))
        self.assertIsNone(operator_names.numbered_label('Example_53.pdf'))
        self.assertIsNone(operator_names.numbered_label('Example_Ch_2-3.pdf'))

    def test_chapter_discovery(self):
        state = empty()
        scope = ADULT_SCOPES[0]
        key = add(state, 1, scope=scope, label='Sample Chapter 14.pdf')
        now = datetime.now(timezone.utc)
        with patch.dict(os.environ, {'BOOKSYS_OPERATOR_NAME_SOURCES': scope}):
            job, = BusinessStages.obligations(state, key, now=now)
            self.assertTrue(job.input_revision.startswith('source-chapter:'))
            asset = state['assets'][key]
            asset['work_result'] = operator_names.source_chapter(state, key)
            book = reading.describe_asset(Mock(), key, asset, allow_integrals=True, proofs={})
            self.assertTrue(book.naming().is_adult)
            self.assertEqual(book.naming().chapter, '14')
            self.assertFalse(any(job.stage == 'metadata' for job in BusinessStages.obligations(state, key, now=now)))

    def test_identity(self):
        rows = [{'source': source, 'title': 'Example', 'unnumbered': True} for source in ('bnf', 'openlibrary')]
        asset = {'work_result': {'status': 'identified', 'work': {'family': 'BD', 'title': 'Example'},
                                 'concordant_candidates': rows}}
        book = reading.describe_asset(Mock(), 'a', asset, allow_integrals=True,
                                      allow_catalogue_one_shots=True, proofs={})
        self.assertEqual(book.naming().kind, 'one-shot')
        rows[0]['number'] = '2'
        with self.assertRaises(WorkHeld):
            reading.describe_asset(Mock(), 'a', asset, allow_integrals=True,
                                   allow_catalogue_one_shots=True, proofs={})

    def test_conflict(self):
        book = reading.Candidate('a', '', reading.Path(), 'BD', 'Sample', '1', '')
        key = book.series_key + ':other'
        records = {key: {'asset': 'b', 'target': book.naming().target(), 'pending': False}}
        with self.assertRaises(reading.PrivateReadingCopy) as held:
            reading.ReadingPublisher.choose_target(book, records)
        worker = Mock()
        worker.publisher.journal.return_value = records, {}, {}
        worker.reading_scope.return_value = True, True
        worker.store.get.return_value = {}
        worker.check_scan_choice.return_value = 'publish', ''
        worker.publisher.publish.side_effect = held.exception
        task = Mock(entity='a', input_revision='version')
        with patch('library.reading_continuous.select_candidate', return_value=book), patch.dict(
                os.environ, {'BOOKSYS_BDNEX_INTAKE': '0'}):
            settled = ReadingContinuous.publish(worker, task, datetime.now(timezone.utc))
        self.assertEqual(settled.outcome, 'done')
        worker.publisher.replace.assert_not_called()
        self.assertEqual(records[key]['asset'], 'b')

    def test_conflicts_remain_held(self):
        book = reading.Candidate('a', '', reading.Path(), 'BD', 'Sample', '1', '')
        target = book.naming().target()
        for path, pending in ((target, True), (str(reading.Path(target).with_name('other.cbz')), False)):
            key = book.series_key + ':other' if pending else 'other'
            records = {key: {'asset': 'b', 'target': path, 'pending': pending}}
            with self.assertRaises(WorkHeld) as held:
                reading.ReadingPublisher.choose_target(book, records)
            self.assertNotIsInstance(held.exception, reading.PrivateReadingCopy)
        for target in (target, reading.INTAKE_PREFIX + 'b' * 64 + '/sample.cbz'):
            records = {book.issue_key: {'asset': 'b', 'target': target, 'pending': True}}
            with self.assertRaises(WorkHeld):
                reading.named_reservation(records, book, {}, {})
        publisher = Mock()
        old = {'asset': 'b', 'target': 'manga/Sample/other.cbz', 'pending': False}
        journal = reading.Journal({'other': old}, {}, {})
        publisher.journal.return_value = journal
        publisher.root = reading.Path('/example')
        publisher.state = reading.Path('/example')
        with patch('library.reading.lock'), self.assertRaises(WorkHeld) as held:
            reading.ReadingPublisher.replace(publisher, 'other', journal, book)
        self.assertNotIsInstance(held.exception, reading.PrivateReadingCopy)

    def test_integral(self):
        key = 'a' * 64
        row = {'source': 'bedetheque', 'url': 'https://www.bedetheque.com/BD-Example-INT-12345.html',
               'integral': True, 'series': 'Example'}
        result = {'status': 'identified', 'work': {'family': 'BD', 'series': 'Example', 'integral': True},
                  'concordant_candidates': [row]}
        asset = {'origins': ['o'], 'reader_selection': {'review': 'pages_differ'}, 'work_result': result}
        catalog = Mock()
        origin = {'availability': 'validated', 'sha256': key, 'path': 'Example.cbz'}
        catalog.backend().get_many.return_value = {'o': origin}
        book = reading.describe_asset(catalog, key, asset, allow_integrals=True, proofs={})
        self.assertTrue(book.scan_comparable)
        self.assertEqual(book.issue, '')
        origin['path'] = 'Example T02.cbz'
        with self.assertRaises(WorkHeld):
            reading.describe_asset(catalog, key, asset, allow_integrals=True, proofs={})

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

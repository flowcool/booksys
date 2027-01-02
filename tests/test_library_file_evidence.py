"""Upgrade to local evidence without losing retained page and barcode proof."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from library.file_evidence import printed_evidence
from library.file_pages import BARCODE_METHOD
from library.primitives import empty
from library.stage_runtime import StageRuntime
from library.work_items import WorkItems
from tests.postgres_fixture import create_catalog
from tests.test_operator_names import add


class LocalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.enterContext(patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'metadata,copies'}))

    def runtime(self, state):
        catalog = create_catalog(self, self.root / 'state', state)
        runtime = StageRuntime(self.root, self.root / 'downloads', self.root / 'collector',
                               providers=Mock(admission=None, events=[]), client=None, browser=None, isolated=True)
        return runtime, WorkItems(catalog.backend()._database)

    def test_upgrade_closes_waiting_evidence_and_unblocks_metadata(self):
        state = empty()
        keys = [add(state, n) for n in range(1, 19)]
        runtime, work = self.runtime(state)
        self.addCleanup(work.close)
        for key in keys:
            work.add('evidence', key, input_rev='old', method='paid', now=self.now)
            item = work.claim('evidence', 'old-worker', now=self.now)
            work.wait(item, 'provider_unavailable', self.now + timedelta(minutes=15), now=self.now)
            work.add('metadata', key, input_rev='old', method='metadata', now=self.now)
            meta = work.claim('metadata', 'old-worker', now=self.now, item=key)
            work.wait(meta, 'evidence_pending', self.now + timedelta(minutes=5), now=self.now)
        runtime.discover_business(now=self.now)
        self.assertEqual(work.counts('evidence'), {'evidence': {'superseded': 18}})
        with runtime.tasks.store._database.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_items WHERE stage='metadata' AND next_at<=%s",
                                        (self.now,)).fetchone()[0], 18)
        runtime.discover_business(now=self.now)
        self.assertEqual(work.counts('evidence'), {'evidence': {'superseded': 18}})

    def test_upgrade_checks_authority_before_closing_old_tasks(self):
        from library.primitives import LibraryError

        runtime, work = self.runtime(empty())
        self.addCleanup(work.close)
        work.add('evidence', 'old', input_rev='old', method='paid', now=self.now)
        with runtime.tasks.store._database.connection(write=True) as db:
            db.execute("UPDATE meta SET authority_id='other'")
        with self.assertRaisesRegex(LibraryError, 'Catalogue authority or schema mismatch'):
            runtime.discover_business(now=self.now)
        self.assertEqual(work.counts('evidence'), {'evidence': {'ready': 1}})

    def test_barcode_preserves_paid_readings(self):
        key = 'a' * 64
        previous = {'status': 'ok', 'asset': key, 'pages': [{'page': 1, 'text': 'Retained title'}]}
        barcode = {'method': BARCODE_METHOD, 'asset_sha256': key,
                   'codes': [{'page': 2, 'member': '02.jpg', 'isbn': '9781569319017'}]}
        result = printed_evidence(key, barcode, [], previous)
        self.assertEqual(result['pages'][0], previous['pages'][0])
        self.assertEqual(result['pages'][1]['text'], 'ISBN 9781569319017')

    def test_incomplete_retry_preserves_codes_and_yields_to_ordinary_metadata(self):
        state = empty()
        key = add(state, 1)
        hit = {'page': 2, 'member': '02.jpg', 'isbn': '9781569319017'}
        barcode = {'method': BARCODE_METHOD, 'asset_sha256': key,
                   'codes': [hit], 'incomplete': True,
                   'scanned_at': (self.now - timedelta(minutes=10)).isoformat()}
        state['assets'][key]['barcode'] = barcode
        runtime, work = self.runtime(state)
        self.addCleanup(work.close)
        runtime.discover_business(now=self.now)
        with (patch('library.origins.resolve_asset', return_value=self.root / 'fixture.cbz'),
              patch('library.decode.run', side_effect=OSError('decoder unavailable'))):
            self.assertEqual(runtime.actor('metadata').step(now=self.now), 'done')
        saved = runtime.catalog.backend().get('assets', key, media=False)
        self.assertEqual(saved['barcode']['codes'], [hit])
        self.assertTrue(saved['barcode']['incomplete'])
        state['assets'][key] = saved
        later = self.now + timedelta(days=1)
        self.assertIsNone(runtime.business._next_discovery(saved, key, self.now))
        tasks = runtime.business.obligations(state, key, now=later)
        metadata = [task for task in tasks if task.stage == 'metadata']
        self.assertEqual(len(metadata), 1)
        self.assertFalse(metadata[0].input_revision.startswith('barcode:'))

        # A fresh intake scan gets its own chance even for the same file.
        saved['barcode'] = {**barcode, 'scanned_at': later.isoformat()}
        fresh = runtime.business.obligations(state, key, now=later + timedelta(minutes=5))
        self.assertTrue(any(task.input_revision.startswith('barcode:') for task in fresh))

    def test_incomplete_barcode_retries_in_metadata_without_losing_paid_evidence(self):
        state = empty()
        key = add(state, 1)
        record = state['assets'][key]
        record['barcode'] = {'method': BARCODE_METHOD, 'asset_sha256': key,
                             'codes': [], 'incomplete': True,
                             'scanned_at': (self.now - timedelta(minutes=10)).isoformat()}
        record['printed'] = {'status': 'ok', 'asset': key,
                             'pages': [{'page': 1, 'text': 'Retained title'}]}
        record['file_evidence'] = {'readings': [{'page': 1}], 'calls': [{'status': 200}]}
        runtime, work = self.runtime(state)
        self.addCleanup(work.close)
        runtime.discover_business(now=self.now)
        new = {**record['barcode'], 'incomplete': False, 'scanned_at': self.now.isoformat(),
               'codes': [{'page': 2, 'member': '02.jpg', 'isbn': '9781569319017'}]}
        with (patch('library.origins.resolve_asset', return_value=self.root / 'fixture.cbz'),
              patch('library.readers.scan_barcodes', return_value=new) as scan):
            self.assertEqual(runtime.actor('metadata').step(now=self.now), 'done')
        scan.assert_called_once()
        saved = runtime.catalog.backend().get('assets', key, media=False)
        self.assertEqual(saved['barcode'], new)
        self.assertEqual(saved['file_evidence'], record['file_evidence'])
        self.assertEqual(saved['printed']['pages'][0], record['printed']['pages'][0])
        self.assertIn('9781569319017', saved['printed']['pages'][1]['text'])
        self.assertEqual(work.counts('evidence'), {})

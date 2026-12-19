"""Asset reads preserve stored records and use the typed child primary keys."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library.primitives import empty
from library.store import Store
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class AssetChildLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_asset_reads_preserve_legacy_records(self) -> None:
        missing, explicit_null, null_dates, populated = ('a' * 64, 'b' * 64, 'c' * 64, 'd' * 64)
        records = {key: {'sha256': key, 'size': 1, 'format': 'cbz', 'origins': []}
                   for key in (missing, explicit_null, null_dates, populated)}
        records[explicit_null]['stage_metadata'] = None
        records[null_dates]['stage_metadata'] = {'at': None, 'next_at': None, 'outcome': 'waiting'}
        records[populated]['stage_metadata'] = {
            'evidence': 'legacy-evidence', 'evaluation': 'legacy-evaluation',
            'outcome': 'done', 'method': 'legacy-method',
            'at': '2026-01-02T03:04:05+01:00', 'next_at': '2026-01-03T03:04:05+01:00',
            'legacy_extra': {'retained': True},
        }
        state = empty()
        state['assets'] = records
        store: Store = create_store(self, self.root, state)  # type: ignore[no-untyped-call]

        for asset, record in records.items():
            with self.subTest(asset=asset):
                self.assertEqual(store.get('assets', asset), record)
        self.assertEqual(store.get_many('assets', list(records)), records)
        self.assertEqual(store.working_set('identify', {'assets': list(records)})['assets'], records)
        self.assertEqual(store.scan('assets'), list(records.items()))
        self.assertEqual(store.page('assets')['items'],
                         [{'id': key, 'record': record} for key, record in records.items()])

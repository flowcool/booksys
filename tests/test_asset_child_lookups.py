"""Asset reads preserve stored records and use the typed child primary keys."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library.operational_fields import entity_columns
from library.primitives import LibraryError, empty
from library.store import Store
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class AssetChildLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_asset_reads_preserve_legacy_records_and_detect_child_mismatches(self) -> None:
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
        records[populated]['admission'] = {
            'operation': '1' * 32, 'status': 'classified', 'signature': '2' * 64,
            'target': 'classified/Album', 'manifest': {'book.cbz': '3' * 64, 'fiche.md': '4' * 64},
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

        with store._database.connection(write=True) as db:
            db.execute("UPDATE asset_metadata SET next_at=now() WHERE asset=%s", (null_dates,))
            db.execute("DELETE FROM asset_admission WHERE asset=%s", (populated,))
        with self.assertRaisesRegex(LibraryError, r'assets\.stage_metadata\.next_at'):
            store.get('assets', null_dates)
        with self.assertRaisesRegex(LibraryError, r'assets\.admission\.operation'):
            store.scan('assets', after=null_dates)

    def test_point_and_page_queries_search_both_child_primary_keys(self) -> None:
        store: Store = create_store(self, self.root, empty())  # type: ignore[no-untyped-call]
        with store._database.connection(write=True) as db:
            db.execute("""
                INSERT INTO assets (id, revision, payload)
                SELECT encode(sha256(int4send(n)), 'hex'), 1, '{}'
                FROM generate_series(1, 2048) AS seed(n)
            """)
            db.execute("INSERT INTO asset_metadata(asset, outcome) SELECT id, 'done' FROM assets")
            db.execute("INSERT INTO asset_admission(asset, status) SELECT id, 'classified' FROM assets")
            db.execute("ANALYZE assets, asset_metadata, asset_admission")

        projection = entity_columns('assets')
        with store._database.connection() as db:
            asset = db.execute("SELECT id FROM assets ORDER BY id LIMIT 1").fetchone()
            assert asset is not None
            for where, args in (
                ('id=%s', asset),
                ('id>%s ORDER BY id LIMIT %s', ('', 10)),
            ):
                with self.subTest(where=where):
                    plan = '\n'.join(row[0] for row in db.execute(
                        f'EXPLAIN (COSTS OFF) SELECT {projection} FROM assets WHERE {where}', args
                    ))
                    for table, count in (('asset_metadata', 6), ('asset_admission', 4)):
                        self.assertEqual(plan.count(f'Index Scan using {table}_pkey ')
                                         + plan.count(f'Index Only Scan using {table}_pkey '), count, plan)
                    self.assertEqual(plan.count('Index Cond: (asset ='), 10, plan)

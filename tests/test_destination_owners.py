"""A destination check reads its owners by key, not the whole library."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest

from library.conflicts import destination_owners
from library.operational_state import CopyOperations
from library.primitives import empty
from library.store import Change, Store
from tests.copy_fixture import admission, copy_operation
from tests.postgres_fixture import create_store

PLACED, ADMITTED, OTHER = 'a' * 64, 'b' * 64, 'c' * 64


class Recorder:
    """Keep each statement so that the test can ask for its plan."""

    def __init__(self, db: Any) -> None:
        self.db, self.statements = db, []

    def execute(self, query: str, params: Any = ()) -> Any:
        self.statements.append((query, params))
        return self.db.execute(query, params)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class DestinationOwnersTests(unittest.TestCase):
    def test_both_kinds_of_owner_are_found_without_reading_every_asset(self) -> None:
        operation = copy_operation(ADMITTED, '1' * 32, phase='committed')
        shared = operation['target']
        assets = {key: {'sha256': key, 'size': 1, 'format': 'cbz', 'origins': []} for key in (PLACED, ADMITTED, OTHER)}
        assets[PLACED]['target'] = shared
        assets[ADMITTED]['admission'] = admission(operation)
        with TemporaryDirectory() as folder:
            store: Store = create_store(self, Path(folder), empty())  # type: ignore[no-untyped-call]
            CopyOperations(store._database, 'admission').phase(operation)
            store.commit(Change(upserts={'assets': assets}), expected_revision=0)
            with store._database.connection(write=True) as db:
                db.execute("""
                    INSERT INTO assets (id, revision, format, size, explicit_nulls, reader_identity)
                    SELECT encode(sha256(int4send(n)), 'hex'), 1, 'cbz', 1, '{}', '{}'
                    FROM generate_series(1, 4096) AS seed(n)
                """)
                db.execute('ANALYZE assets')
            with store._database.connection() as db:
                recorder: Any = Recorder(db)
                owners = destination_owners(store, recorder, 'assets', shared)
                self.assertEqual([key for key, _, _ in owners], [PLACED, ADMITTED])
                self.assertEqual(destination_owners(store, recorder, 'assets', 'absent'), [])
                self.assertEqual(destination_owners(store, recorder, 'origins', shared), [])
                query, params = recorder.statements[0]
                plan = '\n'.join(row[0] for row in db.execute('EXPLAIN (COSTS OFF) ' + query, params))
        self.assertIn('assets_pkey', plan)
        self.assertNotIn('Seq Scan on assets', plan)


if __name__ == '__main__':
    unittest.main()

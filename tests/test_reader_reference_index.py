"""Reader selection protects a referenced default with an indexed lookup."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library.primitives import empty
from library.reader_reference_index import DEFAULT_IN_USE_SQL
from library.store import Store
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ReaderReferenceTests(unittest.TestCase):
    def test_reference_lookup_uses_an_index_for_a_hit_and_a_miss(self) -> None:
        default, duplicate, unused = ('a' * 64, 'b' * 64, 'c' * 64)
        state = empty()
        state['assets'] = {
            key: {'sha256': key, 'size': 1, 'format': 'cbz', 'origins': []}
            for key in (default, duplicate, unused)
        }
        state['assets'][duplicate]['reader_selection'] = {'duplicate_of': default}
        with TemporaryDirectory() as folder:
            store: Store = create_store(self, Path(folder), state)  # type: ignore[no-untyped-call]
            with store._database.connection(write=True) as db:
                db.execute("""
                    INSERT INTO assets (id, revision, format, size, explicit_nulls, reader_identity)
                    SELECT encode(sha256(int4send(n)), 'hex'), 1, 'cbz', 1, '{}', '{}'
                    FROM generate_series(1, 2048) AS seed(n)
                """)
                db.execute('ANALYZE assets')

            for key, in_use in ((default, True), (unused, False)):
                with self.subTest(key=key):
                    self.assertEqual(store.default_in_use(key), in_use)
                    with store._database.connection() as db:
                        plan = '\n'.join(row[0] for row in db.execute(
                            'EXPLAIN (COSTS OFF) ' + DEFAULT_IN_USE_SQL, (key,)
                        ))
                    self.assertIn('Index Only Scan using assets_selection', plan)
                    self.assertIn('Index Cond:', plan)

"""Change tokens and the cache they validate against disposable PostgreSQL."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
import uuid

DSN = os.environ.get('BOOKSYS_SCRATCH_DSN', '')
if not DSN and (path := os.environ.get('BOOKSYS_TEST_PG_DSN_FILE')):
    DSN = Path(path).read_text().strip()


@unittest.skipUnless(DSN, 'isolated PostgreSQL required')
class VersionedTests(unittest.TestCase):
    def setUp(self) -> None:
        import psycopg
        from library.postgres import Database
        from library import versioned
        self.schema = 'vt_' + uuid.uuid4().hex[:12]
        self.psycopg = psycopg
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f'CREATE SCHEMA {self.schema}')
            admin.execute(f'CREATE TABLE {self.schema}.t1(k text PRIMARY KEY, v text)')
        self.database = Database(DSN, self.schema)
        versioned.install(self.database, ('t1',))
        versioned._CACHE.clear()
        versioned._AVAILABLE.clear()
        self.loads = 0

    def tearDown(self) -> None:
        with self.psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA {self.schema} CASCADE')

    def read(self) -> dict[str, str]:
        from library import versioned

        def load(db):  # type: ignore[no-untyped-def]
            self.loads += 1
            return dict(db.execute('SELECT k, v FROM t1').fetchall())
        value: dict[str, str] = versioned.cached(self.database, 'k', ('t1',), load)
        return value

    def write(self, sql: str, *args: str) -> None:
        with self.database.connection(write=True) as db:
            db.execute(sql, args)

    def test_reads_once_until_a_write_changes_the_table(self) -> None:
        self.assertEqual(self.read(), {})
        self.assertEqual(self.read(), {})
        self.assertEqual(self.loads, 1, 'an unchanged table must not be read twice')
        self.write("INSERT INTO t1 VALUES ('a','1')")
        self.assertEqual(self.read(), {'a': '1'})
        self.write("UPDATE t1 SET v='2' WHERE k='a'")
        self.assertEqual(self.read(), {'a': '2'})
        self.write("DELETE FROM t1")
        self.assertEqual(self.read(), {})
        self.write("INSERT INTO t1 VALUES ('b','3')")
        self.write("TRUNCATE t1")
        self.assertEqual(self.read(), {}, 'truncate must invalidate too')

    def test_the_caller_cannot_corrupt_the_cache(self) -> None:
        self.write("INSERT INTO t1 VALUES ('a','1')")
        first = self.read()
        first['evil'] = 'x'
        self.assertEqual(self.read(), {'a': '1'})
        second = self.read()
        second['evil'] = 'y'
        self.assertEqual(self.read(), {'a': '1'})

    def test_a_writer_with_a_lower_id_that_commits_last_is_seen(self) -> None:
        """Writer A takes the lower change id and commits after B. A reader that cached after B must reload after A."""
        a = self.psycopg.connect(DSN, autocommit=False)
        try:
            a.execute(f'SET search_path TO {self.schema}')
            a.execute("INSERT INTO t1 VALUES ('from-a','1')")             # takes change id n, not committed
            self.write("INSERT INTO t1 VALUES ('from-b','2')")             # takes id n+1 and commits
            self.assertEqual(self.read(), {'from-b': '2'})                # cached with the token of B only
            a.commit()                                                     # now id n becomes visible
            self.assertEqual(self.read(), {'from-a': '1', 'from-b': '2'}, 'the count must have invalidated the cache')
        finally:
            a.close()

    def test_trim_after_a_late_commit_cannot_restore_an_old_token(self) -> None:
        from library import versioned
        with self.psycopg.connect(DSN) as late:
            late.execute(f'SET search_path TO {self.schema}')
            late.execute("INSERT INTO t1 VALUES ('late','1')")
            self.write("INSERT INTO t1 VALUES ('first','2')")
            self.assertEqual(self.read(), {'first': '2'})
        self.assertGreater(versioned.trim(self.database), 0)
        self.assertEqual(self.read(), {'first': '2', 'late': '1'})

    def test_rollback_does_not_invalidate_a_committed_view(self) -> None:
        self.write("INSERT INTO t1 VALUES ('first','1')")
        self.assertEqual(self.read(), {'first': '1'})
        with self.psycopg.connect(DSN) as rolled_back:
            rolled_back.execute(f'SET search_path TO {self.schema}')
            rolled_back.execute("DELETE FROM t1")
            rolled_back.rollback()
        self.assertEqual(self.read(), {'first': '1'})
        self.assertEqual(self.loads, 1)

    def test_missing_change_table_does_not_cache(self) -> None:
        self.write('DROP TABLE table_changes CASCADE')
        self.assertEqual(self.read(), {})
        self.assertEqual(self.read(), {})
        self.assertEqual(self.loads, 2)

    def test_trim_keeps_the_token_valid(self) -> None:
        from library import versioned
        for index in range(5):
            self.write("INSERT INTO t1 VALUES (%s,'v')", f'k{index}')
        before = self.read()
        loads = self.loads
        self.assertGreater(versioned.trim(self.database), 0)
        self.assertEqual(self.read(), before)
        self.assertEqual(self.read(), before)
        self.assertEqual(self.loads, loads + 1, 'one reload after the trim, then cached again')
        self.write("INSERT INTO t1 VALUES ('after','v')")
        self.assertIn('after', self.read())


if __name__ == '__main__':
    unittest.main()

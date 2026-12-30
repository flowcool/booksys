"""Move the reading journal files to PostgreSQL and back."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql

from library import reading_import, reading_journal
from library.operational_state import RuntimeObservation
from library.postgres import Database
from library.primitives import LibraryError, LibraryLockBusy, atomic_yaml, empty, lock
from library.reading import Candidate, ReadingPublisher, imported
from library.reading_import import read_files, run
from postgres_fixture import create_store
from reading_journal_fixture import set_publications, snapshot
from reading_relocation_fixture import record_move


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ReadingImportTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / 'reading'
        self.root.mkdir(mode=0o755)
        create_store(self, self.base, empty())
        self.publisher = ReadingPublisher(self.root, self.base, check_mount=lambda: None)
        self.files = [self.publisher.former_journal, reading_import.names_file(self.publisher)]

    def book(self, number: int, *, series: str = 'Series') -> Candidate:
        source = self.base / f'{number}.cbz'
        source.write_bytes(b'book %d' % number)
        return Candidate(f'{number:064x}', hashlib.sha256(source.read_bytes()).hexdigest(), source,
                         'BD', series, str(number), 'Title')

    def old_library(self) -> dict[str, bytes]:
        """Files of an older release: a moved comic, an adult move, a legacy key and a pending replacement."""
        books = [self.book(number) for number in range(1, 5)]
        for book in books:
            self.publisher.publish(book, None)
        records = snapshot(self.publisher).records
        moved, adult, _, replaced = (book.issue_key for book in books)
        for issue, target, flag in ((moved, 'bd/Renamed/Renamed v01.cbz', False),
                                    (adult, 'adult/Series/Series v02 - Title.cbz', True)):
            path = self.root / target
            path.parent.mkdir(parents=True, exist_ok=True)
            (self.root / records[issue]['target']).rename(path)
            record_move(self.publisher, issue, records[issue]['target'], target, adult=flag,
                        alias='' if flag else 'a' * 64 + ':' + 'b' * 64)
        records[replaced] = {**records[replaced], 'previous': 'c' * 64, 'pending': True}
        atomic_yaml(self.files[0], {'schema': 1, 'issues': records})
        atomic_yaml(self.files[1], {'schema': 1, 'keys': {books[2].issue_key: 'd' * 64 + ':' + 'e' * 64}})
        with self.publisher.database.connection(write=True) as db:
            db.execute('DROP TABLE reading_publications')
        return {path.name: path.read_bytes() for path in self.files}

    def apply(self) -> dict[str, object]:
        return run(self.publisher, apply=True, migration=self.publisher.database)

    def rows(self) -> int:
        with self.publisher.database.connection() as db:
            row = db.execute('SELECT count(*) FROM reading_publications').fetchone()
        assert row is not None
        return int(row[0])

    def test_files_to_table_to_files_is_exact(self) -> None:
        original = self.old_library()
        expected, _ = read_files(self.publisher)
        preview = run(self.publisher)
        self.assertEqual({key: preview[key] for key in ('status', 'publications', 'assets', 'pending', 'relocated',
                                                        'legacy_keys', 'unused_name_keys')},
                         {'status': 'would_import', 'publications': 4, 'assets': 4, 'pending': 1, 'relocated': 2,
                          'legacy_keys': 1, 'unused_name_keys': 0})
        with self.assertRaisesRegex(LibraryError, 'is not imported'):
            self.publisher.records()
        report = self.apply()
        self.assertEqual((report['status'], report['sha256']), ('imported', preview['sha256']))
        self.assertEqual(self.publisher.journal(), expected)
        for path in self.files:
            self.assertFalse(path.exists())
            self.assertEqual(imported(path).read_bytes(), original[path.name])
        self.assertEqual(self.apply(), {key: value for key, value in report.items() if key != 'unused_name_keys'})
        self.assertEqual(run(self.publisher, export=True)['status'], 'would_export')
        self.assertFalse(self.files[0].exists())
        self.assertEqual(run(self.publisher, export=True, apply=True)['status'], 'exported')
        self.assertEqual({path.name: path.read_bytes() for path in self.files}, original)

    def test_rollback_keeps_new_publications_and_a_second_import_adds_the_older_release_rows(self) -> None:
        from library.reading_names import ReadingName

        self.old_library()
        self.apply()
        named = replace(self.book(7, series='Run'), name=ReadingName('BD', 'Run', 'Title', year=2003, volume='7'))
        self.assertEqual(self.publisher.publish(named, None), 'published')
        run(self.publisher, export=True, apply=True)
        exported, unused = read_files(self.publisher)
        self.assertEqual((exported, unused), (snapshot(self.publisher), 0))
        self.assertEqual(exported.legacy_keys[named.issue_key], named.legacy_issue_key)
        with self.assertRaisesRegex(LibraryError, 'is not imported'):
            self.publisher.publish(self.book(8), None)
        self.assertEqual(run(self.publisher, export=True, apply=True)['status'], 'exported')

        # The older release publishes one more comic before the next upgrade.
        later = self.book(9)
        record = {'asset': later.asset, 'sha256': later.sha256, 'target': later.naming().target(),
                  'previous': '', 'pending': False}
        atomic_yaml(self.files[0], {'schema': 1, 'issues': {**exported.records, later.issue_key: record}})
        with self.assertRaisesRegex(LibraryError, 'differs from the table'):
            run(self.publisher, export=True, apply=True)
        self.assertEqual(self.apply()['publications'], 6)
        self.assertEqual(self.publisher.records()[later.issue_key], record)
        self.assertTrue(imported(self.files[0]).with_name('reading.yaml.imported.2').exists())

    def test_import_never_drops_a_row_of_the_table(self) -> None:
        self.old_library()
        before = read_files(self.publisher)[0].records
        self.apply()
        self.publisher.publish(self.book(7, series='Other'), None)
        atomic_yaml(self.files[0], {'schema': 1, 'issues': before})
        with self.assertRaisesRegex(LibraryError, 'files do not have'):
            self.apply()
        self.assertEqual(self.rows(), 5)
        self.assertTrue(self.files[0].exists())

    def test_import_resumes_after_each_interruption(self) -> None:
        original = self.old_library()
        expected, _ = read_files(self.publisher)
        rename = os.rename

        def second_rename(source: Path, target: Path) -> None:
            if source == self.files[1]:
                raise KeyboardInterrupt
            rename(source, target)

        for patched in (patch('library.reading_import.set_aside', side_effect=KeyboardInterrupt),
                        patch('library.reading_import.os.rename', side_effect=second_rename)):
            with patched, self.assertRaises(KeyboardInterrupt):
                self.apply()
        self.assertEqual([path.exists() for path in self.files], [False, True])
        self.assertEqual(self.publisher.journal(), expected)
        self.assertEqual(self.apply()['status'], 'imported')
        self.assertEqual({path.name: imported(path).read_bytes() for path in self.files}, original)

    def test_a_failed_import_changes_nothing(self) -> None:
        self.old_library()
        with patch('library.reading_journal.insert', side_effect=RuntimeError('stop')), self.assertRaises(RuntimeError):
            self.apply()
        self.assertTrue(all(path.exists() for path in self.files))
        with self.publisher.database.connection() as db:
            self.assertEqual(db.execute("SELECT to_regclass('reading_publications')").fetchone(), (None,))
        valid = self.files[0].read_bytes()
        for damaged in (b'issues: [', b'schema: 2\nissues: {}\n', b'schema: 1\nissues: !unknown {}\n',
                        valid.replace(b'pending: true', b'pending: 1'), valid.replace(b'bd/Series', b'../Series')):
            self.files[0].write_bytes(damaged)
            with self.subTest(damaged=damaged[:30]), self.assertRaises(LibraryError):
                run(self.publisher)

    def test_a_running_worker_or_an_open_relocation_stops_the_import(self) -> None:
        self.old_library()
        observation = RuntimeObservation(self.publisher.database)
        observation.heartbeat('copies', at=time.time())
        with self.assertRaisesRegex(LibraryError, 'Stop the copies worker'):
            self.apply()
        with self.assertRaisesRegex(LibraryError, 'Stop the copies worker'):
            run(self.publisher, export=True, apply=True)
        with patch('library.reading_import.time.time', return_value=time.time() + 61):
            for name in ('library-cycle.lock', 'library-copy.lock', 'reading-copy.lock'):
                with self.subTest(name=name), lock(self.base / name, shared=True), self.assertRaises(LibraryLockBusy):
                    self.apply()
            plan = self.publisher.private / 'reading-relocation.yaml'
            complete = plan.read_bytes()
            plan.write_bytes(complete.replace(b'phase: complete', b'phase: moving'))
            with self.assertRaises(LibraryLockBusy):
                self.apply()
            plan.write_bytes(complete)
            self.assertEqual(self.apply()['status'], 'imported')

    def test_a_name_key_without_a_publication_is_counted(self) -> None:
        self.old_library()
        atomic_yaml(self.files[1], {'schema': 1, 'keys': {'1' * 64 + ':' + '2' * 64: '3' * 64 + ':' + '4' * 64}})
        report = self.apply()
        self.assertEqual((report['legacy_keys'], report['unused_name_keys']), (0, 1))

    def test_a_library_without_files_gets_an_empty_table_and_can_repeat(self) -> None:
        with self.publisher.database.connection(write=True) as db:
            db.execute('DROP TABLE reading_publications')
        self.assertEqual(self.apply()['publications'], 0)
        self.publisher.publish(self.book(1), None)
        self.assertEqual(self.apply()['publications'], 1)

    def test_an_emptied_table_is_not_imported_or_exported(self) -> None:
        self.old_library()
        self.apply()
        set_publications(self.publisher, {})
        for export in (False, True):
            with self.assertRaisesRegex(LibraryError, 'restore the database'):
                run(self.publisher, export=export, apply=True, migration=self.publisher.database)
        self.assertFalse(self.files[0].exists())

    def test_the_application_role_can_write_but_not_create(self) -> None:
        self.old_library()
        database = self.publisher.database
        role = 'booksys_app'
        with psycopg.connect(database.dsn, autocommit=True) as db:
            db.execute("DO $$ BEGIN CREATE ROLE booksys_app LOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
            schema = sql.Identifier(database.schema)
            db.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO booksys_app').format(schema))
            db.execute(sql.SQL('GRANT SELECT ON ALL TABLES IN SCHEMA {} TO booksys_app').format(schema))
        application = Database(psycopg.conninfo.make_conninfo(database.dsn, user=role), database.schema)
        self.publisher.database = application
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            run(self.publisher, apply=True, migration=application)
        self.assertEqual(run(self.publisher, apply=True, migration=database)['status'], 'imported')
        # The insert, the update and the change trigger work with the grants of the import.
        self.assertEqual(self.publisher.publish(self.book(7, series='Other'), None), 'published')
        self.assertFalse(self.publisher.records()[self.book(7, series='Other').issue_key]['pending'])

    def test_the_command_prints_only_counts_and_digests(self) -> None:
        self.old_library()
        dsn = self.base / f'{uuid4().hex}.dsn'
        dsn.write_text(self.publisher.database.dsn)
        dsn.chmod(0o600)
        output = io.StringIO()
        with patch('library.reading_import.configured', return_value=self.publisher):
            for arguments in ((), ('--apply', '--dsn-file', str(dsn)), ('--export', '--apply')):
                with (patch('sys.argv', ['reading_import', '--state', str(self.base), *arguments]),
                      redirect_stdout(output)):
                    reading_import.main()
            with patch('sys.argv', ['reading_import', '--state', str(self.base), '--apply']), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                reading_import.main()
        reports = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([report['status'] for report in reports], ['would_import', 'imported', 'exported'])
        self.assertEqual(len({report['sha256'] for report in reports}), 1)
        self.assertNotIn('Series', output.getvalue())

    def test_a_large_journal_is_read_once_for_each_publication_and_worker_round(self) -> None:
        from datetime import datetime, timezone
        from library.catalog import Catalog
        from library.reading_continuous import ReadingContinuous

        records = {}
        for number in range(10_000):
            book = Candidate(f'{number + 100:064x}', 'f' * 64, Path(), 'BD', f'Series {number // 10}',
                             str(number % 10 + 1), '')
            records[book.issue_key] = {'asset': book.asset, 'sha256': book.sha256,
                                       'target': book.naming().target(), 'previous': '', 'pending': False}
        set_publications(self.publisher, records)
        (self.base / 'reception').mkdir()
        service = ReadingContinuous(Catalog(self.base), self.base / 'library', self.publisher,
                                    datetime.now(timezone.utc), reception=self.base / 'reception')
        self.addCleanup(service.close)
        service.step()
        service.retire_step()
        with patch('library.reading_journal.read', wraps=reading_journal.read) as read:
            self.assertEqual(self.publisher.publish(self.book(1, series='New'), None), 'published')
            service.step()
            service.retire_step()
            service.step()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(len(self.publisher.records()), 10_001)


if __name__ == '__main__':
    unittest.main()

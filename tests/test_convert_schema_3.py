"""Upgrade an isolated v0.2.88 database through the conversion CLI."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import psycopg
from psycopg import sql

from library import versioned
from library.admission import projection
from library.codec import encode
from library.postgres import Database
from library.store import Store
from tests.copy_fixture import admission, copy_operation


ASSET = 'a' * 64
OLD = 'b' * 32
CURRENT = 'c' * 32
PROTOTYPE = 'd' * 32


def seed(root, namespace, dsn):
    from library.operational_state import CopyOperations
    from library.primitives import empty
    from library.store import Change
    from library.work_items import WorkItems

    database = Database(dsn, namespace)
    store = Store.create(root, database=database, authority='conversion', state=empty())
    operations = CopyOperations(database, 'admission')
    pages = [{'name': '01.jpg', 'sha256': 'e' * 64, 'size': 5}]
    first = copy_operation(ASSET, OLD, phase='committed', transformation={'page_manifest': pages})
    current = copy_operation(ASSET, CURRENT, phase='committed', status='classified', previous=admission(first),
                             transformation={'page_manifest': pages})
    operations.phase(first)
    operations.phase(current)
    record = {'sha256': ASSET, 'format': 'cbz', 'size': 5, 'origins': ['z', 'a'],
              'page_manifest': pages, 'admission': admission(current),
              'work_result': {'status': 'identified', 'work': {'family': 'BD', 'series': 'Series', 'number': '1'}}}
    origin = {'source': 'fixture', 'pid': 1, 'fid': 1, 'path': 'archive.cbz', 'sha256': ASSET, 'availability': 'validated'}
    store.commit(Change(upserts={'assets': {ASSET: record}, 'origins': {'z': origin, 'a': {**origin, 'fid': 2}}}),
                 expected_revision=0)
    work = WorkItems(database)
    now = datetime(2026, 1, 4, tzinfo=timezone.utc)
    work.add('collection', 'fixture-fiche-item', input_rev='old', method='old', now=now)
    work.add('metadata', ASSET, input_rev='same', method='same', now=now)
    work.close()
    with database.connection(write=True) as db:
        db.execute('ALTER SEQUENCE work_events_id_seq RESTART WITH 42')
        db.execute("INSERT INTO native_effect VALUES (1,'{\"schema\":1,\"state\":\"clear\"}')")
        db.execute("INSERT INTO table_changes(name) VALUES ('fiche_progress'),('fiche_progress')")
        db.execute("INSERT INTO cycle_status VALUES (1,'{\"status\": \"old\"}')")
    state = store.export()
    return encode({'state': state, 'operations': operations.records(), 'digest': store.semantic_digest(),
                   'decision': projection(state, ASSET)})


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class Schema3Conversion(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        legacy = self.root / 'legacy'
        legacy.mkdir()
        self.repo = Path(__file__).resolve().parents[1]
        archive = subprocess.check_output(['git', 'archive', 'v0.2.88', 'library', 'booksys_core'], cwd=self.repo)
        subprocess.run(['tar', '-xf', '-', '-C', str(legacy)], input=archive, check=True)
        self.dsn_file = Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE'])
        self.dsn = self.dsn_file.read_text().strip()
        self.namespace = 'test_' + uuid4().hex
        self.database = Database(self.dsn, self.namespace)
        def drop():
            with psycopg.connect(self.dsn, autocommit=True) as db:
                db.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(self.namespace)))
        self.addCleanup(drop)
        self.expected = subprocess.check_output([sys.executable, '-c',
            'from pathlib import Path; import sys; sys.path.append(sys.argv[1]); '
            'from tests.test_convert_schema_3 import seed; '
            'print(seed(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]).read_text().strip()))',
            str(self.repo), str(self.root / 'state'), self.namespace, str(self.dsn_file)], cwd=legacy, text=True).strip()

    def cli(self, mode, proof, *args, dsn_file=None):
        return subprocess.run([sys.executable, '-m', 'ops.convert_schema_3', mode,
                               '--dsn-file', str(dsn_file or self.dsn_file), '--schema', self.namespace,
                               '--authority', 'conversion', '--proof', str(self.root / proof), *args],
                              cwd=self.repo, capture_output=True, text=True)

    def add_prototype(self):
        self.prototype = json.dumps({'id': PROTOTYPE, 'asset': ASSET, 'kind': 'create', 'phase': 'committed', 'schema': 1,
                                     'target': 'old-name', 'created_at': '2026-11-08T08:52:05+00:00', 'manifest': {}})
        with self.database.connection(write=True) as db:
            db.execute("INSERT INTO copy_operations(namespace,id,payload,asset,kind,phase,target,schema,created_at) "
                       "VALUES ('publication',%s,%s,%s,'create','committed','old-name',1,'2026-11-08T08:52:05+00:00')",
                       (PROTOTYPE, self.prototype, ASSET))

    def test_an_admission_that_needs_a_prototype_operation_blocks(self):
        self.add_prototype()
        with self.database.connection(write=True) as db:
            files = db.execute('SELECT name,digest FROM copy_operation_files WHERE operation=%s', (OLD,)).fetchall()
            payload, = db.execute("DELETE FROM copy_operations WHERE id=%s RETURNING payload", (OLD,)).fetchone()
            db.execute('DELETE FROM copy_operation_files WHERE operation=%s', (OLD,))
            db.execute("INSERT INTO copy_operations(namespace,id,payload,phase) VALUES ('publication',%s,%s,'committed')", (OLD, payload))
            db.cursor().executemany("INSERT INTO copy_operation_files(namespace,operation,name,digest) VALUES ('publication',%s,%s,%s)",
                                    [(OLD, *row) for row in files])
        checked = self.cli('--check', 'check.json')
        self.assertEqual(checked.returncode, 1, checked.stderr)
        self.assertEqual(json.loads((self.root / 'check.json').read_text())['mismatches'],
                         {'previous_admission': {'count': 1, 'ids': [CURRENT]}})

    def test_convert_preserves_logical_records_and_supersedes_fiche_work(self):
        from library.operational_state import CopyOperations

        self.add_prototype()
        with psycopg.connect(self.dsn) as db:
            db.execute("DO $$ BEGIN CREATE ROLE booksys_app LOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
            db.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO booksys_app').format(sql.Identifier(self.namespace)))
            db.execute(sql.SQL('GRANT SELECT ON ALL TABLES IN SCHEMA {} TO booksys_app').format(sql.Identifier(self.namespace)))
            db.execute(sql.SQL('GRANT USAGE ON SEQUENCE {}.work_events_id_seq TO booksys_app').format(sql.Identifier(self.namespace)))
        checked = self.cli('--check', 'check.json')
        self.assertEqual(checked.returncode, 0, checked.stderr)
        converted = self.cli('--convert', 'convert.json')
        self.assertEqual(converted.returncode, 0, converted.stderr)
        dsn_file = self.root / 'application.dsn'
        dsn_file.touch(mode=0o600)
        dsn_file.write_text(psycopg.conninfo.make_conninfo(self.dsn, user='booksys_app'))
        verified = self.cli('--verify', 'convert.json', dsn_file=dsn_file)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        versioned.trim(self.database)
        store = Store(self.root / 'state', database=self.database, authority='conversion')
        state = store.export()
        self.assertEqual(self.expected, encode({'state': state, 'digest': store.semantic_digest(),
            'operations': CopyOperations(self.database, 'admission').records(), 'decision': projection(state, ASSET)}))
        self.assertEqual(json.loads((self.root / 'convert.json').read_text())['history_rows'],
                         [['copy_operations', PROTOTYPE], ['cycle_status', '1']])
        with self.database.connection() as db:
            self.assertEqual(db.execute('SELECT stage,state,last_error FROM work_items ORDER BY stage').fetchall(),
                             [('collection', 'superseded', 'Bookys fiche writer retired in schema 3'), ('metadata', 'ready', '')])
            self.assertEqual(db.execute("SELECT id FROM work_events ORDER BY id").fetchall(), [(1,), (2,), (42,)])
            self.assertEqual(db.execute("SELECT last_value,is_called FROM work_events_id_seq").fetchone(), (43, False))
            self.assertEqual(db.execute('SELECT family,id,payload FROM schema2_history ORDER BY family').fetchall(),
                             [('copy_operations', PROTOTYPE, self.prototype), ('cycle_status', '1', '{"status": "old"}')])

    def test_copy_mismatch_blocks_convert_even_with_the_rehearsal_option(self):
        with self.database.connection(write=True) as db:
            db.execute("UPDATE copy_operation_files SET digest='wrong' WHERE operation=%s AND name='book.cbz'", (OLD,))
            db.execute("UPDATE work_items SET state='claimed' WHERE stage='metadata'")
        converted = self.cli('--convert', 'rejected.json', '--rehearsal-allow-undrained')
        self.assertEqual(converted.returncode, 1, converted.stderr)
        proof = json.loads((self.root / 'rejected.json').read_text())
        self.assertEqual(proof['mismatches']['copy_manifest'], {'count': 1, 'ids': [OLD]})
        self.assertEqual(proof['drain_failures']['claimed_work']['count'], 1)
        with self.database.connection() as db:
            self.assertEqual(db.execute('SELECT schema_version FROM meta').fetchone(), (2,))
            self.assertEqual(db.execute("SELECT state FROM work_items WHERE stage='collection'").fetchone(), ('ready',))
            self.assertEqual(db.execute("SELECT last_value,is_called FROM work_events_id_seq").fetchone(), (42, False))

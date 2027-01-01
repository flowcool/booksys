"""Compare the logical contract against the store shipped in v0.2.88."""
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

from tests.copy_fixture import admission, copy_operation


def sample(root, namespace, incompatible_schema):
    from library.admission import projection
    from library.automatic import evidence_version
    from library.business_stages import BusinessStages
    from library.catalog import Catalog
    from library.codec import encode
    from library.operational_state import CopyOperations
    from library.postgres import Database
    from library.primitives import LibraryError, empty
    from library.reading import ReadingPublisher
    from library.reading_continuous import ReadingContinuous
    from library.reader_selection import identity
    from library.store import Change, Store
    from library.work_items import WorkItems

    dsn = Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE']).read_text().strip()
    database = Database(dsn, namespace)
    store = Store.create(root, database=database, authority='equivalence', state=empty())
    with database.connection() as db:
        schema = db.execute('SELECT schema_version FROM meta').fetchone()[0]
    catalog = Catalog(root, store=store)
    operations = CopyOperations(database, 'admission')
    a, b, c, d = (letter * 64 for letter in 'abcd')
    pages = [{'name': '01.jpg', 'sha256': 'e' * 64, 'size': 5}]
    previous = copy_operation(a, '5' * 32, phase='committed',
                              transformation={'page_manifest': pages, 'source_comicinfo': 'b2xkIFhNTA=='})
    current = copy_operation(a, '6' * 32, status='classified', phase='committed', previous=admission(previous),
                             committed_at='2026-01-03T03:04:05+01:00',
                             transformation={'page_manifest': pages, 'source_comicinfo': 'YWRtaXR0ZWQgWE1M'})
    peer = copy_operation(b, '7' * 32, status='classified', phase='committed',
                          created_at='2026-01-02T03:04:05+01:00',
                          transformation={'page_manifest': [{'name': 'other.jpg'}]})
    selected = {'duplicate_of': a, 'default_operation': current['id'], 'operation': '8' * 32,
                'signature': current['signature'], 'review': False}
    duplicate = copy_operation(c, '8' * 32, status='classified', phase='committed',
                               reader_selection=selected)
    history = [previous, current, peer, duplicate]
    for operation in history:
        operations.phase(operation)
    work = {'status': 'identified', 'identification_method': 'series-index-v1', 'work': {'family': 'BD', 'series': 'Les Horizons',
            'number': '1', 'title': 'L’Étoile du Nord', 'author': 'An Author'},
            'concordant_candidates': [{'source': 'bedetheque', 'edition_ref': 'edition',
                                       'provenance': {'canonical_album_ref': 'album'}}]}
    assets = {key: {'sha256': key, 'format': 'cbz', 'size': 5, 'origins': [],
                    'pages': 1, 'status': 'validated', 'work_result': work,
                    'stage_metadata': {'at': '2026-01-02T03:04:05+01:00', 'next_at': None,
                                       'method': 'old', 'evaluation': 'evidence', 'extra': []}}
              for key in (a, b, c, d)}
    assets[a].update(admission=admission(current), page_manifest=pages,
                     cover='retained media', contested=False, embedded={'Series': 'Les Horizons'})
    assets[b].update(admission=admission(peer), format='pdf', disposition_reason=None,
                     overrides={'number': None}, identity={'edition': 'fallback'})
    assets[c].update(reader_selection=selected, provisional={'target': current['target'], 'review': True})
    assets[d].update(stage_metadata=None, page_manifest=None, work_result={'status': 'no_match'},
                     original_suffix='.CBZ', extra={'$booksys': 'literal', 'bytes': b'historical'})
    origins = {oid: {'source': 'fixture', 'pid': 1, 'fid': fid, 'path': 'archive.cbz',
                     'sha256': a, 'availability': 'validated'}
               for fid, oid in enumerate(('first', 'second'), 1)}
    # Order differs from both the PK and the insertion order.
    assets[a]['origins'] = ['second', 'first']
    # Use a plain extra for the conflict snapshot, whose legacy hash uses JSON.
    assets[d]['extra'].pop('bytes')
    store.commit(Change(upserts={'assets': assets, 'origins': origins}), expected_revision=0)
    if schema == 3:
        with database.connection() as db:
            assert db.execute('SELECT count(*) FROM page_manifests').fetchone() == (3,)
            assert db.execute("SELECT count(*) FROM copy_proof c JOIN asset_proof p USING(page_manifest) "
                              "WHERE p.asset=%s", (a,)).fetchone() == (2,)
    state = catalog.result_set('admit', {'assets': [a, d]}, media=False)
    catalog.verify_result(state.conflict)
    discovery = (store.discovery_set(a) if schema == 3 else store.working_set('identify', {'assets': [a]}, media=False))
    stamp = datetime(2026, 1, 4, tzinfo=timezone.utc)
    cutoff = datetime(2026, 1, 3, 4, tzinfo=timezone.utc)
    work_items = WorkItems(database)
    work_items.add('metadata', b, input_rev='new', method='metadata', now=stamp)
    work_items.add('reading', a, input_rev=current['id'], method='reading-copy-v1:' + cutoff.isoformat(), now=stamp)
    claim = work_items.claim('reading', 'equivalence', now=stamp)
    assert claim is not None
    work_items.done(claim, detail='Admission is outside continuous reading scope', now=stamp)
    work_items.close()
    reading = ReadingContinuous(catalog, root / 'library',
                                ReadingPublisher(root / 'reading', root, check_mount=lambda: None),
                                cutoff, backfill=True)
    try:
        reading.discover(stamp, records={})
        with database.connection() as db:
            queue = db.execute("SELECT item,input_rev,method,state,wait_reason FROM work_items "
                               "WHERE stage='reading' ORDER BY item").fetchall()
    finally:
        reading.close()
    snapshot = store.export()
    assert [row[0] for row in queue] == [a, b]
    assert queue[0][2].endswith(':backfill') and queue[0][3] == 'ready'
    assert queue[1][3] == 'blocked'
    # Compare queue semantics across reading method upgrades while retaining the policy suffix.
    assert all(row[2].startswith(reading.method) for row in queue)
    result = {
        'state': snapshot, 'digest': store.semantic_digest(), 'token': state.conflict,
        'operations': operations.records(),
        'classified': [[key, identity(record)] for key, record in store.classified_works()],
        'default_in_use': store.default_in_use(a),
        'fiche_inputs': json.dumps({'asset': a, 'status': current['status'],
                                    'work': snapshot['assets'][a]['work_result'],
                                    'origins': [snapshot['origins'][key] for key in assets[a]['origins']]},
                                   ensure_ascii=False, indent=2),
        'projections': {key: projection(snapshot, key) for key in assets},
        'evidence_version': evidence_version(assets[a]),
        'obligations': [[entry.stage, entry.key, entry.input_revision, entry.method]
                        for entry in BusinessStages.obligations(discovery, a, now=stamp)],
        'queue': [[row[0], row[1], row[2].partition(':')[2], *row[3:]] for row in queue],
    }
    asset = catalog.result_set('identify', {'assets': [a]}, media=False)
    asset['assets'][a]['work_result'] = {'status': 'review'}
    catalog.save(asset, expected=asset['revision'])
    try:
        catalog.verify_result(state.conflict)
    except LibraryError:
        result['stale_conflict_rejected'] = True
    else:
        raise AssertionError('Changed decision inputs were accepted')
    other = Store(root, database=Database(dsn, incompatible_schema), authority='equivalence')
    try:
        other.revision
    except LibraryError as error:
        assert 'schema mismatch' in str(error)
    else:
        raise AssertionError('Incompatible store opened')
    return schema, encode(result)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class Schema3Equivalence(unittest.TestCase):
    def test_logical_state_recovery_records_decisions_and_digests_match_v0288(self):
        old, new = ('test_' + uuid4().hex for _ in range(2))
        dsn = Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE']).read_text().strip()

        def drop():
            with psycopg.connect(dsn, autocommit=True) as db:
                for schema in (old, new):
                    db.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))

        self.addCleanup(drop)
        project = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'v0288'
            legacy.mkdir()
            archive = subprocess.check_output(['git', 'archive', 'v0.2.88', 'library', 'booksys_core'], cwd=project)
            subprocess.run(['tar', '-xf', '-', '-C', str(legacy)], input=archive, check=True)
            program = (
                'from pathlib import Path\n'
                'import json, sys\n'
                'sys.path.append(sys.argv[1])\n'
                'from tests.test_schema3_equivalence import sample\n'
                'print(json.dumps(sample(Path(sys.argv[2]), sys.argv[3], sys.argv[4])))\n'
            )
            # Create an empty, structurally valid legacy authority for the refusal check.
            subprocess.run(
                [sys.executable, '-c',
                 'import sys; from pathlib import Path; from library.store import Store; '
                 'from library.postgres import Database; from library.primitives import empty; '
                 'Store.create(Path(sys.argv[1]), database=Database(Path(sys.argv[2]).read_text().strip(), sys.argv[3]), '
                 'authority="equivalence", state=empty())',
                 str(root / 'legacy-empty'), os.environ['BOOKSYS_TEST_PG_DSN_FILE'], old],
                cwd=legacy, check=True)
            schema, actual = sample(root / 'new', new, old)
            self.assertEqual(schema, 3)
            with psycopg.connect(dsn, autocommit=True) as db:
                db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(old)))
            output = subprocess.check_output(
                [sys.executable, '-c', program, str(project), str(root / 'old'), old, new], cwd=legacy, text=True)
            schema, expected = json.loads(output)
            self.assertEqual(schema, 2)
            self.assertEqual(json.loads(actual), json.loads(expected))

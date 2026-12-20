"""Keep bounded worker queries independent of catalogue and queue history size."""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import Mock, patch

import psycopg
from psycopg import sql

from library.conflicts import destination_owners
from library.operational_state import CollectorState, CopyOperations, NativeHistory, OperationalState
from library.postgres import Database
from library.primitives import empty
from library.stage_runtime import StageRuntime
from library.store import Change
from library.work_items import WorkItems
from tests.copy_fixture import admission, copy_operation
from tests.postgres_fixture import create_store
from retirement_history import evidence_digest

PLACED, ADMITTED = 'a' * 64, 'b' * 64
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

SEED = """
    CREATE TEMP TABLE seed ON COMMIT DROP AS
    SELECT n, encode(sha256(int4send(n)), 'hex') AS id, md5(n::text) AS operation
    FROM generate_series(1,12000) AS numbers(n);

    INSERT INTO assets (id,revision,format,size,explicit_nulls,reader_identity,technical_status)
    SELECT id, CASE WHEN n<=7 THEN 2 ELSE 1 END, 'cbz', n*512, '{}', '{}', 'validated' FROM seed;

    INSERT INTO origins (id,revision,payload,source_ref,asset_id,availability,reader_policy,decoder_readiness)
    SELECT id,CASE WHEN n=8 THEN 2 ELSE 1 END,'{}',CASE WHEN n<=8000 THEN 'external:seed' ELSE 'example' END,id,
           CASE WHEN n<=263 THEN 'rejected' ELSE 'validated' END,
           CASE WHEN n=1 THEN 'previous' ELSE 'current' END,'ready'
    FROM seed;
    INSERT INTO asset_origin (source,position,target) SELECT id,0,id FROM seed;
    INSERT INTO origin_parent (source,target)
    SELECT child.id,parent.id FROM seed child JOIN seed parent ON parent.n=child.n-1
    WHERE child.n=9 OR (child.n BETWEEN 12 AND 12010 AND child.n%2=0);
    UPDATE meta SET global_revision=2;
    INSERT INTO asset_decision (asset,details) SELECT id,'{}' FROM seed;
    INSERT INTO asset_evidence (asset,details) SELECT id,'{}' FROM seed;
    INSERT INTO asset_metadata (asset,details) SELECT id,'{}' FROM seed;
    INSERT INTO asset_proof (asset,details) SELECT id,'{}' FROM seed;

    INSERT INTO copy_operations
        (namespace,id,asset,kind,phase,target,signature,status,schema,created_at,proof_digest,residual)
    SELECT 'admission',operation,id,'admission',
           CASE WHEN n=1 THEN 'transforming' WHEN n<=10000 THEN 'committed' ELSE 'interrupted' END,
           'Example--' || id || '--0123456789ab','seed','classified',1,now(),
           CASE WHEN n BETWEEN 2 AND 10000 THEN 'seed' END,'{}'
    FROM seed;
    INSERT INTO copy_proof (namespace,operation,transformation)
    SELECT 'admission',operation,'{}' FROM seed WHERE n BETWEEN 2 AND 10000;
    INSERT INTO copy_operation_files (namespace,operation,name,digest)
    SELECT 'admission',operation,'book.cbz',id FROM seed;
    INSERT INTO asset_admission (asset,operation) SELECT id,operation FROM seed WHERE n BETWEEN 2 AND 10000;

    INSERT INTO work_items (stage,item,state,input_rev,method,ready_at,next_at,claimed_at,wait_reason)
    SELECT stage,id,
           CASE WHEN stage='copies' AND n=1 THEN 'ready'
                WHEN stage='copies' AND n=2 THEN 'claimed'
                WHEN stage='copies' AND n=3 THEN 'blocked' ELSE 'done' END,
           'seed','current','2025-01-01'::timestamptz + n * interval '1 second','2025-01-01',
           CASE WHEN stage='copies' AND n=2 THEN '2025-01-01'::timestamptz END,
           CASE WHEN stage='copies' AND n=3 THEN 'effect_uncertain' ELSE '' END
    FROM seed CROSS JOIN unnest(ARRAY['copies','reading']) AS stages(stage)
    WHERE stage='copies' OR n<=6000;

    INSERT INTO collection_submissions(source,payload,status,package_id)
    SELECT 'source-' || id, jsonb_build_object('status','queued','package_id',n,'links',ARRAY['https://example.invalid/file'])::text, 'queued',n
    FROM seed WHERE n<=6000;
    INSERT INTO submission_links(source,role,position,url)
    SELECT 'source-' || id,'links',0,'https://example.invalid/file' FROM seed WHERE n<=6000;
    INSERT INTO retirement_acquisitions(source,payload,phase)
    SELECT 'source-' || id,'{}','retired' FROM seed WHERE n<=6000;
    INSERT INTO retired_packages(source,pid,payload)
    SELECT 'source-' || id,'1','{}' FROM seed WHERE n<=6000;
    INSERT INTO retired_links(source,pid,position,payload)
    SELECT 'source-' || id,'1',0,'{}' FROM seed WHERE n<=6000;

    ANALYZE;
"""


class Recorder:
    """Run the real SQL and retain it with its bind parameters."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.statements: list[tuple[str, Any]] = []

    def execute(self, query: str, params: Any = ()) -> Any:
        self.statements.append((query, params))
        return self.db.execute(query, params)


def explain(db: Any, query: str, params: Any, mode: str) -> dict[str, Any]:
    # PREPARE takes PostgreSQL placeholders. EXECUTE supplies the original values
    # so PostgreSQL can run either plan and report how many rows it actually visits.
    values: list[Any] = []
    positions: dict[str, int] = {}

    def placeholder(match: re.Match[str]) -> str:
        if match[0] == '%%':
            return '%'
        name = match[1]
        if name is None:
            values.append(params[len(values)])
            return f'${len(values)}'
        if name not in positions:
            values.append(params[name])
            positions[name] = len(values)
        return f'${positions[name]}'

    native = re.sub(r'%%|%s|%\((\w+)\)s', placeholder, query) if params else query
    db.execute(sql.SQL('SET LOCAL plan_cache_mode = {}').format(sql.Literal(mode)))
    db.execute('PREPARE worker_plan AS ' + native)
    execute = sql.SQL('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE worker_plan')
    if values:
        execute += sql.SQL(' ({})').format(sql.SQL(',').join(map(sql.Literal, values)))
    row = db.execute(execute).fetchone()
    db.execute('DEALLOCATE worker_plan')
    return row[0][0]['Plan']


def nodes(plan: dict[str, Any]):
    yield plan
    for child in plan.get('Plans', ()):
        yield from nodes(child)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class WorkerQueryPlans(unittest.TestCase):
    def test_worker_queries_do_not_read_large_tables_in_full(self) -> None:
        operation = copy_operation(ADMITTED, '1' * 32, phase='committed')
        shared = operation['target']
        records = {key: {'sha256': key, 'size': 1, 'format': 'cbz', 'origins': []} for key in (PLACED, ADMITTED)}
        records[PLACED]['target'] = shared
        records[ADMITTED]['admission'] = admission(operation)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = create_store(self, root / 'state', empty())
            collector = CollectorState(root, database=store._database)
            history = NativeHistory(root, database=store._database)
            source = 'pending-release'
            retired = {'source': source, 'phase': 'deleting', 'release': True, 'submission': {},
                       'packages': {'1': {'pid': 1, 'name': 'Booksys-fixture', 'links': []}},
                       'origins': {}, 'files': {}, 'routing': {}, 'unrelated': {}}
            history.retire(source, {**retired, 'evidence_digest': evidence_digest(retired)})
            runtime = StageRuntime(root, root, root, providers=Mock(), client=None, browser=None, isolated=True)
            OperationalState(store._database).save_discovery({
                'revision': 1, 'next_pass': NOW.timestamp() + 86400,
                'fingerprint': runtime.business.discovery_fingerprint(),
            })
            copies = CopyOperations(store._database, 'admission')
            work = WorkItems(store._database)
            copies.phase(operation)
            store.commit(Change(upserts={'assets': records}), expected_revision=0)
            with store._database.connection(write=True, seconds=25) as db:
                db.execute(SEED)
            # Most catalogue rows predate the current revision, as on a vacuumed worker database.
            with psycopg.connect(store._database.dsn, autocommit=True) as db:
                db.execute(sql.SQL('VACUUM (ANALYZE) {}.assets').format(sql.Identifier(store._database.schema)))
            with store._database.connection(write=True, seconds=20) as db:
                large = {name for name, in db.execute("""
                    SELECT relname FROM pg_class WHERE relnamespace=current_schema()::regnamespace
                    AND relkind='r' AND reltuples>=5000
                    """)}
                self.assertTrue({'assets', 'origins', 'copy_operations', 'work_items', 'collection_submissions',
                                 'submission_links', 'retirement_acquisitions', 'retired_packages', 'retired_links',
                                 'origin_parent'} <= large)
                recorder = Recorder(db)
                first = hashlib.sha256((1).to_bytes(4, 'big')).hexdigest()
                revised = sorted(hashlib.sha256(n.to_bytes(4, 'big')).hexdigest() for n in range(1, 8))
                closure = sorted(hashlib.sha256(n.to_bytes(4, 'big')).hexdigest() for n in range(1, 10))
                source_two = 'source-' + hashlib.sha256((2).to_bytes(4, 'big')).hexdigest()

                def changed_closure() -> list[str]:
                    with patch.object(runtime.business, 'discover', return_value=0) as discover:
                        runtime.discover_business(now=NOW)
                    return list(discover.call_args.kwargs['keys'])

                cases = (
                    ('destination owners', lambda: [key for key, _, _ in
                                                    destination_owners(store, recorder, 'assets', shared)],
                     [PLACED, ADMITTED]),
                    ('absent destination', lambda: destination_owners(store, recorder, 'assets', 'absent'), []),
                    ('origin destination', lambda: destination_owners(store, recorder, 'origins', shared), []),
                    ('asset read', lambda: store.get('assets', first)['sha256'], first),
                    ('work claim', lambda: work.claim('copies', 'test', now=NOW).item, first),
                    ('idle reading claim', lambda: work.claim('reading', 'test', now=NOW, method='current',
                                                             wait_for_stage='metadata'), None),
                    ('changed assets', lambda: store.changed_ids('assets', 1), revised),
                    ('changed closure', changed_closure, closure),
                    ('live or changed submissions',
                     lambda: sorted(collector.queued_submissions(pids=[1], sources=[source_two])),
                     sorted(['source-' + first, source_two])),
                    ('historical submission page',
                     lambda: len(collector.queued_submissions(after='', limit=100)), 100),
                    ('pending releases', lambda: list(history.pending_releases()), [source]),
                    ('external reopening', lambda: store.external_intake_reopens(
                        reader_policy='current', decoder_readiness='ready', input_revision='input', limit=100), [first]),
                    ('pending copies', lambda: [row['asset'] for row in copies.pending_classified_records()], [first]),
                    ('asset has pending copy', lambda: copies.has_nonterminal(first), True),
                )
                for name, read, expected in cases:
                    recorder.statements.clear()
                    with self.subTest(case=name), db.transaction(force_rollback=True):
                        with (patch.object(Database, 'connection', return_value=nullcontext(recorder)),
                              patch.object(work, '_tx', return_value=nullcontext(recorder))):
                            self.assertEqual(read(), expected)
                    self.assertTrue(recorder.statements, name)
                    for query, params in recorder.statements:
                        for mode in ('force_custom_plan', 'force_generic_plan'):
                            with self.subTest(case=name, mode=mode), db.transaction(force_rollback=True):
                                plan = explain(db, query, params, mode)
                                self.assertFalse(plan.get('Temp Written Blocks'), plan)
                                for node in nodes(plan):
                                    relation = node.get('Relation Name')
                                    scan = node['Node Type']
                                    if not node['Actual Loops'] or (relation not in large and scan != 'Bitmap Index Scan'):
                                        continue
                                    visited = (node['Actual Rows'] + node.get('Rows Removed by Filter', 0)
                                               + node.get('Rows Removed by Index Recheck', 0)) * node['Actual Loops']
                                    limit = 512 if name == 'external reopening' else 128
                                    location = f'{relation or node.get("Index Name")}: {scan}, {visited:g} rows'
                                    self.assertNotIn('Seq Scan', scan, location)
                                    self.assertLessEqual(visited, limit, location)

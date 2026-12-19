"""Offline schema 2 to 3 conversion. Run with python -m ops.convert_schema_3."""
from __future__ import annotations

import argparse
from collections import Counter
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from time import monotonic

import psycopg
from psycopg import sql

from library import asset_records, copy_records, versioned
from library.codec import decode, encode, value_digest
from library.postgres import Database, DeadlineConnection
from library.primitives import ADMISSION_ROOTS, LibraryError
from library.reader_identity import install as install_identity
from library.store import Store, asset_schema


REPLACED = ('assets', 'asset_origin', 'asset_destinations', 'asset_metadata', 'asset_admission',
            'copy_operations', 'copy_operation_files')
RETIRED = ('operator_sort', 'operator_rows', 'fiche_progress')
STALE = ('routing_scheduler', 'retirement_observation', 'cycle_status')
# The first prototype wrote this namespace before admissions existed. v0.2.88 already refuses it.
PROTOTYPE = 'publication'
HISTORY = 'schema2_history'
TERMINAL = ('committed', 'interrupted', 'capacity_aborted')
ORIGIN_COLUMNS = ('work_id', 'edition_id', 'next_attempt', 'identity_status', 'technical_status',
                  'resolution_status', 'disposition', 'admission_status')
PROOF_FIELDS = ('target', 'manifest', 'signature', 'status', 'transformation')
FICHE = "stage='collection' AND strpos(item,'fiche-')>0 AND state NOT IN ('done','superseded')"
REASON = 'Bookys fiche writer retired in schema 3'


def stream(db, query, params=(), *, batch=16):
    with db.cursor(name='conversion_rows') as cursor:
        cursor.itersize = batch
        cursor.execute(query, params)
        yield from cursor


def fingerprint(rows):
    checksum, count = hashlib.sha256(), 0
    for row in rows:
        raw = encode(list(row)).encode()
        checksum.update(len(raw).to_bytes(8, 'big'))
        checksum.update(raw)
        count += 1
    return {'count': count, 'sha256': checksum.hexdigest()}


def emit(family, start, **fields):
    print(json.dumps({'family': family, 'seconds': round(monotonic() - start, 3), **fields}), flush=True)


def inspect(db, prefix=''):
    """Read each large value once. Keep only the keys, hashes and dependency graph."""
    findings, drains, inventory = {}, {}, {}
    graph, ownership, references = TopologicalSorter(), {}, []
    logical = {}
    copy_columns = [field for field in copy_records.COLUMNS if field != 'committed_at']
    copies = ','.join(copy_columns)
    for family, query in (
        ('copies', f'SELECT namespace,id,payload,{copies},previous_operation,ownership_valid '
                   f'FROM {prefix}copy_operations ORDER BY namespace COLLATE "C",id COLLATE "C"'),
        ('assets', f'SELECT id,revision,payload FROM {prefix}assets ORDER BY id'),
    ):
        start = monotonic()
        keys = Counter()

        def records():
            for first, second, raw, *typed in stream(db, query):
                identity = second if family == 'copies' else first
                try:
                    value = decode(raw)
                    record = value if family == 'copies' else value['record']
                    keys.update(record.keys())
                    if family == 'copies':
                        namespace, key = first, second
                        expected = dict(zip(copy_columns, typed[:-2], strict=True))
                        phase = record['phase']
                        if namespace == PROTOTYPE and phase == 'committed':
                            # Kept whole in the history. A reference from an admission still blocks.
                            files = dict(db.execute(f'SELECT name,digest FROM {prefix}copy_operation_files '
                                                    'WHERE namespace=%s AND operation=%s', (namespace, key)))
                            if record['id'] != key or files != record['manifest']:
                                note(findings, 'copy_projection', key)
                            continue
                        if phase not in TERMINAL:
                            note(drains, 'copy_phase', key)
                        if phase not in (*TERMINAL, *copy_records.TRANSITIONS):
                            note(findings, 'copy_phase_unrepresentable', key)
                        for field in copy_records.DATES:
                            date, _ = copy_records.date_parts(record.get(field))
                            if field in expected and date != expected.pop(field):
                                note(findings, 'copy_date_projection', key)
                            if field == 'created_at' and date is None:
                                note(findings, 'copy_date_missing', key)
                        if (record['id'] != key or any(record.get(field) != item for field, item in expected.items())
                                or (record.get('previous') or {}).get('operation') != typed[-2]):
                            note(findings, 'copy_projection', key)
                        asset, target = record['asset'], record['target']
                        path = PurePosixPath(target)
                        if (namespace != 'admission' or record['kind'] != 'admission' or record['schema'] != 1
                                or type(asset) is not str or not re.fullmatch('[a-f0-9]{64}', asset)
                                or not re.search('--' + asset + '--[a-f0-9]{12}$', target)
                                or path.is_absolute() or '..' in path.parts or not path.parts
                                or path.parts[0] != ADMISSION_ROOTS.get(record['status']) or typed[-1] is not True):
                            note(findings, 'copy_scope', key)
                        manifest = dict(db.execute(f'SELECT name,digest FROM {prefix}copy_operation_files '
                                                   'WHERE namespace=%s AND operation=%s', (namespace, key)))
                        if manifest != record['manifest']:
                            note(findings, 'copy_manifest', key)
                        if phase in ('prepared', 'verified', 'published', 'committed'):
                            if not isinstance(record.get('transformation'), dict):
                                note(findings, 'copy_proof_missing', key)
                        if phase == 'committed':
                            proof = {'operation': key, **{field: record[field] for field in PROOF_FIELDS if field in record}}
                            ownership[key] = (asset, value_digest(proof))
                        previous = record.get('previous')
                        graph.add(key, *([previous['operation']] if previous else []))
                        if previous is not None:
                            references.append(('previous_admission', key, asset, previous['operation'], value_digest(previous)))
                    else:
                        record_links = record['origins']
                        links = [row[0] for row in db.execute(f'SELECT target FROM {prefix}asset_origin WHERE source=%s', (first,))]
                        if record['sha256'] != first or sorted(record_links) != sorted(links):
                            note(findings, 'asset_identity_or_origins', first)
                        for field in ('at', 'next_at'):
                            copy_records.date_parts((record.get('stage_metadata') or {}).get(field))
                        admission = record.get('admission')
                        projected = db.execute(f'SELECT operation,status,signature,target FROM {prefix}asset_admission '
                                               'WHERE asset=%s', (first,)).fetchone()
                        if admission is not None:
                            references.append(('asset_admission', first, first, admission['operation'], value_digest(admission)))
                            if projected != tuple(admission.get(field) for field in ('operation', 'status', 'signature', 'target')):
                                note(findings, 'admission_projection', first)
                        elif projected is not None:
                            note(findings, 'admission_projection', first)
                        if value.get('cover') and db.execute('SELECT 1 FROM attachments WHERE digest=%s', (value['cover'],)).fetchone() is None:
                            note(findings, 'attachment_reference', first)
                        if set(value) - {'record', 'cover'}:
                            note(findings, 'asset_envelope', first)
                    yield first, second, value
                except (ValueError, KeyError, TypeError, LibraryError, AttributeError, OverflowError):
                    note(findings, family + '_unrepresentable', identity)
        logical[family] = fingerprint(records())
        inventory[family] = dict(sorted(keys.items()))
        emit(family, start, **logical[family])
    for kind, key, asset, operation, digest in references:
        if ownership.get(operation) != (asset, digest):
            note(findings, kind, key)
    try:
        order = list(graph.static_order())
    except CycleError as error:
        for key in dict.fromkeys(error.args[1]):
            note(findings, 'previous_cycle', key)
        order = []
    return logical, findings, drains, inventory, order


def note(group, kind, key):
    bucket = group.setdefault(kind, {'count': 0, 'ids': []})
    bucket['count'] += 1
    if len(bucket['ids']) < 20:
        bucket['ids'].append(key)


def history(db, present):
    """Read the exact rows that schema 3 keeps outside its live tables."""
    rows = db.execute("SELECT 'copy_operations',id,payload FROM copy_operations WHERE namespace=%s AND phase='committed'",
                      (PROTOTYPE,)).fetchall()
    for table in sorted(present.intersection(STALE)):
        rows += db.execute(sql.SQL('SELECT {},singleton::text,payload FROM {}').format(
            sql.Literal(table), sql.Identifier(table))).fetchall()
    return sorted(rows)


def kept(db):
    return fingerprint(sorted(db.execute(f'SELECT family,id,payload FROM {HISTORY}').fetchall()))


def alter(db, namespace):
    db.execute('CREATE SCHEMA schema2_conversion')
    for table in REPLACED:
        db.execute(sql.SQL('ALTER TABLE {} SET SCHEMA schema2_conversion').format(sql.Identifier(table)))
    db.execute('DROP TRIGGER set_reader_identity ON schema2_conversion.assets')
    db.execute('DROP FUNCTION set_reader_identity_v1()')
    db.execute('DROP FUNCTION reader_identity_v1(text)')
    asset_schema(db)
    install_identity(db)
    db.execute('DROP INDEX IF EXISTS origins_destination_memberships_v1')
    db.execute('ALTER TABLE origins ' + ','.join('DROP COLUMN ' + column for column in ORIGIN_COLUMNS))
    for table in (*RETIRED, *STALE):
        db.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(table)))
    versioned.install_in(db, namespace, ('copy_operations', 'asset_admission'))
    # versioned.trim() writes to each marked table, so a marker cannot outlive its table.
    db.execute('DELETE FROM table_changes WHERE name <> ALL(%s)', (list(versioned.TABLES),))
    db.execute(f'CREATE TABLE {HISTORY}(family TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(family,id))')


def converted(db, family):
    table = 'assets' if family == 'assets' else 'copy_operations'
    key = 'id' if family == 'assets' else 'id COLLATE "C"'
    with db.cursor(name='conversion_ids') as cursor:
        cursor.itersize = 128
        cursor.execute(f'SELECT id FROM {table} ORDER BY {key}')
        for identity, in cursor:
            if family == 'copies':
                value, = copy_records.records(db, "WHERE o.namespace='admission' AND o.id=%s", (identity,))
                yield 'admission', identity, value
            else:
                revision, = db.execute('SELECT revision FROM assets WHERE id=%s', (identity,)).fetchone()
                _, record, cover = asset_records.rows(db, 'WHERE a.id=%s', (identity,))[0]
                yield identity, revision, {'record': record, **({'cover': cover} if cover is not None else {})}


def relations(db):
    return [row[0] for row in db.execute(
        'SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY tablename')]


def retained(db, tables):
    result = {}
    for table in tables:
        start = monotonic()
        columns = db.execute("""
            SELECT a.attname FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(num,pos)
            JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num
            WHERE i.indrelid=%s::regclass AND i.indisprimary ORDER BY k.pos
            """, (table,)).fetchall()
        identifier = sql.Identifier(table)
        omit = (['schema_version'] if table == 'meta' else list(ORIGIN_COLUMNS) if table == 'origins' else [])
        order = sql.SQL(',').join(sql.Identifier(name) for name, in columns)
        if not columns:
            raise LibraryError('Missing primary key: ' + table)
        result[table] = fingerprint(stream(db, sql.SQL(
            'SELECT (to_jsonb(t)-%s::text[])::text FROM {} t ORDER BY {}').format(identifier, order), (omit,)))
        emit(table, start, **result[table])
    result['work_events_sequence'] = list(db.execute('SELECT last_value,is_called FROM work_events_id_seq').fetchone())
    return result


def queue(db, legacy):
    status = 'p.status' if legacy else 'o.status'
    committed = "(o.payload::json->>'committed_at')::timestamptz" if legacy else 'o.committed_at'
    return fingerprint(stream(db, f"""
        SELECT a.id,a.work_result_status,a.identity_status,a.technical_status,a.disposition,
            p.operation,{status},o.phase,{committed},o.created_at,m.next_at,
            w.state,w.input_rev,w.method,w.next_at,w.wait_reason,
            (SELECT detail FROM work_events e WHERE e.stage='reading' AND e.item=a.id AND e.to_state='done'
             ORDER BY e.id DESC LIMIT 1)
        FROM assets a LEFT JOIN asset_admission p ON p.asset=a.id
        LEFT JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
        LEFT JOIN asset_metadata m ON m.asset=a.id
        LEFT JOIN work_items w ON w.stage='reading' AND w.item=a.id
        ORDER BY a.id
        """))


def settle_fiches(db):
    last, called = db.execute('SELECT last_value,is_called FROM work_events_id_seq').fetchone()
    head = max(last - int(not called), db.execute('SELECT coalesce(max(id),0) FROM work_events').fetchone()[0])
    count, = db.execute(f"""
        WITH before AS MATERIALIZED (SELECT stage,item,state FROM work_items WHERE {FICHE}),
        updated AS (
            UPDATE work_items w SET state='superseded',state_at=transaction_timestamp(),claimed_by=NULL,
                claimed_at=NULL,wait_reason='',last_error=%s
            FROM before b WHERE (w.stage,w.item)=(b.stage,b.item) RETURNING b.stage,b.item,b.state
        ), events AS (
            INSERT INTO work_events(id,stage,item,at,from_state,to_state,detail)
            SELECT %s + row_number() OVER (ORDER BY item),stage,item,transaction_timestamp(),state,'superseded',%s
            FROM updated RETURNING id
        ) SELECT count(*) FROM events
        """, (REASON, head, REASON)).fetchone()
    if count:
        # RESTART is transactional. nextval() and setval() would survive rollback.
        db.execute(sql.SQL('ALTER SEQUENCE work_events_id_seq RESTART WITH {}').format(sql.Literal(head + count + 1)))
    return count


def status(db, version, authority):
    if db.execute('SELECT schema_version,authority_id,ready FROM meta WHERE singleton=1').fetchone() != (version, authority, 1):
        raise LibraryError(f'Expected ready Booksys schema {version} for the selected authority')


def size(db):
    return db.execute('SELECT pg_database_size(current_database())').fetchone()[0]


def run(db, namespace, authority, mode, evidence, allow_drain=False):
    status(db, 3 if mode == 'verify' else 2, authority)
    if mode == 'verify':
        if db.execute('SELECT current_user').fetchone() != ('booksys_app',):
            raise LibraryError('Verify must connect as booksys_app')
        root = evidence
        tables = root['tables']
        logical = {family: fingerprint(converted(db, family)) for family in ('copies', 'assets')}
        if (root['authority'] != authority or root['namespace'] != namespace or logical != root['logical']
                or retained(db, tables) != root['retained'] or queue(db, False) != root['queue'] or kept(db) != root['history']):
            raise LibraryError('Schema 3 readback differs from conversion proof')
        if db.execute("""
            SELECT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid
                WHERE c.relnamespace=current_schema()::regnamespace AND NOT (i.indisvalid AND i.indisready))
                OR EXISTS (SELECT 1 FROM pg_constraint WHERE connamespace=current_schema()::regnamespace AND NOT convalidated)
            """).fetchone()[0]:
            raise LibraryError('Invalid index or constraint')
        triggers = {name for name, in db.execute("SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                    "WHERE c.relnamespace=current_schema()::regnamespace AND NOT t.tgisinternal AND t.tgenabled IN ('O','A')")}
        if any('changes_' + table not in triggers for table in versioned.TABLES):
            raise LibraryError('Missing change trigger')
        for table in root['writable']:
            if not all(db.execute('SELECT has_table_privilege(%s,%s)', (table, privilege)).fetchone()[0]
                       for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE')):
                raise LibraryError('Missing application grant: ' + table)
        if not db.execute("SELECT has_sequence_privilege('work_events_id_seq','USAGE')").fetchone()[0]:
            raise LibraryError('Missing work event sequence grant')
        return root
    if mode == 'convert':
        names = sql.SQL(',').join(map(sql.Identifier, relations(db)))
        db.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE NOWAIT').format(names))
        status(db, 2, authority)
    logical, mismatches, drains, inventory, order = inspect(db)
    for stage, item in stream(db, "SELECT stage,item FROM work_items WHERE state='claimed' ORDER BY stage,item"):
        note(drains, 'claimed_work', f'{stage}/{item}')
    native = db.execute('SELECT payload FROM native_effect WHERE singleton=1').fetchone()
    if native is not None:
        state = decode(native[0])
        if state.get('schema') != 1 or state.get('state') not in ('clear', 'resolved', 'uncertain'):
            note(mismatches, 'native_state', 'singleton')
        elif state['state'] == 'uncertain':
            note(drains, 'native_effect', 'singleton')
    present = set(relations(db))
    old_rows = history(db, present)
    report = {'authority': authority, 'namespace': namespace, 'logical': logical, 'mismatches': mismatches,
              'drain_failures': drains, 'keys': inventory, 'peak_database_bytes': size(db),
              'history': fingerprint(old_rows), 'history_rows': [[family, key] for family, key, _ in old_rows]}
    if mode == 'check' or mismatches or (drains and not allow_drain):
        return report
    tables = sorted(present - set((*REPLACED, *RETIRED, *STALE, 'table_changes')))
    start = monotonic()
    settled = settle_fiches(db)
    baseline, old_queue = retained(db, tables), queue(db, True)
    alter(db, namespace)
    db.cursor().executemany(f'INSERT INTO {HISTORY} VALUES (%s,%s,%s)', old_rows)
    for identity in order:
        raw, = db.execute("SELECT payload FROM schema2_conversion.copy_operations WHERE namespace='admission' AND id=%s", (identity,)).fetchone()
        copy_records.insert(db, 'admission', decode(raw))
    emit('write_copies', start, count=len(order))
    start = monotonic()
    for identity, revision, raw in stream(db, 'SELECT id,revision,payload FROM schema2_conversion.assets ORDER BY id'):
        value = decode(raw)
        Store._validate_record('assets', identity, value['record'])
        asset_records.write(db, identity, revision, value['record'], value.get('cover'))
    emit('write_assets', start, count=logical['assets']['count'])
    report['peak_database_bytes'] = max(report['peak_database_bytes'], size(db))
    db.execute('SET CONSTRAINTS ALL IMMEDIATE')
    for family, old in logical.items():
        start = monotonic()
        new = fingerprint(converted(db, family))
        if new != old:
            raise LibraryError(f'Schema 3 {family} digest differs from schema 2')
        emit('readback_' + family, start, **new)
    if retained(db, tables) != baseline or queue(db, False) != old_queue or kept(db) != report['history']:
        raise LibraryError('Retained state or queue inputs changed')
    db.execute(sql.SQL('DROP TABLE {}').format(
        sql.SQL(',').join(sql.Identifier('schema2_conversion', table) for table in REPLACED)))
    db.execute('DROP SCHEMA schema2_conversion')
    db.execute('DROP FUNCTION IF EXISTS destination_memberships_v1(text)')
    db.execute('DROP FUNCTION IF EXISTS copy_operation_asset_v1(text)')
    writable = sorted(set(relations(db)) - present - {HISTORY} | (set(REPLACED) & set(relations(db))))
    if db.execute("SELECT EXISTS(SELECT FROM pg_roles WHERE rolname='booksys_app')").fetchone()[0]:
        db.execute(sql.SQL('GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO booksys_app').format(
            sql.SQL(',').join(map(sql.Identifier, writable))))
        db.execute(f'GRANT SELECT ON {HISTORY} TO booksys_app')
        db.execute('GRANT SELECT ON SEQUENCE work_events_id_seq TO booksys_app')
    report.update(tables=tables, retained=baseline, queue=old_queue, writable=writable, settled_fiches=settled)
    db.execute('UPDATE meta SET schema_version=3 WHERE singleton=1')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ('check', 'convert', 'verify'):
        mode.add_argument('--' + name, action='store_const', const=name, dest='mode')
    parser.add_argument('--dsn-file', type=Path, required=True)
    parser.add_argument('--schema', default='booksys')
    parser.add_argument('--authority', required=True)
    parser.add_argument('--proof', type=Path, required=True)
    parser.add_argument('--rehearsal-allow-undrained', action='store_true')
    args = parser.parse_args()
    if args.rehearsal_allow_undrained and args.mode != 'convert':
        parser.error('--rehearsal-allow-undrained applies only to --convert')
    if not Database._private(args.dsn_file):
        parser.error('the DSN file must be private')
    database = Database(args.dsn_file.read_text().strip(), args.schema)
    evidence = json.loads(args.proof.read_text()) if args.mode == 'verify' else None
    with DeadlineConnection.connect(database.dsn) as db:
        db.deadline = monotonic() + 86400
        db.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        db.read_only = args.mode != 'convert'
        db.execute(sql.SQL('SET LOCAL search_path TO {}, pg_catalog').format(sql.Identifier(database.schema)))
        db.execute("SET LOCAL jit=off")
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        report = run(db, database.schema, args.authority, args.mode, evidence, args.rehearsal_allow_undrained)
        successful = not report['mismatches'] and (
            not report['drain_failures'] or args.rehearsal_allow_undrained or args.mode == 'verify')
        if args.mode != 'verify':
            with open(args.proof, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
                json.dump(report, out, sort_keys=True, indent=2)
                out.write('\n')
        if args.mode == 'convert' and successful:
            db.commit()
            db.autocommit = True
            db.execute(sql.SQL('SET search_path TO {}, pg_catalog').format(sql.Identifier(database.schema)))
            db.execute('VACUUM (FULL, ANALYZE) origins')
            db.execute(sql.SQL('ANALYZE {}').format(sql.SQL(',').join(map(sql.Identifier, report['writable']))))
        print(json.dumps({key: report[key] for key in ('mismatches', 'drain_failures', 'peak_database_bytes')}))
        return 0 if successful else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (LibraryError, psycopg.Error, OSError, ValueError) as error:
        # PostgreSQL detail can include row contents. DSN and proof bodies stay private.
        print(str(error) if isinstance(error, LibraryError) else type(error).__name__, file=sys.stderr)
        sys.exit(1)

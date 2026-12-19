"""Offline schema 2 to 3 conversion. Run with python -m ops.convert_schema_3."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
from time import monotonic
from typing import Any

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
EMPTY = ('routing_scheduler', 'retirement_observation', 'cycle_status')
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
    copies = ','.join(copy_records.COLUMNS)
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
                        expected = dict(zip(copy_records.COLUMNS, typed[:-2], strict=True))
                        if record['phase'] not in TERMINAL:
                            note(drains, 'copy_phase', key)
                        for field in copy_records.DATES:
                            date, _ = copy_records.date_parts(record.get(field))
                            if date != expected[field]:
                                note(findings, 'copy_date_projection', key)
                            expected.pop(field)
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
                        if record['phase'] == 'committed':
                            if not isinstance(record.get('transformation'), dict):
                                note(findings, 'committed_proof_missing', key)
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
    db.execute('DROP FUNCTION IF EXISTS destination_memberships_v1(text) CASCADE')
    db.execute('DROP FUNCTION IF EXISTS copy_operation_asset_v1(text) CASCADE')
    db.execute('ALTER TABLE origins ' + ','.join('DROP COLUMN ' + column for column in ORIGIN_COLUMNS))
    for table in (*RETIRED, *EMPTY):
        db.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(table)))
    versioned.install_in(db, namespace, ('copy_operations', 'asset_admission'))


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

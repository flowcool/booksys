"""Catalogue asset rows, ordered links and cold source proof."""
from typing import Any

from library import copy_records, reader_reference_index as selection
from library.codec import decode, encode, value_digest
from library.postgres import DeadlineConnection
from library.primitives import LibraryError


COLUMNS = dict(format='TEXT NOT NULL', size='BIGINT NOT NULL', pages='BIGINT',
               status='TEXT', contested='BOOLEAN', reader_policy='TEXT', original_suffix='TEXT',
               disposition='TEXT', disposition_reason='TEXT', edition='TEXT', source='TEXT')
ASSET_COLUMNS = ['technical_status' if name == 'status' else name for name in COLUMNS]
DECISIONS = ('source_attempts', 'bdnex', 'discovery_hint', 'discovery', 'identity_result',
             'overrides', 'assertions', 'identity', 'resolution', 'series_requeue_method')
PROOFS = ('source_comicinfo_base64', 'embedded', 'ancillary_manifest',
          'omitted_ancillary_manifest', 'ignored_ancillary', 'layout')
METADATA = ('evidence', 'evaluation', 'outcome', 'method', 'at', 'next_at')
DESTINATIONS = ('target', 'destination', 'publication', 'provisional')


def schema(db: DeadlineConnection) -> None:
    selection.schema(db)
    db.execute('CREATE TABLE page_manifests(digest TEXT COLLATE "C" PRIMARY KEY,proof TEXT NOT NULL)')
    columns = ','.join(f'{name} {kind}' for name, kind in zip(ASSET_COLUMNS, COLUMNS.values(), strict=True))
    db.execute(f"""
        CREATE TABLE assets(
            id TEXT COLLATE "C" PRIMARY KEY CHECK(id ~ '^[0-9a-f]{{64}}$'),
            revision INTEGER NOT NULL, {columns},
            cover TEXT COLLATE "C" REFERENCES attachments(digest),
            selection TEXT COLLATE "C" REFERENCES reader_selections(digest),
            work_result_status TEXT, reader_identity JSONB NOT NULL,
            identity_status TEXT COLLATE "C" GENERATED ALWAYS AS (
                CASE WHEN contested THEN 'contested' WHEN work_result_status='identified' THEN 'identified'
                     ELSE 'unknown' END) STORED,
            explicit_nulls TEXT[] NOT NULL)
        """)
    db.execute('CREATE INDEX assets_selection ON assets(selection) WHERE selection IS NOT NULL')
    db.execute('CREATE INDEX assets_cover ON assets(cover) WHERE cover IS NOT NULL')
    for table, columns in (
        ('asset_decision', 'work_result TEXT, identification_method TEXT, details TEXT NOT NULL'),
        ('asset_proof', 'details TEXT NOT NULL,page_manifest TEXT COLLATE "C" REFERENCES page_manifests(digest)'),
        ('asset_evidence', 'details TEXT NOT NULL'),
        ('asset_retained', 'details TEXT NOT NULL'),
        ('asset_metadata', 'evidence TEXT,evaluation TEXT,outcome TEXT,method TEXT,'
                           'evaluated_at TIMESTAMPTZ,next_at TIMESTAMPTZ,details TEXT NOT NULL'),
    ):
        db.execute(f'CREATE TABLE {table}(asset TEXT COLLATE "C" PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,{columns})')
    db.execute('CREATE INDEX asset_proof_pages ON asset_proof(page_manifest)')
    db.execute("""
        CREATE TABLE asset_destinations(
            asset TEXT COLLATE "C" NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            slot TEXT NOT NULL,target TEXT COLLATE "C" NOT NULL,PRIMARY KEY(asset,slot))
        """)
    db.execute('CREATE INDEX asset_destinations_target ON asset_destinations(target,asset)')


def put(db: DeadlineConnection, table: str, columns: str, key: str, args: tuple[Any, ...]) -> None:
    """Replace a fixed group only when its values change."""
    keys = key.split(',')
    fields = columns.split(',')
    updates = [name for name in fields if name not in keys]
    db.execute(f"""
        INSERT INTO {table} AS old ({columns}) VALUES ({','.join(['%s'] * len(fields))})
        ON CONFLICT({key}) DO UPDATE SET {','.join(f'{name}=excluded.{name}' for name in updates)}
        WHERE ({','.join('old.' + name for name in updates)})
            IS DISTINCT FROM ({','.join('excluded.' + name for name in updates)})
        """, args)


def group(db: DeadlineConnection, table: str, asset: str, value: dict[str, Any]) -> None:
    if value:
        put(db, table, 'asset,details', 'asset', (asset, encode(value)))
    else:
        db.execute(f'DELETE FROM {table} WHERE asset=%s', (asset,))


def write(db: DeadlineConnection, asset: str, revision: int, record: dict[str, Any], cover: str | None) -> None:
    """Write one logical asset. Its referenced admission must be retained first."""
    residual = record.copy()
    residual.pop('sha256')
    origins = residual.pop('origins')
    nulls = [name for name in (*COLUMNS, 'admission', 'reader_selection', 'stage_metadata')
             if name in residual and residual[name] is None]
    values = tuple(residual.pop(name, None) for name in COLUMNS)
    reader_selection = residual.pop('reader_selection', None)
    selected = selection.retain(db, reader_selection)
    if reader_selection and (alternate := reader_selection.get('operation')):
        if db.execute("""SELECT 1 FROM copy_operations
                          WHERE namespace='admission' AND asset=%s AND id=%s
                              AND phase='committed' AND selection=%s""",
                      (asset, alternate, selected)).fetchone() is None:
            raise LibraryError('Reader selection differs from its committed operation')
    result = residual.pop('work_result', None)
    if 'work_result' in record and result is None:
        nulls.append('work_result')
    status = result.get('status') if isinstance(result, dict) else None
    raw_result = encode(result) if result is not None else None
    # Run the existing small projection on the work decision alone.
    projection = db.execute('SELECT reader_identity_v1(%s)', (raw_result,)).fetchone()
    from psycopg.types.json import Jsonb
    put(db, 'assets', 'id,revision,' + ','.join(ASSET_COLUMNS)
        + ',cover,selection,work_result_status,reader_identity,explicit_nulls', 'id',
        (asset, revision, *values, cover, selected, status, Jsonb(projection[0] if projection else {}), nulls))
    identification_method = result.get('identification_method') if isinstance(result, dict) else None
    if isinstance(result, dict):
        retained_result = {name: item for name, item in result.items()
                           if name not in ('status', 'identification_method') or item is None}
    else:
        retained_result = result
    decisions = {name: residual.pop(name) for name in DECISIONS if name in residual}
    if result is not None or decisions:
        put(db, 'asset_decision', 'asset,work_result,identification_method,details', 'asset',
            (asset, encode(retained_result) if result is not None else None, identification_method, encode(decisions)))
    else:
        db.execute('DELETE FROM asset_decision WHERE asset=%s', (asset,))
    pages = copy_records.retain_pages(db, residual)
    residual.pop('page_manifest', None)
    proof = {name: residual.pop(name) for name in PROOFS if name in residual}
    if proof or pages is not None:
        put(db, 'asset_proof', 'asset,details,page_manifest', 'asset', (asset, encode(proof), pages))
    else:
        db.execute('DELETE FROM asset_proof WHERE asset=%s', (asset,))
    metadata = residual.pop('stage_metadata', None)
    if metadata is not None:
        details = {name: item for name, item in metadata.items() if name not in METADATA or item is None}
        dates = []
        for name in METADATA[-2:]:
            date, spelling = copy_records.date_parts(metadata.get(name))
            dates.append(date)
            if spelling is not None:
                details[name] = spelling
        put(db, 'asset_metadata', 'asset,evidence,evaluation,outcome,method,evaluated_at,next_at,details', 'asset',
            (asset, *(metadata.get(name) for name in METADATA[:4]), *dates, encode(details)))
    else:
        db.execute('DELETE FROM asset_metadata WHERE asset=%s', (asset,))

    admission = residual.pop('admission', None)
    if admission is None:
        db.execute('DELETE FROM asset_admission WHERE asset=%s', (asset,))
    else:
        operation = admission['operation']
        linked = copy_records.admission(db, asset, operation, cold=False)
        row = db.execute("SELECT proof_digest FROM copy_operations WHERE namespace='admission' AND id=%s",
                         (operation,)).fetchone()
        if (linked is None or row is None or value_digest(admission.get('transformation')) != row[0]
                or encode(admission) != encode({**linked, 'transformation': admission.get('transformation'),
                                               'manifest': copy_records.manifest(db, 'admission', operation)})):
            raise LibraryError('Admission differs from its committed operation')
        put(db, 'asset_admission', 'asset,operation', 'asset', (asset, operation))

    targets = {}
    retained = {}
    for name in DESTINATIONS:
        if name not in residual:
            continue
        value = residual.pop(name)
        if name in ('target', 'destination') and value is not None:
            targets[name] = value
        elif isinstance(value, dict) and value.get('target') is not None:
            targets[name + '.target'] = value['target']
            retained[name] = {key: item for key, item in value.items() if key != 'target'}
        else:
            retained[name] = value
    group(db, 'asset_retained', asset, retained)
    group(db, 'asset_evidence', asset, residual)
    db.execute('DELETE FROM asset_destinations WHERE asset=%s AND NOT (slot=ANY(%s))', (asset, list(targets)))
    for slot, target in targets.items():
        put(db, 'asset_destinations', 'asset,slot,target', 'asset,slot', (asset, slot, target))
    current = [target for target, in db.execute('SELECT target FROM asset_origin WHERE source=%s ORDER BY position', (asset,))]
    if current != origins:
        db.execute('DELETE FROM asset_origin WHERE source=%s', (asset,))
        db.cursor().executemany('INSERT INTO asset_origin(source,position,target) VALUES (%s,%s,%s)',
                               [(asset, position, target) for position, target in enumerate(origins)])


def rows(db: DeadlineConnection, where: str, params: tuple[Any, ...] = (), *, cold: bool = True,
         admission_proof: bool = True) -> list[tuple[str, dict[str, Any], str | None]]:
    columns = ','.join('a.' + name for name in ASSET_COLUMNS)
    selected = ','.join('s.' + name for name in selection.COLUMNS)
    source_fields = 'p.details, ap.proof' if cold else 'NULL,NULL'
    source_joins = """
        LEFT JOIN asset_proof p ON p.asset=a.id
        LEFT JOIN page_manifests ap ON ap.digest=p.page_manifest
        """ if cold else ''
    admission_proof = cold and admission_proof
    copy_fields = """
        cp.transformation, cm.proof, ARRAY(
            SELECT ARRAY[name,digest] FROM copy_operation_files f
            WHERE (f.namespace,f.operation)=(o.namespace,o.id) ORDER BY name)
        """ if admission_proof else 'NULL,NULL,NULL'
    copy_joins = """
        LEFT JOIN copy_proof cp ON (cp.namespace,cp.operation)=(o.namespace,o.id)
        LEFT JOIN page_manifests cm ON cm.digest=cp.page_manifest
        """ if admission_proof else ''
    result = []
    for row in db.execute(f"""
        SELECT a.id,a.cover,a.explicit_nulls,{columns},a.work_result_status,d.work_result,d.identification_method,
            d.details,e.details,r.details,m.evidence,m.evaluation,m.outcome,m.method,m.evaluated_at,m.next_at,
            m.details,o.id,o.target,o.signature,o.status,{selected},s.residual,
            ARRAY(SELECT target FROM asset_origin l WHERE l.source=a.id ORDER BY position),
            ARRAY(SELECT ARRAY[slot,target] FROM asset_destinations t WHERE t.asset=a.id),
            {source_fields}, {copy_fields}
        FROM assets a
        LEFT JOIN asset_decision d ON d.asset=a.id
        LEFT JOIN asset_evidence e ON e.asset=a.id
        LEFT JOIN asset_retained r ON r.asset=a.id
        LEFT JOIN asset_metadata m ON m.asset=a.id
        LEFT JOIN asset_admission ad ON ad.asset=a.id
        LEFT JOIN copy_operations o ON (o.namespace,o.id)=('admission',ad.operation)
        LEFT JOIN reader_selections s ON s.digest=a.selection
        {source_joins} {copy_joins}
        """ + where, params):
        asset, cover, nulls, *fields = row
        record: dict[str, Any] = dict.fromkeys(nulls)
        record.update(zip(COLUMNS, fields[:len(COLUMNS)], strict=True))
        for name in COLUMNS:
            if record[name] is None and name not in nulls:
                del record[name]
        (status, work, identification_method, decisions, evidence, retained, metadata_evidence, evaluation, outcome, method,
         at, next_at, metadata, operation, target, signature, admission_status,
         *selection_fields, origins, destinations, source, pages, transformation, output_pages,
         manifest) = fields[len(COLUMNS):]
        for group_text in (decisions, evidence, retained, source):
            if group_text is not None:
                record.update(decode(group_text))
        if pages is not None:
            record['page_manifest'] = decode(pages)
        if work is not None:
            record['work_result'] = decode(work)
            if status is not None:
                record['work_result']['status'] = status
            if identification_method is not None:
                record['work_result']['identification_method'] = identification_method
            if status is not None or identification_method is not None:
                record['work_result'] = dict(sorted(record['work_result'].items()))
        if metadata is not None:
            stage = decode(metadata)
            for name, item in zip(METADATA, (metadata_evidence, evaluation, outcome, method, at, next_at), strict=True):
                if item is not None:
                    stage.setdefault(name, copy_records.date_text(item) if name in METADATA[-2:] else item)
            record['stage_metadata'] = dict(sorted(stage.items()))
        if operation is not None:
            admission = {'operation': operation, 'target': target, 'signature': signature, 'status': admission_status}
            if admission_proof:
                if transformation is None:
                    raise LibraryError('Missing committed transformation proof')
                admission.update(transformation=copy_records.restore_pages(transformation, output_pages), manifest=dict(manifest))
            record['admission'] = dict(sorted(admission.items()))
        if selection_fields[-1] is not None:
            record['reader_selection'] = selection.restore(tuple(selection_fields))
        record.update(sha256=asset, origins=origins)
        for slot, path in destinations:
            name, _, field = slot.partition('.')
            if field:
                record[name][field] = path
                record[name] = dict(sorted(record[name].items()))
            else:
                record[name] = path
        result.append((asset, dict(sorted(record.items())), cover))
    return result

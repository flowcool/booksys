"""SQL ownership of an admission and its recovery proof."""
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from library import reader_reference_index as selection
from library.codec import decode, encode, value_digest
from library.postgres import DeadlineConnection
from library.primitives import ADMISSION_ROOTS, LibraryError


COLUMNS = ('asset', 'kind', 'phase', 'target', 'signature', 'status', 'schema',
           'catalogue_revision', 'created_at', 'committed_at')
DATES = ('created_at', 'committed_at')
ADMISSION = ('target', 'signature', 'status', 'manifest', 'transformation')


def schema(db: DeadlineConnection) -> None:
    db.execute("""
        CREATE TABLE copy_operations(
            namespace TEXT COLLATE "C" NOT NULL CHECK(namespace='admission'),
            id TEXT COLLATE "C" NOT NULL,
            asset TEXT COLLATE "C" NOT NULL CHECK(asset ~ '^[0-9a-f]{64}$'),
            kind TEXT NOT NULL CHECK(kind='admission'),
            phase TEXT NOT NULL CHECK(phase IN (
                'intent','transforming','prepared','verified','published','committed','interrupted','capacity_aborted')),
            target TEXT NOT NULL CHECK(target ~ ('--' || asset || '--[0-9a-f]{12}$')),
            signature TEXT NOT NULL, status TEXT NOT NULL, schema BIGINT NOT NULL,
            catalogue_revision BIGINT, created_at TIMESTAMPTZ NOT NULL, committed_at TIMESTAMPTZ,
            previous_operation TEXT COLLATE "C" CHECK(previous_operation<>id),
            selection TEXT COLLATE "C" REFERENCES reader_selections(digest),
            proof_digest TEXT COLLATE "C", residual TEXT NOT NULL,
            CHECK(phase NOT IN ('prepared','verified','published','committed') OR proof_digest IS NOT NULL),
            PRIMARY KEY(namespace,id), UNIQUE(namespace,asset,id),
            FOREIGN KEY(namespace,asset,previous_operation) REFERENCES copy_operations(namespace,asset,id))
        """)
    for table, columns in (
        ('copy_intent', 'conflict TEXT NOT NULL'),
        ('copy_proof', 'transformation TEXT, aborted_partial_manifests TEXT, page_manifest TEXT COLLATE "C" REFERENCES page_manifests(digest)'),
        ('copy_operation_files', 'name TEXT NOT NULL, digest TEXT NOT NULL'),
    ):
        extra_key = ',name' if table == 'copy_operation_files' else ''
        db.execute(f"""
            CREATE TABLE {table}(
                namespace TEXT COLLATE "C" NOT NULL, operation TEXT COLLATE "C" NOT NULL, {columns},
                PRIMARY KEY(namespace,operation{extra_key}),
                FOREIGN KEY(namespace,operation) REFERENCES copy_operations(namespace,id) ON DELETE CASCADE)
            """)
    db.execute("""
        ALTER TABLE reader_selections
        ADD COLUMN namespace TEXT COLLATE "C" GENERATED ALWAYS AS ('admission'::text) STORED,
        ADD FOREIGN KEY(namespace,duplicate_of,default_operation)
            REFERENCES copy_operations(namespace,asset,id) DEFERRABLE INITIALLY DEFERRED
        """)
    db.execute('CREATE INDEX copy_proof_pages ON copy_proof(page_manifest)')
    db.execute('CREATE INDEX copy_operations_target ON copy_operations(target,namespace,id)')
    db.execute('CREATE INDEX copy_operations_previous ON copy_operations(namespace,asset,previous_operation)')
    db.execute('CREATE INDEX copy_operations_selection ON copy_operations(selection)')
    db.execute("""
        CREATE INDEX copy_operations_pending_classified ON copy_operations(namespace,created_at,id)
        WHERE status='classified' AND phase IN ('transforming','prepared','verified','published')
        """)
    db.execute("""
        CREATE TABLE asset_admission(
            asset TEXT COLLATE "C" PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
            operation TEXT COLLATE "C" NOT NULL,
            namespace TEXT COLLATE "C" GENERATED ALWAYS AS ('admission'::text) STORED,
            FOREIGN KEY(namespace,asset,operation) REFERENCES copy_operations(namespace,asset,id))
        """)


def date_parts(value: Any) -> tuple[datetime | None, Any]:
    """Keep the original spelling only when UTC ISO format would change it."""
    if value is None:
        return None, None
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise LibraryError('Expected a timestamp with a timezone')
    return date, None if date.astimezone(timezone.utc).isoformat() == value else value


def date_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def retain_pages(db: DeadlineConnection, value: dict[str, Any]) -> str | None:
    if 'page_manifest' not in value:
        return None
    raw = value['page_manifest']
    key = value_digest(raw)
    db.execute('INSERT INTO page_manifests VALUES (%s,%s) ON CONFLICT DO NOTHING', (key, encode(raw)))
    return key


def restore_pages(raw: str, pages: str | None) -> Any:
    value = decode(raw)
    if pages is not None:
        value['page_manifest'] = decode(pages)
    return dict(sorted(value.items()))


def manifest(db: DeadlineConnection, namespace: str, operation: str) -> dict[str, str]:
    return dict(db.execute('SELECT name,digest FROM copy_operation_files WHERE namespace=%s AND operation=%s',
                           (namespace, operation)))


def proof(raw: str, pages: str | None, expected: str) -> Any:
    value = restore_pages(raw, pages)
    if value_digest(value) != expected:
        raise LibraryError('Copy transformation proof digest mismatch')
    return value


def admission(db: DeadlineConnection, asset: str, operation: str, *, cold: bool = True) -> dict[str, Any] | None:
    row = db.execute("""
        SELECT o.target,o.signature,o.status,o.proof_digest
        FROM copy_operations o WHERE o.namespace='admission' AND o.asset=%s AND o.id=%s
            AND o.phase='committed'
        """, (asset, operation)).fetchone()
    if row is None:
        return None
    target, signature, status, expected = row
    value = {'operation': operation, 'target': target, 'signature': signature, 'status': status}
    if cold:
        raw = db.execute("SELECT p.transformation,m.proof FROM copy_proof p LEFT JOIN page_manifests m ON m.digest=p.page_manifest WHERE p.namespace='admission' AND operation=%s",
                         (operation,)).fetchone()
        if raw is None or raw[0] is None or expected is None:
            raise LibraryError('Missing committed transformation proof')
        value.update(manifest=manifest(db, 'admission', operation), transformation=proof(raw[0], raw[1], expected))
    return value


def records(db: DeadlineConnection, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    columns = ','.join('o.' + key for key in COLUMNS)
    selection_columns = ','.join('s.' + key for key in selection.COLUMNS)
    rows = db.execute(f"""
        SELECT o.namespace,o.id,{columns},o.previous_operation,o.selection,o.proof_digest,o.residual,
               i.conflict,p.transformation,p.aborted_partial_manifests,m.proof,{selection_columns},s.residual,
               ARRAY(SELECT ARRAY[name,digest] FROM copy_operation_files f
                     WHERE f.namespace=o.namespace AND f.operation=o.id ORDER BY name)
        FROM copy_operations o
        LEFT JOIN copy_intent i ON (i.namespace,i.operation)=(o.namespace,o.id)
        LEFT JOIN copy_proof p ON (p.namespace,p.operation)=(o.namespace,o.id)
        LEFT JOIN page_manifests m ON m.digest=p.page_manifest
        LEFT JOIN reader_selections s ON s.digest=o.selection
        """ + where, params)
    result = []
    for namespace, ident, *fields in rows:
        pivot = len(COLUMNS)
        previous, selected, expected, raw, conflict, transformation, aborted, pages = fields[pivot:pivot + 8]
        value = decode(raw)
        value['id'] = ident
        for key, item in zip(COLUMNS, fields[:pivot], strict=True):
            if item is not None:
                if value.get(key) is None:
                    value[key] = date_text(item) if key in DATES else item
        value['manifest'] = dict(fields[-1])
        if conflict is not None:
            value['conflict'] = decode(conflict)
        if previous is not None:
            value['previous'] = admission(db, value['asset'], previous)
            if value['previous'] is None:
                raise LibraryError('Previous admission is unavailable')
        if selected is not None:
            value['reader_selection'] = selection.restore(tuple(fields[pivot + 8:-1]))
        if expected is not None:
            if transformation is None:
                raise LibraryError('Missing transformation proof')
            value['transformation'] = proof(transformation, pages, expected)
        if aborted is not None:
            value['aborted_partial_manifests'] = decode(aborted)
        result.append(dict(sorted(value.items())))
    return result


def insert(db: DeadlineConnection, namespace: str, value: dict[str, Any]) -> None:
    """Insert a logical operation. Conversion loads previous owners first."""
    key = namespace, value['id']
    previous = value.get('previous')
    if previous is not None and encode(admission(db, value['asset'], previous['operation'])) != encode(previous):
        raise LibraryError('Previous admission differs from its operation')
    reserved = {*COLUMNS, 'id', 'previous', 'manifest', 'reader_selection', 'conflict',
                'transformation', 'aborted_partial_manifests'}
    residual = {name: item for name, item in value.items() if name not in reserved or (item is None and name != 'conflict')}
    fields = {name: value.get(name) for name in COLUMNS}
    for name in DATES:
        fields[name], spelling = date_parts(fields[name])
        if spelling is not None:
            residual[name] = spelling
    if type(value.get('asset')) is not str:
        raise LibraryError('Copy journal has unknown conflict scope')
    target_text = value.get('target')
    if not isinstance(target_text, str):
        raise LibraryError('Copy journal has unknown destination scope')
    target = PurePosixPath(target_text)
    if target.is_absolute() or '..' in target.parts or not target.parts or target.parts[0] != ADMISSION_ROOTS.get(value['status']):
        raise LibraryError('Copy journal has unknown destination scope')
    transform = value.get('transformation')
    selected = selection.retain(db, value.get('reader_selection'))
    db.execute(f"""
        INSERT INTO copy_operations(namespace,id,{','.join(COLUMNS)},previous_operation,selection,proof_digest,residual)
        VALUES ({','.join(['%s'] * (6 + len(COLUMNS)))})
        """, (*key, *fields.values(), previous['operation'] if previous else None, selected,
              value_digest(transform) if transform is not None else None, encode(residual)))
    if 'conflict' in value:
        db.execute('INSERT INTO copy_intent VALUES (%s,%s,%s)', (*key, encode(value['conflict'])))
    if transform is not None or 'aborted_partial_manifests' in value:
        retain_proof(db, key, value)
    db.cursor().executemany('INSERT INTO copy_operation_files VALUES (%s,%s,%s,%s)',
                           [(*key, name, sha) for name, sha in value['manifest'].items()])


def retain_proof(db: DeadlineConnection, key: tuple[str, str], operation: dict[str, Any]) -> None:
    transform = operation.get('transformation')
    pages = retain_pages(db, transform) if transform is not None else None
    partial = operation.get('aborted_partial_manifests')
    raw = encode({name: field for name, field in transform.items() if name != 'page_manifest'}) if transform is not None else None
    db.execute('INSERT INTO copy_proof VALUES (%s,%s,%s,%s,%s)',
               (*key, raw, encode(partial) if partial is not None else None, pages))


TRANSITIONS = {
    'intent': {'transforming', 'interrupted'},
    'transforming': {'prepared', 'interrupted', 'capacity_aborted', 'committed'},
    'prepared': {'verified', 'interrupted', 'committed'},
    'verified': {'published', 'interrupted', 'committed'},
    'published': {'committed', 'interrupted'},
}


def advance(db: DeadlineConnection, namespace: str, value: dict[str, Any], expected: str) -> None:
    key = namespace, value['id']
    if value['phase'] not in TRANSITIONS.get(expected, set()):
        raise LibraryError('Copy operation result conflict')
    phase = value['phase']
    transform = value.get('transformation')
    scope = (*key, expected, value['asset'], value['target'], value['signature'])
    predicate = '(namespace,id,phase,asset,target,signature)=(%s,%s,%s,%s,%s,%s)'
    if phase in ('prepared', 'committed'):
        row = db.execute(f'SELECT proof_digest FROM copy_operations WHERE {predicate} FOR UPDATE', scope).fetchone()
        if row is None:
            raise LibraryError('Copy operation result conflict')
        incoming = value_digest(transform) if transform is not None else None
        if row[0] is None:
            if incoming is None:
                raise LibraryError('Missing transformation proof')
            retain_proof(db, key, value)
            db.execute("UPDATE copy_operation_files SET digest=%s WHERE (namespace,operation)=(%s,%s) AND name='book.cbz'",
                       (value['manifest']['book.cbz'], *key))
            selected = selection.retain(db, value.get('reader_selection'))
        else:
            if incoming != row[0] or value['manifest'] != manifest(db, *key):
                raise LibraryError('Copy transformation proof changed')
            selected = None
        changed = db.execute(f"""
            UPDATE copy_operations SET phase=%s,committed_at=%s,proof_digest=%s,selection=coalesce(%s,selection)
            WHERE {predicate}
            """, (phase, value.get('committed_at'), incoming, selected, *scope))
    else:
        params: tuple[Any, ...] = (phase, *scope)
        if phase in ('verified', 'published'):
            predicate += ''' AND EXISTS (
                SELECT 1 FROM copy_operation_files f
                WHERE (f.namespace,f.operation)=(copy_operations.namespace,copy_operations.id)
                    AND f.name='book.cbz' AND f.digest=%s)'''
            params += (value['manifest']['book.cbz'],)
        changed = db.execute(f'UPDATE copy_operations SET phase=%s WHERE {predicate}', params)
    if changed.rowcount != 1:
        raise LibraryError('Copy operation result conflict')
    if phase == 'capacity_aborted' and 'aborted_partial_manifests' in value:
        retain_proof(db, key, value)

"""Fixed operational field contracts. Domain owners call these inside their transactions.

Payload bytes remain the compatibility/hash surface. The closed field maps below
are not an extension store: unknown keys remain evidence in their existing owner.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import math
import re
from typing import Any

from library.codec import encode
from library.postgres import DeadlineConnection
from library.primitives import LibraryError

# column, decoded path, PostgreSQL type. Nullable fields preserve their exact
# missing/null/container shape in the unchanged compatibility document.
T = 'TEXT'
B = 'BIGINT'
F = 'DOUBLE PRECISION'
Z = 'TIMESTAMPTZ'
BOOL = 'BOOLEAN'


def fields(names: str, kind: str = T) -> list[tuple[str, str, str]]:
    return [(name, name, kind) for name in names.split()]


PACKAGE = fields('name folder mirror_source') + fields('dest mirror_original_pid', B)
LINK = fields('name url input_folder') + fields('fid status size', B)
FIELDS: dict[str, list[tuple[str, str, str]]] = {
    'origins': fields('availability reason path reader_policy validation_policy decoder_readiness bundle_engine_policy '
        'parent_origin member parent_sha256 member_sha256 source_set_sha256')
        + fields('intake_attempts bundle_attempts size mtime_ns', B)
        + fields('intake_next_attempt bundle_next_attempt', F),
    'source_registry': fields('queue path kind cursor sha256') + [('native_queue', 'native.queue', T),
        ('last_scan', 'last_scan', Z), ('last_scan_order', 'last_scan', T)],
    'source_inputs': [(name, name, T) for name in ('kind', 'identity', 'original', 'registration_kind')],
    'collection_categories': fields('deep_page', B) + fields('last_cycle', Z),
    'collection_submissions': fields('operation_id status name primary_host') + fields('package_id', B),
    'collection_checkpoints': fields('schema busy_used repeat_count', B)
        + fields('cycle_id state request_ref phase wait_reason wait_origin last_invalid_ref')
        + fields('started_at budget_renews_at not_before', Z) + fields('review_block', BOOL)
        + [('remote_deadline_at', 'remote_deadline', Z), ('cleanup_at', 'cleanup_recovery.at', Z),
           ('cleanup_status', 'cleanup_recovery.status', T), ('cleanup_proof', 'cleanup_recovery.proof', T)],
    'routing_packages': fields('source name phase kind original_folder fallback_host attempt_name attempt_folder')
        + [('native_pid', 'pid', B)] + fields('original_destination original_order attempt_pid', B)
        + fields('created_at', Z),
    'retirement_acquisitions': fields('phase evidence_digest') + fields('release', BOOL)
        + fields('created_at confirmed_at', Z),
    'observed_packages': PACKAGE,
    'observed_links': LINK,
    'retired_packages': PACKAGE + [('native_pid', 'pid', B)],
    'retired_links': LINK,
    'provider_cache': fields('status') + fields('http_status', B) + fields('expires', F),
}
KEYS: dict[str, tuple[str, ...]] = {
    'origins': ('id',), 'source_registry': ('id',),
    'source_inputs': ('source', 'entity'), 'collection_categories': ('source',),
    'collection_submissions': ('source',),
    'collection_checkpoints': ('kind',), 'routing_packages': ('pid',),
    'retirement_acquisitions': ('source',), 'observed_packages': ('pid',),
    'observed_links': ('pid', 'position'), 'retired_packages': ('source', 'pid'),
    'retired_links': ('source', 'pid', 'position'),
    'provider_cache': ('namespace', 'url'),
}


def at(record: dict[str, Any], path: str) -> Any:
    value: Any = record
    for part in path.split('.'):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise LibraryError(f'Operational container is not a map: {path}')
        value = value.get(part)
    return value


def values(table: str, record: dict[str, Any]) -> tuple[Any, ...]:
    result: list[Any] = []
    for column, path, kind in FIELDS[table]:
        value = at(record, path)
        # These policy/readiness values are structured in some accepted writers.
        # Keep their full document and a typed equality digest, never stringify.
        if table == 'origins' and column.endswith(('policy', 'readiness')) and isinstance(value, (dict, list)):
            value = 'codec-sha256:' + hashlib.sha256(encode(value).encode()).hexdigest()
        if table == 'collection_checkpoints' and path == 'remote_deadline' and value == 'unrepresentable':
            value = None  # explicit remote_deadline_kind retains this blocking state
        if value is not None:
            valid = False
            if kind == T:
                valid = type(value) is str
            elif kind == B:
                valid = type(value) is int and -(2**63) <= value < 2**63
            elif kind == F:
                valid = type(value) in (int, float) and math.isfinite(value) and float(value) == value
            elif kind == BOOL:
                valid = type(value) is bool
            elif kind == Z:
                if type(value) is str:
                    try:
                        parsed = datetime.fromisoformat(value)
                        fraction=re.search(r'T\d{2}:\d{2}:\d{2}[.,](\d+)',value)
                        valid = parsed.tzinfo is not None and math.isfinite(parsed.timestamp()) and not (fraction and any(c!='0' for c in fraction[1][6:]))
                    except (ValueError, OverflowError):
                        pass
            if not valid:
                raise LibraryError(f'Incompatible operational value: {table}.{path} ({type(value).__name__})')
        result.append(value)
    return tuple(result)


def schema(db: DeadlineConnection) -> None:
    for table, columns in FIELDS.items():
        for column, _, kind in columns:
            db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
    db.execute('ALTER TABLE collection_checkpoints ADD COLUMN remote_deadline_kind TEXT')
    db.execute("CREATE INDEX collection_queued_package ON collection_submissions(package_id) WHERE status='queued'")
    db.execute("CREATE INDEX retirement_pending_release ON retirement_acquisitions(source) WHERE phase='deleting' AND release")
    db.execute('CREATE TABLE origin_destinations(origin TEXT COLLATE "C" NOT NULL REFERENCES origins(id) '
               'ON DELETE CASCADE,slot TEXT NOT NULL,target TEXT NOT NULL,PRIMARY KEY(origin,slot))')
    db.execute('CREATE INDEX origin_destinations_target ON origin_destinations(target,origin)')
    db.execute('CREATE TABLE origin_fingerprint(origin TEXT PRIMARY KEY REFERENCES origins(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,'
        'device BIGINT,inode BIGINT,size BIGINT,mtime_ns BIGINT,ctime_ns BIGINT)')
    db.execute('CREATE TABLE submission_links(source TEXT NOT NULL REFERENCES collection_submissions(source) ON DELETE CASCADE,'
        'role TEXT NOT NULL,position BIGINT NOT NULL,url TEXT NOT NULL,PRIMARY KEY(source,role,position))')
    db.execute('CREATE TABLE routing_members(pid TEXT NOT NULL REFERENCES routing_packages(pid) ON DELETE CASCADE,'
        'role TEXT NOT NULL,position BIGINT NOT NULL,member_key TEXT,payload TEXT NOT NULL,PRIMARY KEY(pid,role,position))')
    db.execute('CREATE INDEX routing_packages_source ON routing_packages(source,native_pid)')
    db.execute("DO $g$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='booksys_app') THEN "
         "GRANT SELECT,INSERT,UPDATE,DELETE ON asset_destinations,origin_destinations,asset_metadata,asset_admission,"
        "asset_decision,asset_evidence,asset_retained,asset_proof,page_manifests,reader_selections,copy_intent,copy_proof,"
        "origin_fingerprint,submission_links,routing_members,copy_operation_files TO booksys_app; END IF; END $g$")


def sync(db: DeadlineConnection, table: str, key: tuple[Any, ...], record: dict[str, Any]) -> None:
    """Keep one closed domain row and its queried children in the owner's transaction."""
    columns = FIELDS[table]
    where = ' AND '.join(name + '=%s' for name in KEYS[table])
    db.execute(f'UPDATE {table} SET ' + ','.join(column + '=%s' for column, _, _ in columns)
        + ' WHERE ' + where, (*values(table, record), *key))
    if table == 'collection_checkpoints':
        remote = record.get('remote_deadline')
        kind = 'none' if remote is None else 'unrepresentable' if remote == 'unrepresentable' else 'finite'
        db.execute('UPDATE collection_checkpoints SET remote_deadline_kind=%s WHERE kind=%s', (kind, key[0]))
    if table == 'origins':
        db.execute('DELETE FROM origin_destinations WHERE origin=%s', key)
        for slot in ('target', 'destination', 'publication.target', 'admission.target', 'provisional.target'):
            target = at(record, slot)
            if target is not None:
                if type(target) is not str:
                    raise LibraryError(f'Incompatible destination: origins.{slot}')
                db.execute('INSERT INTO origin_destinations VALUES (%s,%s,%s)', (key[0], slot, target))
        db.execute('DELETE FROM origin_fingerprint WHERE origin=%s', key)
        fingerprint = record.get('fingerprint')
        if isinstance(fingerprint, list) and len(fingerprint) == 5 and all(type(v) is int and -(2**63) <= v < 2**63 for v in fingerprint):
            db.execute('INSERT INTO origin_fingerprint VALUES (%s,%s,%s,%s,%s,%s)', (*key, *fingerprint))
        elif fingerprint is not None and not isinstance(fingerprint, str):
            raise LibraryError('Incompatible operational value: origins.fingerprint')
    elif table == 'collection_submissions':
        db.execute('DELETE FROM submission_links WHERE source=%s', key)
        for role in ('links', 'all_links', 'primary_links'):
            links = record.get(role, [])
            if not isinstance(links, list) or any(type(link) is not str for link in links):
                raise LibraryError(f'Incompatible submission links: {role}')
            for position, url in enumerate(links):
                db.execute('INSERT INTO submission_links VALUES (%s,%s,%s,%s)', (*key, role, position, url))
    elif table == 'routing_packages':
        db.execute('DELETE FROM routing_members WHERE pid=%s', key)
        for role in ('primary_links', 'fallback_links', 'original_files', 'attempt_files', 'input_folders', 'files'):
            members = record.get(role, [])
            if not isinstance(members, (list, dict)):
                raise LibraryError(f'Incompatible routing members: {role}')
            entries = members.items() if isinstance(members, dict) else enumerate(members)
            for position, (member_key, value) in enumerate(entries):
                db.execute('INSERT INTO routing_members VALUES (%s,%s,%s,%s,%s)',
                    (*key, role, position, str(member_key) if isinstance(members,dict) else None, encode(value)))

def compose(table: str, record: dict[str,Any], scalars: tuple[Any,...]) -> dict[str,Any]:
    """Read canonical scalars while retaining exact codec presence/date shapes.

    A disagreement is corruption, not an independent JSON edit to accept. Date
    strings and structured policy evidence retain their original representation.
    """
    for (column,path,kind), expected, stored in zip(FIELDS[table],values(table,record),scalars,strict=True):
        comparable=datetime.fromisoformat(expected) if expected is not None and kind==Z else expected
        if comparable != stored:
            raise LibraryError(f'Operational consistency mismatch: {table}.{column}')
        parts=path.split('.')
        parent=record
        for part in parts[:-1]:
            if not isinstance(parent.get(part),dict):
                break
            parent=parent[part]
        else:
            leaf=parts[-1]
            if leaf in parent and kind!=Z and path!='remote_deadline' and not (table=='source_registry' and column=='last_scan_order'):
                original=parent[leaf]
                if original is None or type(original) in (str,bool,int,float):
                    # SQL float does not erase an original integer's codec type.
                    parent[leaf]=int(stored) if type(original) is int and stored is not None else stored
    return record


def records(db: DeadlineConnection, table: str, suffix: str = '', params: tuple[Any,...] = ()) -> list[tuple[Any,...]]:
    """Closed operational owners' reads. Callers provide only fixed SQL clauses."""
    from library.codec import decode
    keys=KEYS[table]
    raw='binding' if table=='source_inputs' else 'payload'
    columns=','.join((*keys,raw,*(name for name,_,_ in FIELDS[table])))
    result=[]
    for row in db.execute(f'SELECT {columns} FROM {table} '+suffix,params):
        value=decode(row[len(keys)]) if row[len(keys)] is not None else {}
        compose(table,value,row[len(keys)+1:])
        result.append((*row[:len(keys)],value))
    if table=='collection_submissions' and result:
        children: dict[tuple[Any,...],list[Any]] = {}
        if len(result) <= 100:
            # Even a bounded page can make ANY choose a full read of submission_links.
            links = '''
                SELECT link.source,link.role,link.position,link.url FROM unnest(%s::text[]) AS selected(source)
                CROSS JOIN LATERAL (
                    SELECT source,role,position,url FROM submission_links
                    WHERE source=selected.source ORDER BY role,position
                ) link
                '''
        else:
            links = 'SELECT source,role,position,url FROM submission_links WHERE source=ANY(%s) ORDER BY source,role,position'
        for source,role,position,url in db.execute(links, ([row[0] for row in result],)):
            children.setdefault((source,role),[]).append(url)
        for source,record in result:
            for role in ('links','all_links','primary_links'):
                if role in record:
                    child=children.get((source,role),[])
                    if child!=record[role]:
                        raise LibraryError(f'Operational consistency mismatch: submission_links.{role}')
                    record[role]=child
    elif table=='routing_packages' and result:
        members: dict[tuple[Any,...],list[tuple[Any,Any]]] = {}
        for pid,role,position,member_key,payload in db.execute('SELECT pid,role,position,member_key,payload FROM routing_members WHERE pid=ANY(%s) ORDER BY pid,role,position',([row[0] for row in result],)):
            members.setdefault((pid,role),[]).append((member_key,decode(payload)))
        for pid,record in result:
            for role in ('primary_links','fallback_links','original_files','attempt_files','input_folders','files'):
                if role in record:
                    items=members.get((pid,role),[])
                    routing_child=dict(items) if isinstance(record[role],dict) else [value for _,value in items]
                    if encode(routing_child)!=encode(record[role]):
                        raise LibraryError(f'Operational consistency mismatch: routing_members.{role}')
                    record[role]=routing_child
    return result

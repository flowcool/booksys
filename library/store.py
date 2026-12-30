"""Entity-oriented catalogue. Files and external effects stay outside transactions."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
import copy
from dataclasses import field
import base64
import hashlib
import json
import os
import re
from pathlib import Path
from psycopg import sql
import tempfile
import time
from typing import Any, TYPE_CHECKING
from datetime import datetime

if TYPE_CHECKING:
    from library.stage_tasks import Obligation
    from library.operational_state import OperationalCompletion

from library.primitives import CatalogState, LibraryError, TABLES, empty, sync_dir, validate
from library.codec import decode, encode
from library.postgres import Database, DeadlineConnection, guards
from library import asset_records, copy_records
from library.operational_fields import FIELDS, compose, sync
from library.reader_identity import install as install_reader_identity
from library.reader_reference_index import DEFAULT_IN_USE_SQL


from library.stage_model import Change as Change, PreparedResult as PreparedResult, SourceProgress as SourceProgress


RELATIONS = {'asset_origin': ('assets', 'origins'), 'origin_parent': ('origins', 'origins')}

_TRACED_AT: dict[str, float] = {}


def _trace_full_read(what: str) -> None:
    """Name the caller of a full catalogue read, at most once a minute per process (profiling the whole-table reads)."""
    import time
    import traceback
    now = time.monotonic()
    if now - _TRACED_AT.get(what, -60.0) < 60:
        return
    _TRACED_AT[what] = now
    frames = [f'{f.filename.rsplit("/", 1)[-1]}:{f.name}:{f.lineno}' for f in traceback.extract_stack()[:-1]
              if '/library/' in f.filename or '/booksys_core/' in f.filename][-8:]
    import sys
    # A plain line, not a diagnostic event: the event schema is closed and carries no free text.
    sys.stderr.write(f'full_catalogue_read what={what} caller={">".join(frames)}\n')


ORIGIN_COLUMNS = ('source_ref', 'pid', 'fid', 'asset_id', 'state')
QUERY_COLUMNS = {'assets': {*asset_records.ASSET_COLUMNS, 'identity_status', 'work_result_status'}, 'origins': set(ORIGIN_COLUMNS)}
ACTIONS = ('identify', 'admit', 'publish', 'retire')
CLASSIFIED_JOINS = """
    FROM assets a JOIN asset_admission p ON p.asset=a.id
    JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
"""
CLASSIFIED_FILTER = """
    WHERE a.technical_status='validated' AND a.identity_status='identified'
        AND (%s OR a.disposition IS NULL OR a.disposition NOT IN ('exclude','defer'))
        AND o.status='classified' AND o.phase='committed'
    ORDER BY o.created_at, a.id
"""
CLASSIFIED_PROJECTION = "a.id, coalesce(nullif(a.edition,''), d.details::json #>> '{identity,edition}'), a.reader_identity"
CLASSIFIED_DECISION_JOIN = " LEFT JOIN asset_decision d ON d.asset=a.id "
CLASSIFIED_WORKS_SQL = f"SELECT {CLASSIFIED_PROJECTION} {CLASSIFIED_JOINS} {CLASSIFIED_DECISION_JOIN} {CLASSIFIED_FILTER}"


def schema(db: DeadlineConnection) -> None:
    db.execute('CREATE TABLE meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
               'authority_id TEXT COLLATE \"C\" NOT NULL, schema_version INTEGER NOT NULL, global_revision BIGINT NOT NULL, '
               'imported_source_digest TEXT COLLATE \"C\" NOT NULL, ledger TEXT COLLATE \"C\" NOT NULL, case_scope_revision INTEGER NOT NULL DEFAULT 0, '
               'ready INTEGER NOT NULL DEFAULT 0, source_semantic TEXT COLLATE \"C\" NOT NULL, '
               'required_runtime TEXT COLLATE \"C\" NOT NULL, created_at TEXT COLLATE \"C\" NOT NULL)')
    db.execute('CREATE TABLE attachments (digest TEXT COLLATE "C" PRIMARY KEY, encoding TEXT COLLATE "C" NOT NULL, '
               'original_length INTEGER NOT NULL, relative_path TEXT COLLATE "C" NOT NULL)')
    db.execute("""
        CREATE TABLE origins (
            id TEXT COLLATE "C" PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT COLLATE "C" NOT NULL,
            source_ref TEXT COLLATE "C", pid BIGINT, fid BIGINT, asset_id TEXT COLLATE "C", state TEXT COLLATE "C")
        """)
    db.execute('CREATE INDEX origins_revision ON origins(revision,id)')
    for column in ('source_ref', 'pid', 'fid', 'asset_id'):
        db.execute(f'CREATE INDEX origins_{column} ON origins({column},id)')
    db.execute("""
        CREATE TABLE origin_parent(
            source TEXT COLLATE "C" PRIMARY KEY REFERENCES origins(id) DEFERRABLE INITIALLY DEFERRED,
            target TEXT COLLATE "C" NOT NULL REFERENCES origins(id) DEFERRABLE INITIALLY DEFERRED)
        """)
    db.execute('CREATE INDEX origin_parent_target ON origin_parent(target,source)')
    asset_schema(db)


def asset_schema(db: DeadlineConnection) -> None:
    asset_records.schema(db)
    db.execute('CREATE INDEX assets_revision ON assets(revision,id)')
    db.execute("""
        CREATE TABLE asset_origin(
            source TEXT COLLATE "C" NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
            position BIGINT NOT NULL, target TEXT COLLATE "C" NOT NULL REFERENCES origins(id)
                DEFERRABLE INITIALLY DEFERRED,
            PRIMARY KEY(source,position), UNIQUE(source,target))
        """)
    db.execute('CREATE INDEX asset_origin_target ON asset_origin(target,source)')
    copy_records.schema(db)



class Store:
    def __init__(self, directory: Path, *, authority: str, database: Database | None = None):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', authority):
            raise LibraryError('Invalid catalogue authority')
        if directory.is_symlink():
            raise LibraryError('Catalogue directory must not be a symlink')
        self.directory = directory.resolve()
        self._database = database or Database.configured(self.directory)
        from library.media_paths import media_root
        self.payloads = media_root('BOOKSYS_ATTACHMENT_ROOT', self.directory/'catalogue/payloads')
        self.authority = authority
        self._classified_identities: dict[str, tuple[int, dict[str, Any]]] = {}

    @classmethod
    def create(cls, directory: Path, *, database: Database, authority: str,
               state: dict[str, Any], source_digest: str = '', semantic: str = '',
               import_identity: dict[str,Any] | None = None,
               operations: Iterable[dict[str, Any]] = ()) -> Store:
        """Explicit empty-target initialization for import and isolated fixtures."""
        validate(state)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        store = cls(directory, authority=authority, database=database)
        store.payloads.mkdir(mode=0o700,parents=True,exist_ok=True)
        with database.connection(write=True) as db:
            db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(database.schema)))
            schema(db)
            db.execute('INSERT INTO meta VALUES (1,%s,3,%s,%s,%s,%s,%s,%s,%s,%s)',
                       (authority,state['revision'],source_digest,encode(state['ledger']),
                        import_identity['source_meta']['case_scope_revision'] if import_identity else 0,
                        int(import_identity is None),semantic,'postgresql>=18.6',datetime.now().isoformat()))
            db.execute('CREATE TABLE conflict_guards(key TEXT COLLATE \"C\" PRIMARY KEY)')
            from library.postgres import guard_schema
            guard_schema(db,database.schema)
            db.execute('CREATE TABLE source_registry(id TEXT COLLATE \"C\" PRIMARY KEY,payload TEXT COLLATE \"C\" NOT NULL)')
            db.execute('CREATE TABLE source_inputs(source TEXT COLLATE \"C\" NOT NULL REFERENCES source_registry(id), '
                       'entity TEXT COLLATE \"C\" NOT NULL,input_revision TEXT COLLATE \"C\" NOT NULL,method TEXT COLLATE \"C\" NOT NULL,guard TEXT COLLATE \"C\" NOT NULL, '
                       'progress TEXT COLLATE \"C\",binding TEXT COLLATE \"C\",PRIMARY KEY(source,entity))')
            from library.operational_state import schema as operational_schema
            operational_schema(db)
            from library.operational_fields import schema as fields_schema
            fields_schema(db)
            from library.reading_journal import create as reading_schema
            reading_schema(db, database.schema)
            db.execute("""
                CREATE INDEX origins_external_reopen ON origins(id)
                WHERE availability IN ('pending','rejected') AND parent_origin IS NULL AND source_ref LIKE 'external:%'
                """)
            install_reader_identity(db)
            for operation in operations:
                copy_records.insert(db, 'admission', operation)
            for kind in TABLES:
                for ident, record in state[kind].items():
                    store._validate_record(kind, ident, record)
                    store._write(db, kind, ident, state['revision'], *store.prepare(record))
                    store._relations(db, kind, ident, record)
            for ident, record in state['origins'].items():
                store._validate_links(db, 'origins', ident, record)
        from library.stage_tasks import StageTasks
        StageTasks.upgrade(store, importing=import_identity is not None)
        from library.versioned import install
        install(database)
        return store

    def verify(self, db: DeadlineConnection, *, importing: bool = False) -> tuple[int, list[str]]:
        """Authority, schema and ledger head. Returns (global_revision, ledger)."""
        row = db.execute('SELECT authority_id,schema_version,global_revision,ledger,ready,required_runtime '
                         'FROM meta WHERE singleton=1').fetchone()
        if row and row[1] != 3:
            raise LibraryError(f'Catalogue schema mismatch: expected 3, found {row[1]}')
        if (not row or row[0] != self.authority or row[4] not in ((0,1) if importing else (1,))
                or row[5] != 'postgresql>=18.6'):
            raise LibraryError('Catalogue authority or schema mismatch')
        ledger = decode(row[3])
        if not isinstance(ledger, list) or len(set(ledger)) != len(ledger):
            raise LibraryError('Invalid catalogue ledger head')
        return int(row[2]), ledger

    def check(self, db: DeadlineConnection, *, importing: bool = False) -> tuple[int, list[str]]:
        return self.verify(db, importing=importing)

    def _freshness(self, db: DeadlineConnection) -> str:
        return hashlib.sha256(encode([self.authority, self.verify(db)[0]]).encode()).hexdigest()

    @property
    def revision(self) -> int:
        with self._database.connection() as db:
            return self.check(db)[0]

    def polled_revision(self) -> int:
        """Change detection for pollers: up to one second old."""
        now = time.monotonic()
        seen = getattr(self, '_revision_seen', None)
        if seen is not None and now - seen[0] < 1.0:
            return int(seen[1])
        value = self.revision
        self._revision_seen = (now, value)
        return value

    def _attachment(self, value: str) -> str:
        data = value.encode('utf-8')
        ident = hashlib.sha256(data).hexdigest()
        self.payloads.mkdir(mode=0o700, exist_ok=True)
        if self.payloads.is_symlink() or self.payloads.stat().st_mode & 0o077:
            raise LibraryError('Invalid payload directory')
        target = self.payloads / ident
        if target.exists():
            if target.is_symlink() or target.read_bytes() != data:
                raise LibraryError('Attachment digest mismatch')
            return ident
        fd, name = tempfile.mkstemp(dir=self.payloads, prefix='.payload-')
        temporary = Path(name)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.link(temporary, target)
            sync_dir(self.payloads)
        finally:
            temporary.unlink()
        return ident

    def prepare(self, record: dict[str, Any], *, cover_reference: str | None = None
                ) -> tuple[dict[str, Any], str | None, dict[str, int]]:
        payload = dict(record)
        cover = payload.get('cover')
        if isinstance(cover, str) and cover:
            ident = self._attachment(cover)
            del payload['cover']
            return payload, ident, {ident: len(cover.encode('utf-8'))}
        return payload, cover_reference, {}

    def _write(self, db: DeadlineConnection, kind: str, ident: str, revision: int,
               record: dict[str, Any], cover: str | None, attachments: dict[str, int]) -> None:
        for aid, length in attachments.items():
            db.execute('INSERT INTO attachments VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                       (aid, 'utf8-legacy-cover', length, 'payloads/' + aid))
        if kind == 'assets':
            asset_records.write(db, ident, revision, record, cover)
        else:
            envelope = {'record': record, **({'cover': cover} if cover is not None else {})}
            asset_records.put(db, 'origins', 'id,revision,payload,source_ref,pid,fid,asset_id,state', 'id',
                (ident, revision, encode(envelope), record['source'], record['pid'], record['fid'],
                 record.get('asset') or record.get('sha256'), record.get('state') or record.get('availability')))
            sync(db, kind, (ident,), record)

    def restore(self, payload: str, *, media: bool = True) -> dict[str, Any]:
        value = decode(payload)
        return self._media(value['record'], value.get('cover') if media else None)

    def _media(self, record: dict[str, Any], cover: str | None) -> dict[str, Any]:
        if cover is not None:
            if not isinstance(cover, str) or len(cover) != 64 or any(c not in '0123456789abcdef' for c in cover):
                raise LibraryError('Invalid attachment reference')
            path = self.payloads / cover
            if path.is_symlink():
                raise LibraryError('Unsafe attachment')
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != cover:
                raise LibraryError('Attachment digest mismatch')
            record['cover'] = data.decode('utf-8')
        return record

    @staticmethod
    def _rows(db: DeadlineConnection, kind: str, where: str, params: tuple[Any, ...] = (),
              *, cold: bool = True, admission_proof: bool = True) -> list[tuple[str, dict[str, Any], str | None]]:
        if kind == 'assets':
            return asset_records.rows(db, where, params, cold=cold, admission_proof=admission_proof)
        columns = ','.join('a.' + name for name, _, _ in FIELDS['origins'])
        rows = []
        for ident, payload, *fields in db.execute(f'SELECT a.id,a.payload,{columns} FROM origins a ' + where, params):
            envelope = decode(payload)
            rows.append((ident, compose('origins', envelope['record'], tuple(fields)), envelope.get('cover')))
        return rows

    def get(self, kind: str, ident: str, *, media: bool = True, cold: bool = True) -> dict[str, Any] | None:
        self._kind(kind)
        with self._database.connection() as db:
            self.verify(db)
            rows = self._rows(db, kind, 'WHERE a.id=%s', (ident,), cold=cold)
            return self._media(rows[0][1], rows[0][2] if media else None) if rows else None

    def get_many(self, kind: str, ids: list[str], *, media: bool = True, cold: bool = True) -> dict[str, dict[str, Any]]:
        self._kind(kind)
        with self._database.connection() as db:
            self.verify(db)
            return {key: self._media(record, cover if media else None) for key, record, cover in
                    self._rows(db, kind, 'WHERE a.id=ANY(%s)', (ids,), cold=cold)}

    def ids(self, kind: str) -> list[str]:
        self._kind(kind)
        with self._database.connection() as db:
            self.verify(db)
            return [row[0] for row in db.execute(f'SELECT id FROM {kind} ORDER BY id')]

    def external_folder_origins(self, prefix: str) -> list[tuple[str, dict[str, Any]]]:
        """Read at most two origins to verify a historical single-file folder."""
        if not prefix.startswith('external:') or not prefix.endswith('/'):
            raise LibraryError('Invalid external origin folder prefix')
        with self._database.connection() as db:
            self.verify(db)
            # The source_ref index uses C collation. '0' sorts immediately after '/'.
            rows = db.execute('SELECT id,payload FROM origins WHERE source_ref >= %s AND source_ref < %s '
                              'ORDER BY source_ref,id LIMIT 2', (prefix, prefix[:-1] + '0')).fetchall()
        return [(oid, self.restore(payload, media=False)) for oid, payload in rows]

    def telegram_assets(self, scopes: Iterable[str]) -> list[str]:
        """List the files received from these Telegram feeds, including bundle members."""
        from library.telegram_paths import ARCHIVE_PREFIX, SCOPES

        keys: set[str] = set()
        with self._database.connection() as db:
            self.verify(db)
            for scope in scopes:
                # Both ranges use the source_ref index. A bundle member keeps the source of its bundle.
                # The caller checks the receipt.
                folder, channel = f'external:{ARCHIVE_PREFIX}{scope}', f'external:booksys/telegram/{SCOPES[scope][0]}'
                keys.update(row[0] for row in db.execute(
                    'SELECT asset_id FROM origins WHERE asset_id IS NOT NULL AND '
                    '(source_ref >= %s AND source_ref < %s OR source_ref >= %s AND source_ref < %s)',
                    (folder + '/', folder + '0', channel + '_', channel + '`')))
        return sorted(keys)

    def registered_intake_origin(self, oid: str) -> dict[str, Any] | None:
        """Read both durable effects of external intake registration in one snapshot."""
        with self._database.connection() as db:
            self.verify(db)
            row = db.execute("SELECT o.payload FROM origins o JOIN work_items w "
                             "ON w.stage='intake' AND w.item=%s WHERE o.id=%s",
                             ('external-' + oid, oid)).fetchone()
        return self.restore(row[0], media=False) if row else None

    def external_intake_reopens(self, *, reader_policy: str, decoder_readiness: str,
                                input_revision: str, limit: int) -> list[str]:
        """Find direct external refusals that still need work for this reader setup."""
        with self._database.connection() as db:
            self.verify(db)
            rows = db.execute("""
                SELECT o.id FROM origins o
                WHERE o.availability IN ('pending', 'rejected') AND o.source_ref LIKE 'external:%%'
                  AND o.parent_origin IS NULL
                  AND (COALESCE(o.validation_policy, o.reader_policy) <> %s OR o.decoder_readiness <> %s)
                  AND NOT EXISTS (SELECT 1 FROM work_items w WHERE w.stage='intake'
                                  AND w.item='external-' || o.id AND w.input_rev=%s)
                ORDER BY o.id LIMIT %s
                """, (reader_policy, decoder_readiness, input_revision, limit)).fetchall()
            return [row[0] for row in rows]

    def page(self, kind: str, *, filters: dict[str, Any] | None = None,
             cursor: str | None = None, limit: int = 50, media: bool = False) -> dict[str, Any]:
        self._kind(kind)
        filters = filters or {}
        if type(limit) is not int or not 1 <= limit <= 100 or set(filters) - QUERY_COLUMNS[kind]:
            raise LibraryError('Invalid catalogue query')
        shape = hashlib.sha256(encode([kind, filters]).encode()).hexdigest()
        after = ''
        token = None
        if cursor is not None:
            try:
                if len(cursor) > 2048:
                    raise ValueError('cursor bound')
                token = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
                if set(token) != {'revision', 'shape', 'after'} or token['shape'] != shape or type(token['after']) is not str:
                    raise ValueError('cursor shape')
                after = token['after']
            except (ValueError, TypeError, KeyError) as exc:
                raise LibraryError('Invalid catalogue cursor') from exc
        with self._database.connection() as db:
            revision, _ = self.check(db)
            freshness = self._freshness(db)
            if token is not None and token['revision'] != freshness:
                raise LibraryError('Stale catalogue cursor')
            conditions = ['a.id>%s'] + ['a.' + column + (' IS NULL' if filters[column] is None else '=%s') for column in sorted(filters)]
            rows = self._rows(db, kind, 'WHERE ' + ' AND '.join(conditions) + ' ORDER BY a.id LIMIT %s',
                              (after, *(filters[key] for key in sorted(filters) if filters[key] is not None), limit + 1))
            items = [{'id': key, 'record': self._media(record, cover if media else None)}
                     for key, record, cover in rows[:limit]]
            next_cursor = base64.urlsafe_b64encode(json.dumps({'revision': freshness, 'shape': shape,
                'after': items[-1]['id']}).encode()).decode() if len(rows) > limit else None
            return {'revision': revision, 'items': items, 'cursor': next_cursor}

    def changed_ids(self, kind: str, since_revision: int) -> list[str]:
        """Ids written after a catalogue revision: a commit at revision R stamps its rows R+1."""
        self._kind(kind)
        with self._database.connection() as db:
            self.verify(db)
            return [row[0] for row in db.execute(f'SELECT id FROM {kind} WHERE revision > %s ORDER BY id', (since_revision,))]

    def classified_works(self, *, include_excluded: bool = False) -> list[tuple[str, dict[str, Any]]]:
        """Read the stored identity projection in publication order."""
        with self._database.connection() as db:
            self.verify(db)
            rows = db.execute(CLASSIFIED_WORKS_SQL, (include_excluded,)).fetchall()
        return [(key, {'edition': edition, 'work_result': result}) for key, edition, result in rows]

    def classified_identities(self, *, include_excluded: bool = False) -> list[tuple[str, dict[str, Any]]]:
        """Read identities in publication order; returned identities are shared and read-only."""
        from library.reader_selection import identity

        with self._database.connection() as db:
            self.verify(db)
            revisions = dict(db.execute(f'SELECT a.id, a.revision {CLASSIFIED_JOINS} {CLASSIFIED_FILTER}',
                                        (include_excluded,)).fetchall())
            identities = {}
            missing = []
            for key, revision in revisions.items():
                entry = self._classified_identities.get(key)
                if entry is not None and entry[0] == revision:
                    identities[key] = entry[1]
                else:
                    missing.append(key)
            if missing:
                rows = db.execute(f'SELECT {CLASSIFIED_PROJECTION} FROM assets a {CLASSIFIED_DECISION_JOIN}'
                                  'WHERE a.id = ANY(%s)', (missing,)).fetchall()
                for key, edition, result in rows:
                    value = identity({'edition': edition, 'work_result': result})
                    self._classified_identities[key] = revisions[key], value
                    identities[key] = value
        return [(key, identities[key]) for key in revisions]

    def default_in_use(self, key: str) -> bool:
        with self._database.connection() as db:
            self.verify(db)
            return db.execute(DEFAULT_IN_USE_SQL, (key,)).fetchone() is not None

    def scan_ids(self, kind: str, *, after: str = '', limit: int = 100) -> list[str]:
        """Read the next page of current IDs for a resumable discovery pass."""
        self._kind(kind)
        if not 1 <= limit <= 256:
            raise LibraryError('Invalid discovery page')
        with self._database.connection() as db:
            self.verify(db)
            return [row[0] for row in db.execute(
                f'SELECT id FROM {kind} WHERE id>%s ORDER BY id LIMIT %s', (after, limit))]

    def scan(self, kind: str, *, after: str = '', limit: int = 100,
             filters: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
        """Bounded key scan for periodic discovery; a new pass covers insertions.

        Each page is current. Unrelated writes do not invalidate the cursor.
        Business work must still prepare and verify its own relevant closure.
        """
        self._kind(kind)
        filters = filters or {}
        if not 1 <= limit <= 256 or set(filters) - QUERY_COLUMNS[kind]:
            raise LibraryError('Invalid discovery page')
        conditions = ['a.id>%s'] + ['a.' + column + (' IS NULL' if filters[column] is None else '=%s') for column in sorted(filters)]
        with self._database.connection() as db:
            self.verify(db)
            return [(key, record) for key, record, _ in self._rows(
                db, kind, 'WHERE ' + ' AND '.join(conditions) + ' ORDER BY a.id LIMIT %s',
                (after, *(filters[key] for key in sorted(filters) if filters[key] is not None), limit))]

    def discovery_set(self, key: str) -> dict[str, Any]:
        from library.content_screen import excluded, linked_origins, matches
        with self._database.connection() as db:
            state = self.working_set('identify', {'assets': [key]}, media=False, _db=db, admission_proof=False)
            asset = state['assets'].get(key)
            if asset and asset.get('admission') and not excluded(asset) and matches(asset, linked_origins(state, key)):
                # The screen hashes the entire asset before recording a protective exclusion.
                asset['admission'] = copy_records.admission(db, key, asset['admission']['operation'])
            return state

    def working_set(self, action: str, refs: dict[str, list[str]], *, media: bool = True,
                    _db: DeadlineConnection | None = None, admission_proof: bool = True,
                    _payloads: dict[str, dict[str, tuple[str, dict[str, Any]]]] | None = None) -> dict[str, Any]:
        """Resolve relation closure in a consistent snapshot, with exact legacy media.

        """
        if action not in ACTIONS:
            raise LibraryError('Unknown catalogue action')
        for kind in refs:
            self._kind(kind)
        with (nullcontext(_db) if _db is not None else self._database.connection()) as db:
            revision, ledger = self.check(db)
            state = CatalogState(empty(), self.was_classified)
            state.update(revision=revision, ledger=ledger)
            pending = [(kind, ident) for kind, ids in refs.items() for ident in ids]
            visited: set[tuple[str, str]] = set()
            while pending:
                kind, ident = pending.pop()
                if (kind, ident) in visited:
                    continue
                visited.add((kind, ident))
                rows = self._rows(db, kind, 'WHERE a.id=%s', (ident,), admission_proof=admission_proof)
                if not rows:
                    continue
                _, record, cover = rows[0]
                if _payloads is not None and not media:
                    envelope = {'record': record, **({'cover': cover} if cover is not None else {})}
                    _payloads.setdefault(kind, {})[ident] = (encode(envelope), envelope)
                if media:
                    self._media(record, cover)
                state[kind][ident] = record
                for name, (source, target) in RELATIONS.items():
                    if source == kind:
                        pending.extend((target, value[0]) for value in
                                       db.execute(f'SELECT target FROM {name} WHERE source=%s', (ident,)))
                    if target == kind and (action in ('identify', 'admit', 'publish', 'retire') or name == 'asset_origin'):
                        pending.extend((source, value[0]) for value in
                                       db.execute(f'SELECT source FROM {name} WHERE target=%s', (ident,)))
            return state

    def was_classified(self, key: str) -> bool:
        """Whether a private copy of this file ever entered the classified collection."""
        with self._database.connection() as db:
            return db.execute("""SELECT 1 FROM copy_operations WHERE namespace='admission' AND asset=%s
                                 AND phase='committed' AND status<>'holding' LIMIT 1""", (key,)).fetchone() is not None

    @staticmethod
    def _kind(kind: str) -> None:
        if kind not in TABLES:
            raise LibraryError('Unknown catalogue entity kind')

    def export(self) -> dict[str, Any]:
        """Explicit audit/recovery operation. Ordinary callers use get/page/commit."""
        _trace_full_read('export')
        with self._database.connection() as db:
            revision, ledger = self.check(db)
            state = empty()
            state.update(revision=revision, ledger=ledger)
            for kind in TABLES:
                state[kind] = {ident: self._media(record, cover) for ident, record, cover in
                               self._rows(db, kind, 'ORDER BY a.id')}
            validate(state)
            return state

    def semantic_digest(self) -> str:
        result = hashlib.sha256()
        def add(value: Any) -> None:
            raw = encode(value).encode()
            result.update(len(raw).to_bytes(8, 'big'))
            result.update(raw)
        with self._database.connection() as db:
            revision, ledger = self.check(db)
            add({'schema': 1, 'revision': revision, 'ledger': ledger})
            for kind in TABLES:
                add(kind)
                after = ''
                while rows := self._rows(db, kind, 'WHERE a.id>%s ORDER BY a.id LIMIT 128', (after,)):
                    for ident, record, cover in rows:
                        add([ident, self._media(record, cover)])
                    after = rows[-1][0]
        return result.hexdigest()

    def audit(self) -> None:
        with self._database.connection() as db:
            self.verify(db)
            db.execute('SET CONSTRAINTS ALL IMMEDIATE')
            state = empty()
            covers: list[str] = []
            for ident, record, cover in self._rows(db, 'assets', 'ORDER BY a.id', cold=False):
                state['assets'][ident] = record
                if cover is not None:
                    covers.append(cover)
            for ident, payload in db.execute('SELECT id,payload FROM origins ORDER BY id'):
                envelope = decode(payload)
                state['origins'][ident] = envelope['record']
                if 'cover' in envelope:
                    covers.append(envelope['cover'])
            parents = dict(db.execute('SELECT source,target FROM origin_parent'))
        for cover in covers:
            self._media({}, cover)
        for record in state['assets'].values():
            # The copy writer and recovery validate admission proof at the effect boundary.
            record.pop('admission', None)
        validate(state)
        if parents != {ident: record['parent_origin'] for ident, record in state['origins'].items()
                       if record.get('parent_origin')}:
            raise LibraryError('Catalogue parent relation differs from origin')

    @staticmethod
    def _guard_keys(state: dict[str, Any], claims: dict[str, list[str]] | None = None) -> set[str]:
        keys: set[str] = set()
        for kind in TABLES:
            for ident, record in state.get(kind, {}).items():
                keys.add('entity:'+kind+':'+ident)
                for name, (source, target) in RELATIONS.items():
                    if source == kind:
                        keys.add('out:'+name+':'+ident)
                    if target == kind:
                        keys.add('in:'+name+':'+ident)
                for name, targets in Store._edges(kind, record).items():
                    keys.update('in:'+name+':'+target for target in targets)
                source = record.get('source')
                if source:
                    keys.add('acquisition:'+str(source))
                if kind == 'origins':
                    if type(record.get('pid')) is int and type(record.get('fid')) is int:
                        keys.add('native-file:'+str(record['pid'])+':'+str(record['fid']))
                    if record.get('sha256'):
                        keys.add('entity:assets:'+record['sha256'])
                for field in ('target','destination'):
                    if record.get(field):
                        keys.add('destination:'+str(record[field]))
                for field in ('publication','admission','provisional'):
                    selected = record.get(field) or {}
                    if isinstance(selected, dict) and selected.get('target'):
                        keys.add('destination:'+str(selected['target']))
        for field, values in (claims or {}).items():
            keys.update('claim:'+field+':'+value for value in values)
        return keys

    def commit(self, change: Change, *, expected_revision: int, conflict: dict[str, Any] | None = None,
               obligations: list[Obligation] | None = None, now: datetime | None = None,
               outcome: str = 'done', due_at: datetime | None = None, proof: str = '',
               source_progress: SourceProgress | None = None,
               completions: list[OperationalCompletion] | None = None, reconciled: bool=False,
               work_claim: tuple[Any, Any] | None = None) -> int:
        """work_claim is (WorkItems, Item): the end of that claim and the successors join this transaction."""
        from library.locking import acquisition_deadline, bounded_acquisition
        import time
        change, conflict = copy.deepcopy(change), copy.deepcopy(conflict)
        obligations, source_progress = copy.deepcopy(obligations), copy.deepcopy(source_progress)
        completions=copy.deepcopy(completions or [])
        from library.content_screen import cleared, excluded

        prepared = {}
        for kind, records in change.upserts.items():
            self._kind(kind)
            for ident, record in records.items():
                self._validate_record(kind, ident, record)
                cover = ((conflict or {}).get('covers', {}).get(kind, {}).get(ident)
                         if kind == 'assets' and excluded(record) else None)
                prepared[kind, ident] = self.prepare(record, cover_reference=cover)
        for kind in change.deletes:
            self._kind(kind)
        proposed = {kind: dict(change.upserts.get(kind, {})) for kind in TABLES}
        for kind, ids in change.deletes.items():
            for ident in ids:
                proposed[kind].setdefault(ident, {})
        stop = min(acquisition_deadline.get() or float('inf'), time.monotonic()+10)
        keys = self._guard_keys(proposed, (conflict or {}).get('claims'))
        if conflict:
            for kind, ids in conflict['entities'].items():
                for ident in ids:
                    proposed[kind].setdefault(ident, {})
            for kind, ids in conflict['refs'].items():
                for ident in ids:
                    proposed[kind].setdefault(ident, {})
            keys.update(self._guard_keys(proposed, conflict['claims']))
        from library.operational_state import completion_guards
        for completion in completions:
            keys.update(completion_guards(completion))
        if source_progress:
            from library.operational_state import completion_guards
            for completion in source_progress.completions:
                keys.update(completion_guards(completion))
        if obligations:
            for obligation in obligations:
                keys.update(('queue:'+obligation.stage,'task:'+obligation.key, 'task-entity:'+obligation.stage+':'+obligation.entity))
                if obligation.source:
                    keys.add('source:'+obligation.source)
        from library.locking import mutation_guard
        from library.stage_execution import effect_scopes, change_scopes
        scope = mutation_guard.get()
        with bounded_acquisition(stop), (scope(change) if scope is not None else
                                        effect_scopes(self.directory,change_scopes(change))):
            while True:
                expanded: set[str] = set()
                with self._database.connection(write=True) as db:
                    guards(db, keys)
                    current: dict[str, dict[str, Any]] = {kind: {} for kind in TABLES}
                    for kind, records in proposed.items():
                        for ident in records:
                            found = self._rows(db, kind, 'WHERE a.id=%s', (ident,), cold=False)
                            current[kind][ident] = found[0][1] if found else {}
                    expanded = self._guard_keys(current, (conflict or {}).get('claims'))-keys
                    if expanded:
                        db.execute('ROLLBACK')
                    else:
                        db.execute('SELECT singleton FROM meta WHERE singleton=1 FOR UPDATE')
                        revision, ledger = self.check(db)
                        from library.locking import commit_guard
                        acting = commit_guard.get()
                        if acting is not None:
                            acting(db)
                        if conflict is not None:
                            from library.conflicts import verify
                            verify(self,db,conflict,change)
                        elif change.upserts or change.deletes:
                            # Unscoped compatibility saves validate the exact read snapshot.
                            if revision != expected_revision:
                                raise LibraryError('Stale catalogue revision')
                        for ident in set(change.upserts.get('assets', {})) | set(change.deletes.get('assets', [])):
                            before, after = current['assets'][ident], change.upserts.get('assets', {}).get(ident, {})
                            if excluded(before) and not excluded(after) and not cleared(before, after):
                                raise LibraryError('Protective exclusion is permanent')
                        from library.operational_state import apply_completion
                        for completion in completions:
                            apply_completion(db,completion)
                        if work_claim is not None:
                            if now is None:
                                raise LibraryError('Atomic completion requires time')
                            self._finish_work(db, work_claim, now=now, outcome=outcome, due_at=due_at, proof=proof,
                                              source_progress=source_progress)
                        db.execute('SET CONSTRAINTS ALL DEFERRED')
                        for (kind, ident), fields in prepared.items():
                            self._write(db, kind, ident, revision + 1, *fields)
                        for kind, ids in change.deletes.items():
                            for ident in ids:
                                self._relations(db, kind, ident, {})
                                db.execute(f'DELETE FROM {kind} WHERE id=%s', (ident,))
                        for (kind, ident), (record, _, _) in prepared.items():
                            self._relations(db, kind, ident, record)
                            self._validate_links(db, kind, ident, record)
                            if kind == 'origins':
                                for owner,payload in db.execute('SELECT e.id,e.payload FROM origins e JOIN origin_parent r '
                                                                'ON e.id=r.source WHERE r.target=%s', (ident,)):
                                    self._validate_links(db, kind, owner, self.restore(payload, media=False))
                        for obligation in obligations or []:
                            if now is None:
                                raise LibraryError('Obligations require time')
                            from library.stage_tasks import StageTasks
                            StageTasks(self)._discover(db,obligation,now=now)
                        changed = bool(change.upserts or change.deletes)
                        if changed:
                            db.execute('UPDATE meta SET global_revision=global_revision+1 WHERE singleton=1')
                        return revision+int(changed)
                keys.update(expanded)

    def _finish_work(self, db: DeadlineConnection, work_claim: tuple[Any, Any], *, now: datetime, outcome: str,
                     due_at: datetime | None, proof: str, source_progress: SourceProgress | None) -> None:
        """End a work_items claim inside the commit transaction (same rules as StageTasks._finish)."""
        from datetime import timedelta
        from library.work_items import retry_delay
        work, claimed = work_claim
        if outcome not in ('done', 'retry', 'uncertain', 'defer'):
            raise LibraryError('Unknown task outcome')
        # Evidence uses source for queue priority and has no canonical source input.
        if claimed.source and claimed.stage != 'evidence' and outcome == 'done':
            from library.codec import encode
            from library.operational_state import apply_completion
            if (source_progress is None or (source_progress.source, source_progress.entity, source_progress.input_revision,
                                            source_progress.method) != (claimed.source, claimed.item, claimed.input_rev, claimed.method)):
                raise LibraryError('Source completion requires exact canonical progress')
            binding = db.execute('SELECT input_revision,method,guard FROM source_inputs WHERE source=%s AND entity=%s',
                                 (claimed.source, claimed.item)).fetchone()
            if binding is None or tuple(binding) != (claimed.input_rev, claimed.method, source_progress.guard):
                raise LibraryError('source_input_missing_or_changed')
            for completion in source_progress.completions:
                apply_completion(db, completion)
            db.execute('UPDATE source_inputs SET progress=%s WHERE source=%s AND entity=%s',
                       (encode(source_progress.result), claimed.source, claimed.item))
        if outcome == 'done':
            done = work.finish_in(db, claimed, 'done', detail=proof[:100] or 'done', now=now)
        elif outcome == 'defer':
            done = work.finish_in(db, claimed, 'waiting', detail=proof[:200] or 'defer', now=now, reason='deferred',
                                  next_at=due_at or now + timedelta(seconds=30), refund=True, error=proof[:200])
        else:   # 'retry' and 'uncertain' retry alike: a step reads the external system again before it acts
            done = work.retry_in(db, claimed, proof[:200] or outcome, retry_delay(claimed.attempts), now=now)
        if not done:
            raise LibraryError('Stale or inactive task result')

    def _validate_links(self, db: DeadlineConnection, kind: str, ident: str, record: dict[str, Any]) -> None:
        if kind == 'origins' and record.get('parent_origin'):
            from library.primitives import validate_bundle_child
            row = db.execute('SELECT payload FROM origins WHERE id=%s', (record['parent_origin'],)).fetchone()
            validate_bundle_child(record, self.restore(row[0], media=False) if row else None)

    @staticmethod
    def _relations(db: DeadlineConnection, kind: str, ident: str, record: dict[str, Any]) -> None:
        if kind == 'origins':
            db.execute('DELETE FROM origin_parent WHERE source=%s', (ident,))
            if record.get('parent_origin'):
                db.execute('INSERT INTO origin_parent VALUES (%s,%s)', (ident, record['parent_origin']))

    @staticmethod
    def _edges(kind: str, record: dict[str, Any]) -> dict[str, list[str]]:
        edges: dict[str, list[str]] = {}
        if kind == 'assets':
            edges = {'asset_origin': record.get('origins', [])}
        elif kind == 'origins':
            edges = {'origin_parent': [record['parent_origin']] if record.get('parent_origin') else []}
        return edges

    @staticmethod
    def _validate_record(kind: str, ident: str, record: dict[str, Any]) -> None:
        if not isinstance(ident, str) or not isinstance(record, dict):
            raise LibraryError('Invalid entity')
        requirements = {'assets': ('sha256', 'size', 'format', 'origins'),
                        'origins': ('source', 'pid', 'fid', 'path', 'sha256')}
        if any(key not in record for key in requirements.get(kind, ())):
            raise LibraryError('Missing entity fields')
        if kind == 'assets':
            state = empty()
            # Reuse all legacy local asset gates with a minimal relation closure.
            state['assets'][ident] = record
            state['origins'] = {oid: {'source': '', 'pid': 0, 'fid': 0, 'path': '', 'sha256': None}
                                for oid in record['origins']}
            validate(state)
        if kind == 'origins':
            state = empty()
            # Parent equivalence is checked against actual rows by the caller's
            # closure audit; retain the legacy path/ID/hash checks here.
            state['origins'][ident] = record
            validate(state, origin_links=False)

"""PostgreSQL source policy and bounded, non-executing source discovery."""
from __future__ import annotations

import json
import copy
import stat
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TYPE_CHECKING
if TYPE_CHECKING:
    from library.postgres import DeadlineConnection
    from library.store import Store, SourceProgress

from library.primitives import LibraryError, digest
from library.stage_model import METHODS, Task
from library.operational_fields import records, sync, values

MAX_SOURCES = 16


from library.stage_model import Scan as Scan


@dataclass(frozen=True)
class _SourceProjection:
    # Private to SourcePolicy and its scan caller. The cached view is read-only.
    view: dict[str, Any]
    local_keys: tuple[str, ...]
    input_rows_json: str
    input_entities: list[str]

    def page_after(self, cursor: str, limit: int) -> tuple[tuple[str, ...], bool]:
        start = bisect_right(self.local_keys, cursor)
        return self.local_keys[start:start + limit], len(self.local_keys) > start + limit


class SourcePolicy:
    def __init__(self, path: Path, *, store: Store | None = None):
        self.path = path
        if store is None:
            from library.catalog import Catalog
            store = Catalog(path.parent).backend()
        self.store = store

    @classmethod
    def create(cls, path: Path, *, store: Store | None = None) -> SourcePolicy:
        # The schema is initialized by the explicit catalogue initializer.
        return cls(path, store=store)

    def read(self) -> dict[str, Any]:
        from library.codec import decode
        with self.store._database.connection() as db:
            self.store.verify(db)
            sources={key:record for key,record in records(db,'source_registry')}
            for value in sources.values():
                value['inputs']={}
                if value.get('native'):value['native'].update(inputs={},guards={},bindings={})
            for source,entity,revision,guard,binding_raw in db.execute('SELECT source,entity,input_revision,guard,binding FROM source_inputs'):
                value=sources[source];value['inputs'][entity]=revision
                if value.get('native') and binding_raw:
                    binding=decode(binding_raw);local=entity.split(':',1)[1]
                    value['native']['inputs'][local]=revision
                    value['native']['guards'][local]=binding['projection_guard']
                    value['native']['bindings'][local]={k:v for k,v in binding.items() if k not in ('registration_kind','projection_guard')}
            return {'schema':1,'tasks':{},'sources':sources}

    def sources(self) -> dict[str, Any]:
        """The registered journals only (id, queue, path, cursor, last scan): no inputs, no tasks."""
        from library.codec import decode
        with self.store._database.connection() as db:
            self.store.verify(db)
            return {key: record for key,record in records(db,'source_registry')}

    def validation_snapshot(self,tasks: list[Task], *, db: DeadlineConnection | None=None) -> tuple[str,set[str]]:
        """Prepare compact native validation outside a queue mutation transaction."""
        if db is None:
            with self.store._database.connection() as snapshot:
                return self._validation(tasks=tasks,db=snapshot)
        return self._validation(tasks=tasks,db=db)

    @staticmethod
    def _validation(*,tasks: list[Task],db: DeadlineConnection) -> tuple[str,set[str]]:
        from library.operational_state import native_validation
        return native_validation(tasks=tasks,db=db)

    def register(self, queue: str, journal: Path, *, kind: str = 'monitor') -> tuple[str, str]:
        from library.codec import encode, decode
        from library.postgres import guards
        if kind != 'monitor':
            raise LibraryError('Invalid native source kind')
        ident = digest({'queue': queue, 'path': str(journal.absolute())})
        with self.store._database.connection(write=True) as db:
            guards(db, {'source-registration'})
            row = db.execute('SELECT payload FROM source_registry WHERE id=%s', (ident,)).fetchone()
            if row:
                return ident, decode(row[0])['cursor']
            count = db.execute('SELECT count(*) FROM source_registry').fetchone()
            if count and count[0] >= MAX_SOURCES:
                raise LibraryError('source_registration_capacity')
            db.execute('INSERT INTO source_registry(id,payload) VALUES (%s,%s)',
                       (ident, encode({'queue': queue, 'path': str(journal.absolute()), 'kind':kind, 'cursor': ''})))
            sync(db,'source_registry',(ident,),{'queue':queue,'path':str(journal.absolute()),'kind':kind,'cursor':''})
            return ident, ''

    def retain_scan_failure(self, source: str, expected: dict[str, Any], stamp: str) -> None:
        """Rotate a failed scan without changing its cursor or accepted input."""
        from library.codec import decode, encode
        from library.postgres import guards
        with self.store._database.connection(write=True) as db:
            guards(db, {'source:'+source})
            row = db.execute('SELECT payload FROM source_registry WHERE id=%s', (source,)).fetchone()
            if row is None:
                return
            retained = decode(row[0])
            if any(retained.get(key) != expected.get(key) for key in ('cursor', 'last_scan', 'sha256')):
                return
            retained['last_scan'] = stamp
            db.execute('UPDATE source_registry SET payload=%s WHERE id=%s', (encode(retained), source))
            sync(db,'source_registry',(source,),retained)

    def _snapshot(self, db: DeadlineConnection, source: str, projection: _SourceProjection, stamp: str,
                  cursor: str, *, expected: str) -> None:
        from library.codec import encode, decode
        from library.postgres import guards
        guards(db, {'source:' + source})
        row = db.execute('SELECT payload FROM source_registry WHERE id=%s', (source,)).fetchone()
        if not row:
            raise LibraryError('source_policy_missing')
        if row[0] != expected:
            raise LibraryError('source_cursor_changed')
        value = decode(row[0])
        view = projection.view
        changed = value.get('sha256') != view['_source_sha256']
        if value['cursor'] and (changed or value.get('rescan')):
            value['rescan'] = True  # A new projection may add an item behind this pass.
        else:
            value.pop('rescan', None)
        value.update(cursor=cursor,sha256=view['_source_sha256'],last_scan=stamp)
        value.pop('inputs',None)
        if view.get('_native'):
            value['native']={'queue':view['_native']['queue']}
        db.execute('UPDATE source_registry SET payload=%s WHERE id=%s', (encode(value),source))
        sync(db,'source_registry',(source,),value)
        if not changed:
            return
        db.execute('INSERT INTO source_inputs(source,entity,input_revision,method,guard,binding,kind,identity,original,registration_kind) '
                   'SELECT %s,entity,input_revision,method,guard,binding,kind,identity,original,registration_kind '
                   'FROM jsonb_to_recordset(%s::jsonb) AS i(entity text,input_revision text,method text,guard text,binding text,'
                   'kind text,identity text,original text,registration_kind text) ORDER BY entity COLLATE "C" '
                   'ON CONFLICT(source,entity) DO UPDATE SET progress=CASE WHEN source_inputs.input_revision=excluded.input_revision '
                   'AND source_inputs.method=excluded.method AND source_inputs.guard=excluded.guard THEN source_inputs.progress ELSE NULL END, '
                   'input_revision=excluded.input_revision,method=excluded.method,guard=excluded.guard,binding=excluded.binding,'
                   'kind=excluded.kind,identity=excluded.identity,original=excluded.original,registration_kind=excluded.registration_kind '
                   'WHERE (source_inputs.input_revision,source_inputs.method,source_inputs.guard,source_inputs.binding,'
                   'source_inputs.kind,source_inputs.identity,source_inputs.original,source_inputs.registration_kind) '
                   'IS DISTINCT FROM (excluded.input_revision,excluded.method,excluded.guard,excluded.binding,'
                   'excluded.kind,excluded.identity,excluded.original,excluded.registration_kind)',
                   (source,projection.input_rows_json))
        # A generic plan for NOT = ANY would compare every row with the entire array.
        db.execute('DELETE FROM source_inputs WHERE source=%s AND NOT EXISTS ('
                   'SELECT 1 FROM unnest(%s::text[]) AS retained(entity) WHERE retained.entity=source_inputs.entity)',
                   (source, projection.input_entities))

    def prepare_progress(self, task: Task, result: dict[str, Any], *, completions: list[Any] | None = None,
                         reconciled: bool = False) -> SourceProgress:
        from library.store import SourceProgress
        from library.stage_tasks import StageTasks
        with self.store._database.connection() as db:
            if reconciled and task.superseded_by:
                from library.operational_state import verify_superseded_native_readback
                verify_superseded_native_readback(db, task, result['proof'], completions or [])
            else:
                StageTasks._verify_source(db,task)
        return SourceProgress(task.source,task.entity,task.input_revision,task.method,task.source_guard,
                              copy.deepcopy(result),copy.deepcopy(completions or []))

    def progress(self, source: str, entity: str) -> dict[str, Any] | None:
        from library.codec import decode
        with self.store._database.connection() as db:
            row = db.execute('SELECT progress FROM source_inputs WHERE source=%s AND entity=%s',
                             (source,entity)).fetchone()
            return decode(row[0]) if row and row[0] is not None else None

    def source_reason(self, task: Task) -> str:
        try:
            self.verify_task(task)
        except LibraryError as exc:
            return str(exc)
        return ''

    @staticmethod
    def fingerprint(paths: tuple[Path, ...]) -> tuple[tuple[int, int, int, int], ...]:
        result = []
        for path in paths:
            try:
                info = path.lstat()
            except FileNotFoundError:
                result.append((0, 0, 0, 0))
                continue
            if not stat.S_ISREG(info.st_mode):
                raise LibraryError('source_journal_not_regular')
            result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        return tuple(result)

    def verify_task(self, task: Task) -> None:
        from library.stage_tasks import StageTasks
        with self.store._database.connection() as db:
            StageTasks._verify_source(db,task)

    @staticmethod
    def _project(source: str, kind: str, view: dict[str, Any]) -> _SourceProjection:
        from library.codec import encode
        view['_source_sha256'] = digest(view)
        members = []
        native = view['_native']
        for entity, record in view['items'].items():
            guard_value = native['guards'].get(entity, {})
            binding = native['bindings'].get(entity)
            if binding is not None:
                binding = {**binding, 'registration_kind': kind, 'projection_guard': guard_value}
            member_kind, identity, original, registration_kind = values('source_inputs', binding or {})
            members.append({
                'entity': source + ':' + entity, 'input_revision': record['input_revision'], 'method': record['method'],
                'guard': digest(guard_value), 'binding': encode(binding) if binding is not None else None,
                'kind': member_kind, 'identity': identity, 'original': original, 'registration_kind': registration_kind,
            })
        return _SourceProjection(view, tuple(sorted(view['items'])), json.dumps(members, ensure_ascii=False),
                                 [row['entity'] for row in members])

    def journal(self, path: Path, *, queue: str | None = None) -> dict[str, Any]:
        """Project registered canonical rows; the path is bootstrap provenance only."""
        projection, registration = self._scan_projection(path, queue)
        return {**copy.deepcopy(projection.view), '_source_registration': registration}

    def _scan_projection(self, path: Path, queue: str | None) -> tuple[_SourceProjection, str]:
        from library.codec import decode
        from library.operational_state import CollectorState
        from library.versioned import cached_in

        ident = digest({'queue': queue, 'path': str(path.absolute())})
        database = self.store._database
        with database.connection() as db:
            row = db.execute('SELECT payload FROM source_registry WHERE id=%s', (ident,)).fetchone()
            if row is None:
                raise LibraryError('source_policy_missing')
            if queue is None:
                raise LibraryError('Native source queue required')
            registration: str = row[0]
            kind = decode(registration).get('kind', 'monitor')
            if kind != 'monitor':
                raise LibraryError('Invalid native source kind')
            active = db.execute("SELECT item,input_rev,method,source,attempts,claimed_by,ready_at FROM work_items "
                                "WHERE stage=%s AND state='claimed' AND source=%s LIMIT 1", (queue, ident)).fetchone()
            if active is not None:
                view = CollectorState.native_view_in(db, queue, kind)
                self._apply_claimed_input(db, queue, ident, active, view)
                return self._project(ident, kind, view), registration

            def load(db: DeadlineConnection) -> _SourceProjection:
                return self._project(ident, kind, CollectorState.native_view_in(db, queue, kind))

            projection: _SourceProjection = cached_in(
                database, db, 'source-projection:' + ident + ':' + kind + ':' + METHODS.get(queue, ''),
                CollectorState.NATIVE_VIEW_TABLES,
                load, detached=False, checkpoints=CollectorState.checkpoint_token(db))
            return projection, registration

    @staticmethod
    def _apply_claimed_input(db: DeadlineConnection, queue: str, source: str, active: tuple[Any, ...],
                             view: dict[str, Any]) -> None:
        # A running operation owns its original accepted input. Its own bounded
        # checkpoints are continuation, not a new business generation.
        from library.stage_tasks import StageTasks
        from library.work_actor import task_view
        from library.work_items import Item

        guard_row = db.execute('SELECT guard FROM source_inputs WHERE source=%s AND entity=%s',
                               (source, active[0])).fetchone()
        task = task_view(Item(queue, *active), source_guard=guard_row[0] if guard_row else '')
        binding = StageTasks._source_binding(db, task)
        try:
            StageTasks._verify_source(db, task)
        except LibraryError:
            return  # A changed input keeps its new projection and fences the owner.
        local = task.entity.split(':', 1)[1]
        if binding is not None and binding['kind'] == 'category' and local in view['items']:
            view['items'][local]['input_revision'] = task.input_revision
            view['_native']['inputs'][local] = task.input_revision
            view['_native']['bindings'][local] = {
                k: v for k, v in binding.items() if k not in ('registration_kind', 'projection_guard')}

"""Concrete operational domain tables in the Booksys authority database."""
from library.postgres import Database, DeadlineConnection
from library.primitives import LibraryError,digest
from pathlib import Path
from typing import Any, Callable
from dataclasses import dataclass
import copy
import logging
import re
from threading import Lock
from time import monotonic
from library.bibliographic import equivalent_isbn, isbn13
from library.codec import encode, decode
from library import copy_records
from library.operational_fields import sync, values, FIELDS, records as operational_records
from library.postgres import guards
from library.stage_model import QUEUES, Task


@dataclass(frozen=True)
class OperationalCompletion:
    kind: str
    identity: str
    expected: str | None
    value: dict[str,Any]


def completion_guards(result: OperationalCompletion) -> set[str]:
    if result.kind == 'admission':
        return {'copy-operation:'+result.kind+':'+result.identity}
    scopes={({'routing':'routing-package','retirement':'retirement-acquisition'}.get(result.kind,result.kind))+':'+result.identity}
    return scopes


def verify_superseded_native_readback(db: DeadlineConnection, task: Task, proof: str,
                                      completions: list[OperationalCompletion]) -> None:
    """An old attempt can finish only its retained operation and receipt."""
    import hashlib
    binding = task.native_attempt
    if (binding is None or binding.get('task') != task.key or binding.get('generation') != task.generation
            or task.stage not in ('routing', 'retirement') or len(completions) != 1):
        raise LibraryError('Superseded attempt lacks exact native readback')
    source, entry, journal = binding['source'], binding['entry'], binding['journal']
    result = completions[0]
    retained = decode(result.expected) if result.expected is not None else {}
    marker = [task.key, task.generation]
    if (digest(entry) != task.input_revision or result.kind != task.stage
            or any(record.get('task_attempt') != marker or record.get('source') != source
                   for record in (retained, result.value))):
        raise LibraryError('Superseded native operation differs from retained attempt')
    if task.stage == 'routing':
        if (result.identity != str(entry['package_id']) or result.value.get('phase') not in ('stopped','active')
                or any(record.get('pid') != entry['package_id'] or record.get('name') != entry['name']
                       for record in (retained, result.value))):
            raise LibraryError('Superseded routing ownership changed')
    elif (result.identity != source or result.value.get('phase') != 'retired'
          or any(record.get('submission') != entry for record in (retained, result.value))):
        raise LibraryError('Superseded retirement ownership changed')
    row = db.execute('SELECT payload FROM native_effect WHERE singleton=1').fetchone()
    pointer = decode(row[0]) if row else {}
    owner = hashlib.sha256((task.stage+':'+source).encode()).hexdigest()
    if (proof != task.stage+'-readback:'+digest(result.value)
            or pointer.get('state') != 'resolved' or pointer.get('owner') != owner
            or pointer.get('journal') != journal or pointer.get('proof') != proof):
        raise LibraryError('Superseded native receipt is not retained')


def apply_completion(db: DeadlineConnection, result: OperationalCompletion) -> None:
    """Apply the closed terminal collector transitions inside task completion."""
    if result.kind == 'admission':
        if result.expected is None:
            raise LibraryError('Copy operation result conflict')
        from library.primitives import now
        copy_records.advance(db, result.kind, {**result.value, 'committed_at': now()}, result.expected)
        return
    tables={'category':'collection_categories','routing':'routing_packages','retirement':'retirement_acquisitions'}
    if result.kind not in tables:
        raise LibraryError('Unsupported operational completion')
    table=tables[result.kind];column='pid' if result.kind=='routing' else 'source'
    row=db.execute(f'SELECT payload FROM {table} WHERE {column}=%s',(result.identity,)).fetchone()
    if (row[0] if row else None)!=result.expected:
        raise LibraryError('Operational result conflict')
    if result.kind=='retirement':
        retain_retirement(db,result.identity,result.value)
    else:
        db.execute(f'INSERT INTO {table}({column},payload) VALUES (%s,%s) ON CONFLICT({column}) DO UPDATE SET payload=excluded.payload',
                   (result.identity,encode(result.value)))
        sync(db,table,(result.identity,),result.value)



def note_intake_source(db: DeadlineConnection, source: str) -> None:
    db.execute("INSERT INTO collection_checkpoints(kind,payload) VALUES (%s,to_json(gen_random_uuid())::text) "
               "ON CONFLICT(kind) DO UPDATE SET payload=excluded.payload", ('intake-source:' + source,))

def retain_retirement(db: DeadlineConnection, source: str, value: dict[str,Any]) -> None:
    db.execute('INSERT INTO retirement_acquisitions(source,payload) VALUES (%s,%s) ON CONFLICT(source) DO UPDATE SET payload=excluded.payload',
               (source,encode({**value,'packages':{}})))
    sync(db,'retirement_acquisitions',(source,),value)
    db.execute('DELETE FROM retired_links WHERE source=%s',(source,))
    db.execute('DELETE FROM retired_packages WHERE source=%s',(source,))
    for pid,package in value['packages'].items():
        db.execute('INSERT INTO retired_packages(source,pid,payload) VALUES (%s,%s,%s)',(source,pid,encode({**package,'links':[]})))
        sync(db,'retired_packages',(source,pid),package)
        for index,link in enumerate(package['links']):
            db.execute('INSERT INTO retired_links(source,pid,position,payload) VALUES (%s,%s,%s,%s)',(source,pid,index,encode(link)))
            sync(db,'retired_links',(source,pid,index),link)
    note_intake_source(db, source)


def schema(db: DeadlineConnection) -> None:
    db.execute('CREATE TABLE dependency_readiness(name TEXT PRIMARY KEY,available BOOLEAN NOT NULL,at DOUBLE PRECISION NOT NULL,recovered DOUBLE PRECISION NOT NULL,url TEXT NOT NULL,next_probe DOUBLE PRECISION NOT NULL DEFAULT 0)')
    for table in ('captured_sources','collection_categories','collection_submissions'):
        db.execute(f'CREATE TABLE {table}(source TEXT COLLATE \"C\" PRIMARY KEY,payload TEXT NOT NULL)')
    db.execute('CREATE TABLE captured_downloads(source TEXT NOT NULL REFERENCES captured_sources(source),target TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(source,target))')
    db.execute('CREATE TABLE captured_download_links(source TEXT NOT NULL,target TEXT NOT NULL,position BIGINT NOT NULL,url TEXT NOT NULL,PRIMARY KEY(source,target,position),FOREIGN KEY(source,target) REFERENCES captured_downloads(source,target))')
    db.execute('CREATE TABLE collection_checkpoints(kind TEXT PRIMARY KEY,payload TEXT NOT NULL)')
    db.execute('CREATE TABLE network_budgets(scope TEXT PRIMARY KEY,requests INTEGER NOT NULL,period DOUBLE PRECISION NOT NULL,spacing DOUBLE PRECISION NOT NULL,review_block BOOLEAN NOT NULL,last DOUBLE PRECISION NOT NULL,not_before DOUBLE PRECISION NOT NULL)')
    db.execute('CREATE TABLE network_starts(scope TEXT NOT NULL REFERENCES network_budgets(scope),position BIGINT GENERATED ALWAYS AS IDENTITY,at DOUBLE PRECISION NOT NULL,PRIMARY KEY(scope,position))')
    db.execute('CREATE TABLE provider_cache(namespace TEXT NOT NULL,url TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(namespace,url))')
    db.execute('CREATE TABLE routing_packages(pid TEXT PRIMARY KEY,payload TEXT NOT NULL)')
    db.execute('CREATE TABLE retirement_cursor(singleton INTEGER PRIMARY KEY CHECK(singleton=1),source TEXT NOT NULL)')
    db.execute('CREATE TABLE retirement_acquisitions(source TEXT PRIMARY KEY,payload TEXT NOT NULL)')
    db.execute('CREATE TABLE retired_packages(source TEXT NOT NULL REFERENCES retirement_acquisitions(source),pid TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(source,pid))')
    db.execute('CREATE TABLE retired_links(source TEXT NOT NULL,pid TEXT NOT NULL,position BIGINT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(source,pid,position),FOREIGN KEY(source,pid) REFERENCES retired_packages(source,pid))')
    db.execute('CREATE TABLE native_effect(singleton INTEGER PRIMARY KEY CHECK(singleton=1),payload TEXT NOT NULL)')
    db.execute('CREATE TABLE native_observation(singleton INTEGER PRIMARY KEY CHECK(singleton=1),observed_at DOUBLE PRECISION NOT NULL,remaining_bytes BIGINT,overshoot_bytes BIGINT)')
    db.execute('CREATE TABLE observed_packages(pid BIGINT PRIMARY KEY,position BIGINT NOT NULL,payload TEXT NOT NULL)')
    db.execute('CREATE TABLE observed_links(pid BIGINT NOT NULL REFERENCES observed_packages(pid),position BIGINT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(pid,position))')
    db.execute('CREATE TABLE actor_heartbeats(queue TEXT PRIMARY KEY,observed_at DOUBLE PRECISION NOT NULL)')
    db.execute("CREATE TABLE runtime_activation(role TEXT PRIMARY KEY CHECK(role IN ('stage','library')),payload TEXT NOT NULL)")
    db.execute('CREATE TABLE stage_discovery(kind TEXT PRIMARY KEY CHECK(kind IN (\'business\',\'intake\')),after_key TEXT NOT NULL)')


class OperationalState:
    def __init__(self, database: Database):
        self._database = database

    def discovery(self, kind: str = 'business') -> dict[str, Any]:
        with self._database.connection() as db:
            row = db.execute('SELECT after_key FROM stage_discovery WHERE kind=%s', (kind,)).fetchone()
        if not row:
            return {}
        # Earlier releases stored only the key of their current full pass.
        return dict(decode(row[0])) if row[0].startswith('{') else {'after': row[0]}

    def save_discovery(self, value: dict[str, Any], kind: str = 'business') -> None:
        with self._database.connection(write=True) as db:
            db.execute('INSERT INTO stage_discovery VALUES (%s,%s) ON CONFLICT(kind) DO UPDATE SET after_key=excluded.after_key',
                       (kind, encode(value)))

    def intake_changes(self) -> dict[str, str]:
        with self._database.connection() as db:
            return {kind.removeprefix('intake-source:'): marker for kind, marker in db.execute(
                "SELECT kind,payload FROM collection_checkpoints WHERE kind LIKE 'intake-source:%' ORDER BY kind LIMIT 100")}

    def finish_intake_changes(self, changes: dict[str, str]) -> None:
        if changes:
            with self._database.connection(write=True) as db:
                db.execute("DELETE FROM collection_checkpoints c USING unnest(%s::text[], %s::text[]) AS s(kind,marker) "
                           "WHERE c.kind=s.kind AND c.payload=s.marker",
                           (['intake-source:' + source for source in changes], list(changes.values())))


class CollectorState:
    """Existing collector records, split by source and checkpoint ownership."""
    def __init__(self, directory: Path, *, database: Database | None = None):
        self.directory=directory
        self._database=database or Database.configured(directory)

    def captured(self, *, sources: list[str] | None = None) -> dict[str,Any]:
        def load(db: DeadlineConnection) -> Any:
            where, params = (' WHERE source=ANY(%s)', (sources,)) if sources is not None else ('', ())
            records = {source:decode(payload) for source,payload in
                       db.execute('SELECT source,payload FROM captured_sources' + where, params)}
            links: dict[tuple[str,str],list[str]] = {}
            for source,target,url in db.execute('SELECT source,target,url FROM captured_download_links'
                                               + where + ' ORDER BY source,target,position', params):
                links.setdefault((source,target),[]).append(url)
            for source,target,payload in db.execute('SELECT source,target,payload FROM captured_downloads' + where, params):
                record = decode(payload)
                if 'urls' in record:
                    record['urls'] = links.get((source,target),[])
                records[source]['downloads'][target] = record
            return {'version':1,'items':records}
        if sources is not None:
            with self._database.connection() as db:
                return dict(load(db))
        from library.versioned import cached
        value: dict[str, Any] = cached(self._database, 'captured', ('captured_sources', 'captured_downloads', 'captured_download_links'), load)
        return value

    def capture(self, source: str, record: dict[str,Any], *, category: str | None = None) -> None:
        # Parsing, browser I/O and serialization finish before this transaction.
        payload=encode({**record,**({'downloads':{}} if 'downloads' in record else {})})
        with self._database.connection(write=True) as db:
            keys = {'captured-source:' + source}
            if category is not None:
                keys.add('submission:' + source)
            guards(db, keys)
            db.execute('INSERT INTO captured_sources VALUES (%s,%s) ON CONFLICT(source) DO UPDATE SET payload=excluded.payload',
                       (source,payload))
            db.execute('DELETE FROM captured_download_links WHERE source=%s',(source,))
            db.execute('DELETE FROM captured_downloads WHERE source=%s',(source,))
            for target,download in record.get('downloads',{}).items():
                db.execute('INSERT INTO captured_downloads VALUES (%s,%s,%s)',(source,target,encode({**download,**({'urls':[]} if 'urls' in download else {})})))
                for index,url in enumerate(download.get('urls',[])):
                    db.execute('INSERT INTO captured_download_links VALUES (%s,%s,%s,%s)',(source,target,index,url))
            if category is not None:
                self._checkpoint(db, 'submission-pending:' + source, {'category': category})

    def schedule(self) -> dict[str,Any]:
        """Read only the browser checkpoint, without loading source or submission records."""
        with self._database.connection() as db:
            value: dict[str, Any] = self._checkpoints(db).get('schedule', {})
            return value

    def monitor(self) -> dict[str,Any]:
        def load(db: DeadlineConnection) -> Any:
            result={'version':1,'categories':{source:record for source,record in operational_records(db,'collection_categories','ORDER BY source')},'submissions':{
                source:record for source,record in operational_records(db,'collection_submissions','ORDER BY source')}}
            result.update(self._checkpoints(db))
            pending = {kind.removeprefix('submission-pending:'): decode(payload) for kind, payload in
                       db.execute("SELECT kind,payload FROM collection_checkpoints WHERE kind LIKE 'submission-pending:%'")}
            if pending:
                result['pending_submissions'] = pending
            return result
        from library.versioned import cached_in
        with self._database.connection() as db:
            value: dict[str, Any] = cached_in(self._database, db, 'monitor', self.NATIVE_VIEW_TABLES, load,
                                              checkpoints=self.checkpoint_token(db, pending=True))
        return value

    def queued_submissions(self, *, pids: list[int] | None = None, sources: list[str] | None = None,
                           after: str = '', limit: int | None = None) -> dict[str, Any]:
        params: tuple[Any, ...]
        if pids is not None or sources is not None:
            if not pids and not sources:
                return {}
            where = "WHERE status='queued' AND (package_id=ANY(%s) OR source=ANY(%s))"
            params = (pids or [], sources or [])
        else:
            where = "WHERE status='queued' AND source>%s ORDER BY source LIMIT %s"
            params = (after, limit)
        with self._database.connection() as db:
            return dict(operational_records(db, 'collection_submissions', where, params))

    def category(self, source: str, record: dict[str,Any]) -> None:
        with self._database.connection(write=True) as db:
            guards(db,completion_guards(OperationalCompletion('category',source,None,record)))
            db.execute('INSERT INTO collection_categories(source,payload) VALUES (%s,%s) ON CONFLICT(source) DO UPDATE SET payload=excluded.payload',(source,encode(record)))
            sync(db,'collection_categories',(source,),record)

    def submission(self, source: str, record: dict[str,Any]) -> None:
        with self._database.connection(write=True) as db:
            guards(db,{'submission:'+source})
            db.execute('INSERT INTO collection_submissions(source,payload) VALUES (%s,%s) ON CONFLICT(source) DO UPDATE SET payload=excluded.payload',(source,encode(record)))
            sync(db,'collection_submissions',(source,),record)
            note_intake_source(db, source)
            if record.get('status') == 'queued':
                self._checkpoint(db, 'submission-pending:' + source, None)

    def pending_submission(self, source: str, record: dict[str, Any]) -> None:
        # Keep category ownership and the last refusal independently of the
        # catalogue pass. A later source or browser failure cannot erase them.
        with self._database.connection(write=True) as db:
            guards(db, {'submission:' + source})
            self._checkpoint(db, 'submission-pending:' + source, record)

    @staticmethod
    def checkpoint_token(db: DeadlineConnection, *, pending: bool = False) -> tuple[str, ...]:
        # Include the typed fields checked by the loader, in the same snapshot as the view.
        where = "WHERE kind='schedule'"
        if pending:
            where += " OR kind LIKE 'submission-pending:%'"
        return tuple(row for row, in db.execute(
            'SELECT to_jsonb(c)::text FROM collection_checkpoints c ' + where + ' ORDER BY kind'))

    @staticmethod
    def _checkpoints(db: DeadlineConnection) -> dict[str,Any]:
        result={kind:record for kind,record in operational_records(db,'collection_checkpoints',"WHERE kind='schedule'")}
        return result

    @staticmethod
    def _checkpoint(db: DeadlineConnection, kind: str, value: Any) -> None:
        if value is None:
            db.execute('DELETE FROM collection_checkpoints WHERE kind=%s',(kind,))
            return
        metadata=copy.deepcopy(value)
        db.execute('INSERT INTO collection_checkpoints(kind,payload) VALUES (%s,%s) ON CONFLICT(kind) DO UPDATE SET payload=excluded.payload',(kind,encode(metadata)))
        sync(db,'collection_checkpoints',(kind,),metadata)

    def telegram_checkpoint(self, scope: str) -> dict[str, Any]:
        with self._database.connection() as db:
            row = db.execute('SELECT payload FROM collection_checkpoints WHERE kind=%s',
                             ('telegram:' + scope,)).fetchone()
        return dict(decode(row[0])) if row else {}

    def save_telegram_checkpoint(self, scope: str, value: dict[str, Any]) -> None:
        with self._database.connection(write=True) as db:
            self._checkpoint(db, 'telegram:' + scope, value)

    def patch_monitor(self, **changes: Any) -> None:
        if set(changes)-{'schedule'}:
            raise LibraryError('Invalid collection checkpoint')
        with self._database.connection(write=True) as db:
            guards(db,{'collection-checkpoint:'+kind for kind in changes})
            for kind,value in changes.items():
                self._checkpoint(db,kind,value)

    def prepare_completion(self, kind: str, identity: str, value: dict[str,Any], *, expected: tuple[str | None] | None = None) -> OperationalCompletion:
        tables={'category':'collection_categories','routing':'routing_packages','retirement':'retirement_acquisitions'}
        if kind not in tables:
            raise LibraryError('Unsupported operational completion')
        column='pid' if kind=='routing' else 'source'
        with self._database.connection() as db:
            row=db.execute(f'SELECT payload FROM {tables[kind]} WHERE {column}=%s',(identity,)).fetchone()
            return OperationalCompletion(kind,identity,expected[0] if expected is not None else (row[0] if row else None),value)

    NATIVE_VIEW_TABLES = ('collection_categories', 'collection_submissions', 'submission_links')

    @classmethod
    def native_view_in(cls, db: DeadlineConnection, queue: str, kind: str) -> dict[str, Any]:
        from library.native_projection import project
        if kind != 'monitor':
            raise LibraryError('Invalid native source kind')
        monitor = {'version': 1,
                   'categories': dict(operational_records(db, 'collection_categories', 'ORDER BY source')),
                   'submissions': dict(operational_records(
                       db, 'collection_submissions', "WHERE status='queued' ORDER BY source"))}
        monitor.update(cls._checkpoints(db))
        return project(queue, monitor)

    def native_view(self, queue: str, kind: str) -> dict[str, Any]:
        with self._database.connection() as db:
            return self.native_view_in(db, queue, kind)


def native_input_guards(binding: dict[str,Any]) -> set[str]:
    """The same concrete keys guard canonical writers and native task claims."""
    kind,identity=binding['kind'],binding['identity']
    if kind=='category':
        return {'category:'+identity,'collection-checkpoint:schedule'}
    if kind=='submission':return {'submission:'+identity}
    raise LibraryError('Invalid native source binding')


def native_input(db: DeadlineConnection, binding: dict[str,Any], queue: str, *, active: bool=False) -> tuple[str,str,str] | None:
    """Read one bound canonical source. Never read the complete monitor."""
    from library.native_projection import project
    kind,identity=binding['kind'],binding['identity']
    if binding.get('registration_kind')!='monitor':
        raise LibraryError('Invalid native registration binding')
    monitor: dict[str,Any]={'version':1,'categories':{},'submissions':{}}
    table='collection_categories' if kind=='category' else 'collection_submissions'
    row=db.execute(f'SELECT payload FROM {table} WHERE source=%s',(identity,)).fetchone()
    if row is None:return None
    record=decode(row[0])
    monitor['categories' if kind=='category' else 'submissions'][identity]=record
    if kind=='category':
        schedule=db.execute("SELECT payload FROM collection_checkpoints WHERE kind='schedule'").fetchone()
        if schedule:monitor['schedule']=decode(schedule[0])
    if kind=='category':
        if active and digest(record)!=binding['original']:return None
        entity='category-'+digest(identity)
    elif kind=='submission':entity='source-'+digest(identity)
    else:raise LibraryError('Invalid native source binding')
    view=project(queue,monitor)
    value=view['items'].get(entity)
    if value is None:return None
    revision=binding['original'] if active and kind=='category' else value['input_revision']
    return revision,value['method'],digest(view['_native']['guards'][entity])


_QUEUE_CACHE: dict[tuple[str,str],tuple[str | float,list[dict[str,Any]]]]={}


class RuntimeObservation:
    """One observer publishes a coherent pyLoad readback and its conservative bound."""
    def __init__(self, database: Database):
        self._database=database

    def publish(self, packages: list[dict[str,Any]], *, at: float, remaining: int | None, overshoot: int | None) -> None:
        # The same snapshot every minute rewrote about 2300 rows (delete and insert) for nothing: this process is the only
        # publisher, so an identical snapshot only refreshes the observation time.
        fingerprint=digest(packages)
        with self._database.connection(write=True) as db:
            guards(db,{'native-observation'})
            previous = db.execute("SELECT payload::jsonb->>'fingerprint' FROM collection_checkpoints "
                                  "WHERE kind='native-observation-content'").fetchone()
            unchanged = previous == (fingerprint,)
            if not unchanged:
                db.execute('DELETE FROM observed_links')
                db.execute('DELETE FROM observed_packages')
            # Two statements for the whole queue: thousands of single inserts exceeded the SQL deadline.
            if packages and not unchanged:
                import json
                package_rows=[{'pid':p['pid'],'position':i,'payload':encode({k:v for k,v in p.items() if k!='links'}),
                    **dict(zip((c for c,_,_ in FIELDS['observed_packages']),values('observed_packages',p)))} for i,p in enumerate(packages)]
                link_rows=[{'pid':p['pid'],'position':i,'payload':encode(link),
                    **dict(zip((c for c,_,_ in FIELDS['observed_links']),values('observed_links',link)))}
                    for p in packages for i,link in enumerate(p.get('links',[]))]
                for table, rows in (('observed_packages',package_rows),('observed_links',link_rows)):
                    if rows:
                        columns=FIELDS[table]
                        names=('pid','position','payload',*(c for c,_,_ in columns))
                        types=(('pid','BIGINT'),('position','BIGINT'),('payload','TEXT'),*((c,t) for c,_,t in columns))
                        db.execute(f'INSERT INTO {table}(' + ','.join(names) + ') SELECT ' + ','.join(names)
                            + ' FROM jsonb_to_recordset(%s::jsonb) AS r(' + ','.join(c+' '+t for c,t in types) + ')',
                            (json.dumps(rows,ensure_ascii=False),))
            db.execute('INSERT INTO native_observation VALUES (1,%s,%s,%s) ON CONFLICT(singleton) DO UPDATE SET observed_at=excluded.observed_at,remaining_bytes=excluded.remaining_bytes,overshoot_bytes=excluded.overshoot_bytes',(at,remaining,overshoot))
            if not unchanged:
                CollectorState._checkpoint(db, 'native-observation-content', {
                    'fingerprint': fingerprint, 'live': [p['pid'] for p in packages if not p.get('retirement')],
                    'deleting': [p['pid'] for p in packages if p.get('retirement') == 'deleting'],
                })

    @staticmethod
    def _packages(db: DeadlineConnection, pids: list[int] | None = None) -> list[dict[str, Any]]:
        if pids == []:
            return []
        where, params = ('WHERE pid=ANY(%s) ', (pids,)) if pids is not None else ('', ())
        links: dict[int, list[dict[str, Any]]] = {}
        for pid, _, record in operational_records(db, 'observed_links', where + 'ORDER BY pid,position', params):
            links.setdefault(pid, []).append(record)
        return [{**record, 'links': links.get(pid, [])} for pid, record in
                operational_records(db, 'observed_packages', where + 'ORDER BY position', params)]

    def intake_queue(self) -> list[dict[str, Any]]:
        with self._database.connection() as db:
            row = db.execute("SELECT (SELECT payload FROM collection_checkpoints "
                             "WHERE kind='native-observation-content') FROM native_observation WHERE singleton=1").fetchone()
            if row is None:
                raise LibraryError('Native observation unavailable')
            if row[0] is not None:
                header = decode(row[0])
                pids = header['live'] + header['deleting']
            else:
                pids = [pid for pid, in db.execute(
                    "SELECT pid FROM observed_packages WHERE payload::jsonb->>'retirement' IS DISTINCT FROM 'retired'")]
            return self._packages(db, pids)

    def packages(self, pids: list[int]) -> list[dict[str, Any]]:
        with self._database.connection() as db:
            return self._packages(db, pids)

    def queue(self) -> tuple[list[dict[str,Any]],float]:
        with self._database.connection() as db:
            header = db.execute("SELECT observed_at,(SELECT payload::jsonb->>'fingerprint' FROM collection_checkpoints "
                                "WHERE kind='native-observation-content') FROM native_observation WHERE singleton=1").fetchone()
            if header is None:
                raise LibraryError('Native observation unavailable')
            stamp, fingerprint = header
            token = fingerprint or stamp
            key = (self._database.dsn,self._database.schema)
            cached = _QUEUE_CACHE.get(key)
            if cached is not None and cached[0] == token:
                return copy.deepcopy(cached[1]), stamp
            value = self._packages(db)
            _QUEUE_CACHE[key] = (token, copy.deepcopy(value))
            return value, stamp

    def capacity(self) -> dict[str,Any]:
        with self._database.connection() as db:
            row=db.execute('SELECT observed_at,remaining_bytes,overshoot_bytes FROM native_observation WHERE singleton=1').fetchone()
            if row is None:
                raise LibraryError('Native observation unavailable')
            return dict(schema=1,observed_at=row[0],remaining_bytes=row[1],overshoot_bytes=row[2])

    def heartbeat(self, queue: str, *, at: float) -> None:
        if queue not in (*QUEUES,'observer','discovery'):
            raise LibraryError('Invalid actor heartbeat')
        with self._database.connection(write=True) as db:
            db.execute('INSERT INTO actor_heartbeats VALUES (%s,%s) ON CONFLICT(queue) DO UPDATE SET observed_at=excluded.observed_at',(queue,at))

    def heartbeats(self) -> dict[str,float]:
        with self._database.connection() as db:
            return dict(db.execute('SELECT queue,observed_at FROM actor_heartbeats'))

    def activation(self, *, role: str="stage") -> dict[str,Any]:
        with self._database.connection() as db:
            row=db.execute('SELECT payload FROM runtime_activation WHERE role=%s',(role,)).fetchone()
            if row is None:
                raise LibraryError('Qualified runtime activation unavailable')
            result: dict[str,Any]=decode(row[0])
            return result

    def activate(self, value: dict[str,Any], *, role: str="stage") -> None:
        with self._database.connection(write=True) as db:
            guards(db,{'runtime-activation:'+role})
            db.execute('INSERT INTO runtime_activation VALUES (%s,%s) ON CONFLICT(role) DO UPDATE SET payload=excluded.payload',(role,encode(value)))


_SEPARATOR = '[[:space:].–−-]*'
_ISBN_13 = f'9{_SEPARATOR}7{_SEPARATOR}[89](?:{_SEPARATOR}[0-9]){{10}}'
_ISBN_10 = f'[0-9](?:{_SEPARATOR}[0-9]){{8}}{_SEPARATOR}[0-9Xx]'
_ISBN_SQL_PATTERN = f'(?<![0-9])({_ISBN_13}|{_ISBN_10})(?![0-9Xx])'
# Python equivalent of the SQL pattern, used to index a page retained after the index was built.
_ISBN_PATTERN = re.compile(_ISBN_SQL_PATTERN.replace('[[:space:]', r'[\s'))


_ALBUM_PREFIXES = ('https://www.bedetheque.com/BD-%', 'https://www.bedetheque.com/album/index/i/%')
_ALBUM_URLS_SQL = "SELECT url FROM provider_cache WHERE namespace = %s AND status='ok' AND (url LIKE %s OR url LIKE %s)"


def _album_codes(body: str) -> set[str]:
    return {code for match in _ISBN_PATTERN.finditer(body) if (code := equivalent_isbn(match.group(1)))}


class ProviderCache:
    def __init__(self, directory: Path, namespace: str):
        self._database=Database.configured(directory)
        self.namespace=namespace
        self._album_isbns: dict[str, set[str]] = {}
        self._album_isbns_expires = float('-inf')
        self._album_isbns_lock = Lock()
        self._album_urls: set[str] = set()     # album pages already read into the index
        self._album_built = False

    def bedetheque_album_urls(self, isbn: str) -> set[str]:
        """Return possible matches. Only the album parser can verify the ISBN."""
        if isbn13(isbn) != isbn:
            return set()
        with self._album_isbns_lock:
            if monotonic() >= self._album_isbns_expires:
                pattern = _ISBN_SQL_PATTERN
                index: dict[str, set[str]] = {}
                try:
                    with self._database.connection(seconds=120) as db:
                        urls = {row[0] for row in db.execute(_ALBUM_URLS_SQL, (self.namespace, *_ALBUM_PREFIXES))}
                        rows = db.execute('''
                            SELECT url, matches[1] FROM provider_cache
                            CROSS JOIN LATERAL regexp_matches((payload::json->>'body') COLLATE "C", %s, 'g') AS matches
                            WHERE namespace = %s AND status='ok' AND (url LIKE %s OR url LIKE %s)
                        ''', (pattern, self.namespace, *_ALBUM_PREFIXES))
                        for url, raw in rows:
                            if code := equivalent_isbn(raw):
                                index.setdefault(code, set()).add(url)
                except Exception as error:
                    # Degrade to no ISBN match and retry later; never raise out of enrichment.
                    logging.getLogger(__name__).warning('Bedetheque ISBN index scan failed: %s', error)
                    self._album_isbns_expires = monotonic() + 900
                    return self._album_isbns.get(isbn, set()).copy()
                self._album_isbns, self._album_urls, self._album_built = index, urls, True
                self._album_isbns_expires = monotonic() + 86400
            elif self._album_built:
                self._index_new_pages()
            return self._album_isbns.get(isbn, set()).copy()

    def _index_new_pages(self) -> None:
        """Index album pages that another process retained after the build. The URL list is cheap: the bodies
        are not read, and only the pages not yet indexed are fetched. A failure keeps the current index."""
        try:
            with self._database.connection() as db:
                new = [row[0] for row in db.execute(_ALBUM_URLS_SQL, (self.namespace, *_ALBUM_PREFIXES))
                       if row[0] not in self._album_urls]
                if not new:
                    return
                pages = db.execute("SELECT url, payload::json->>'status', payload::json->>'body' FROM provider_cache "
                                   'WHERE namespace = %s AND url = ANY(%s)', (self.namespace, new)).fetchall()
        except Exception as error:
            logging.getLogger(__name__).warning('Bedetheque ISBN index refresh failed: %s', error)
            return
        for url, status, body in pages:
            if status == 'ok' and body:
                self._add_page(url, _album_codes(body))

    def _add_page(self, url: str, codes: set[str]) -> None:
        self._album_urls.add(url)
        for code in codes:
            self._album_isbns.setdefault(code, set()).add(url)

    def get(self, url: str) -> dict[str,Any] | None:
        with self._database.connection() as db:
            rows=operational_records(db,'provider_cache','WHERE namespace=%s AND url=%s',(self.namespace,url))
            value: dict[str,Any] | None=rows[0][-1] if rows else None
            return value

    def retain(self, url: str, value: dict[str,Any]) -> None:
        album = url.startswith(tuple(prefix[:-1] for prefix in _ALBUM_PREFIXES))
        body = value.get('body')
        album_body = body if album and value.get('status') == 'ok' and isinstance(body, str) else ''
        codes = _album_codes(album_body)
        with self._database.connection(write=True) as db:
            # RETURNING reads the exact row replaced by the upsert, including after a concurrent insert.
            row = db.execute(
                "INSERT INTO provider_cache(namespace,url,payload) VALUES (%s,%s,%s) "
                "ON CONFLICT(namespace,url) DO UPDATE SET payload=excluded.payload "
                "RETURNING CASE WHEN %s AND old.status='ok' THEN old.payload::json->>'body' END",
                (self.namespace, url, encode(value), album)).fetchone()
            sync(db,'provider_cache',(self.namespace,url),value)
            previous = (row[0] or '') if row else ''
            if album and previous != album_body and _album_codes(previous) != codes:
                db.execute("INSERT INTO collection_checkpoints(kind,payload) VALUES ('provider-album-cache',to_json(gen_random_uuid())::text) "
                           "ON CONFLICT(kind) DO UPDATE SET payload=excluded.payload")
        if album_body:
            with self._album_isbns_lock:
                if self._album_isbns_expires != float('-inf'):  # never built: the first lookup builds it
                    self._add_page(url, codes)


@dataclass(frozen=True)
class _RetirementView:
    acquisitions: dict[str, Any]
    sources: frozenset[str]


class NativeHistory:
    """Keyed native effect phases. The path records provenance, never authority."""
    def __init__(self, directory: Path, *, database: Database | None = None):
        self._database = database if database is not None else Database.configured(directory)

    def routing(self, *, pids: list[str] | None = None) -> dict[str,Any]:
        if pids is not None:
            with self._database.connection() as db:
                return {'schema': 1, 'packages': dict(operational_records(
                    db, 'routing_packages', 'WHERE pid=ANY(%s)', (pids,)))}
        def load(db: DeadlineConnection) -> Any:
            return {'schema':1,'packages':{key:record for key,record in operational_records(db,'routing_packages','ORDER BY pid')}}
        from library.versioned import cached
        value: dict[str, Any] = cached(self._database, 'routing', ('routing_packages','routing_members'), load)
        return value

    def route(self, pid: str, value: dict[str,Any]) -> None:
        with self._database.connection(write=True) as db:
            guards(db,{'routing-package:'+pid})
            db.execute('INSERT INTO routing_packages(pid,payload) VALUES (%s,%s) ON CONFLICT(pid) DO UPDATE SET payload=excluded.payload',(pid,encode(value)))
            sync(db,'routing_packages',(pid,),value)

    RETIREMENT_TABLES = ('retirement_acquisitions', 'retired_packages', 'retired_links')

    @staticmethod
    def _load_retirements(db: DeadlineConnection, sources: list[str] | None = None) -> dict[str, Any]:
        where = 'WHERE source=ANY(%s) ' if sources is not None else ''
        params = (sources,) if sources is not None else ()
        acquisitions = dict(operational_records(db, 'retirement_acquisitions', where + 'ORDER BY source', params))
        packages = {(source, pid): record for source, pid, record in
                    operational_records(db, 'retired_packages', where, params)}
        for source, pid, _, record in operational_records(
                db, 'retired_links', where + 'ORDER BY source,pid,position', params):
            packages[source, pid]['links'].append(record)
        for (source, pid), package in packages.items():
            acquisitions[source]['packages'][pid] = package
        return {'schema': 1, 'acquisitions': acquisitions}

    def retirements(self, *, sources: list[str] | None = None) -> dict[str, Any]:
        if sources is not None:
            with self._database.connection() as db:
                return self._load_retirements(db, sources)

        def load(db: DeadlineConnection) -> dict[str, Any]:
            value = self._load_retirements(db)
            cursor = db.execute('SELECT source FROM retirement_cursor WHERE singleton=1').fetchone()
            if cursor:
                value['cursor'] = cursor[0]
            return value

        from library.versioned import cached
        value: dict[str, Any] = cached(
            self._database, 'retirements', (*self.RETIREMENT_TABLES, 'retirement_cursor'), load)
        return value

    def _retirement_view(self) -> _RetirementView:
        from library.versioned import cached
        from retirement_history import validate_history

        def load(db: DeadlineConnection) -> _RetirementView:
            acquisitions = validate_history(self._load_retirements(db))['acquisitions']
            return _RetirementView(acquisitions, frozenset(acquisitions))

        value: _RetirementView = cached(
            self._database, 'validated-retirements', self.RETIREMENT_TABLES, load, detached=False)
        return value

    def retirement_sources(self) -> frozenset[str]:
        return self._retirement_view().sources

    def pending_releases(self) -> dict[str, Any]:
        from library.versioned import cached
        from retirement_history import validate_history

        def load(db: DeadlineConnection) -> dict[str, Any]:
            sources = [source for source, in db.execute(
                "SELECT source FROM retirement_acquisitions WHERE phase='deleting' AND release")]
            if not sources:
                return {}
            records = validate_history(self._load_retirements(db, sources))['acquisitions']
            return {source: record for source, record in records.items() if len(record['packages']) == 1}

        return dict(cached(self._database, 'pending-releases', self.RETIREMENT_TABLES, load))

    def _snapshot_acquisitions(self) -> dict[str, Any]:
        """Private read-only cache for retained_snapshot. It detaches the data it returns."""
        return self._retirement_view().acquisitions

    def retire(self, source: str, value: dict[str,Any]) -> None:
        with self._database.connection(write=True) as db:
            guards(db,{'retirement-acquisition:'+source})
            retain_retirement(db,source,value)

    def retirement_cursor(self, source: str) -> None:
        with self._database.connection(write=True) as db:
            db.execute('INSERT INTO retirement_cursor VALUES (1,%s) ON CONFLICT(singleton) DO UPDATE SET source=excluded.source',(source,))


class CopyOperations:
    def __init__(self, database: Database, namespace: str):
        if namespace != 'admission':
            raise LibraryError('Invalid copy operation scope')
        self._database=database;self.namespace=namespace

    def get(self, identity: str) -> dict[str, Any] | None:
        with self._database.connection() as db:
            rows = copy_records.records(db, 'WHERE (o.namespace,o.id)=(%s,%s)', (self.namespace, identity))
            return rows[0] if rows else None

    def admission(self, asset: str, operation: str) -> dict[str, Any] | None:
        with self._database.connection() as db:
            return copy_records.admission(db, asset, operation)

    def pending_classified_records(self) -> list[dict[str, Any]]:
        with self._database.connection() as db:
            return copy_records.records(db, """
                WHERE o.namespace=%s AND o.status='classified'
                    AND o.phase IN ('transforming','prepared','verified','published')
                ORDER BY o.created_at, o.id
                """, (self.namespace,))

    def has_nonterminal(self, asset: str | None = None) -> bool:
        scope = ' AND asset=%s' if asset is not None else ''
        params = (self.namespace, asset) if asset is not None else (self.namespace,)
        with self._database.connection() as db:
            row = db.execute("""
                SELECT EXISTS (SELECT 1 FROM copy_operations WHERE namespace=%s
                    AND phase NOT IN ('committed','interrupted','capacity_aborted')
                """ + scope + ')', params).fetchone()
            return bool(row and row[0])

    def records(self) -> list[dict[str, Any]]:
        with self._database.connection() as db:
            return copy_records.records(db, 'WHERE o.namespace=%s ORDER BY o.id', (self.namespace,))

    def for_asset(self, asset: str, applies: Callable[[dict[str, Any], str], bool]) -> list[dict[str, Any]]:
        with self._database.connection() as db:
            records = copy_records.records(db, 'WHERE o.namespace=%s AND o.asset=%s ORDER BY o.id',
                                           (self.namespace, asset))
            return [record for record in records if applies(record, asset)]

    def prepare(self, value: dict[str, Any], *, expected: str) -> OperationalCompletion | None:
        with self._database.connection() as db:
            row = db.execute('SELECT phase FROM copy_operations WHERE (namespace,id)=(%s,%s)',
                             (self.namespace, value['id'])).fetchone()
        if row == ('committed',):
            return None
        return OperationalCompletion(self.namespace, value['id'], expected, value)

    def phase(self, value: dict[str, Any], *, expected: str | None = None) -> None:
        with self._database.connection(write=True) as db:
            guards(db, {'copy-operation:' + self.namespace + ':' + value['id']})
            if expected is None:
                copy_records.insert(db, self.namespace, value)
            else:
                copy_records.advance(db, self.namespace, value, expected)


def source_binding(db: DeadlineConnection, task: Task) -> dict[str,Any] | None:
    if not task.source:return None
    from library.codec import decode
    row=db.execute('SELECT i.binding,r.payload FROM source_inputs i JOIN source_registry r ON r.id=i.source '
        'WHERE i.source=%s AND i.entity=%s',(task.source,task.entity)).fetchone()
    if row is None:return None
    registration=decode(row[1])
    if registration['queue']!=task.stage:raise LibraryError('Invalid native registration queue')
    if row[0] is None:
        if registration.get('native'):raise LibraryError('Native source binding missing')
        return None
    binding: dict[str,Any]=decode(row[0])
    if binding.get('registration_kind')!=registration.get('kind','monitor'):
        raise LibraryError('Invalid native registration binding')
    return binding


def native_validation(*,tasks: list[Task],db: DeadlineConnection) -> tuple[str,set[str]]:
    values=[];keys:set[str]=set()
    for task in tasks:
        if not task.source:continue
        binding=source_binding(db,task)
        if binding is not None:
            keys.update(native_input_guards(binding))
            values.append([task.key,binding,native_input(db,binding,task.stage)])
        else:values.append([task.key,None])
    return digest(values),keys

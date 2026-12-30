"""Work items: one row per piece of work, state in real columns (state-column design).

No payload, no receipt, no guard, no generation. A worker takes one item with one statement
(FOR UPDATE SKIP LOCKED) and finishes it with a fencing check: the claim is (claimed_by, attempts); claimed_by carries a fresh suffix per claim, so a reset of attempts cannot revive a stale claim.
A worker that lost its claim cannot finish the item. One event row per state change.
"""
from __future__ import annotations

import hashlib
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from uuid import uuid4

from booksys_core.diagnostics import REASONS, WORK_STAGES, emit, opaque
from library.postgres import Database, DeadlineConnection
from library.primitives import LibraryError

STATES = ('ready', 'claimed', 'waiting', 'blocked', 'done', 'failed', 'superseded')
NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}')

DDL = """
CREATE TABLE IF NOT EXISTS work_items(
  stage       text COLLATE "C" NOT NULL,
  item        text COLLATE "C" NOT NULL,
  state       text COLLATE "C" NOT NULL DEFAULT 'ready'
              CHECK (state IN ('ready','claimed','waiting','blocked','done','failed','superseded')),  -- blocked: not claimable
  ready_at    timestamptz NOT NULL DEFAULT now(),   -- age for ordering: oldest first, survives a wait or a retry
  state_at    timestamptz NOT NULL DEFAULT now(),
  input_rev   text COLLATE "C" NOT NULL,
  method      text COLLATE "C" NOT NULL,
  source      text COLLATE "C" NOT NULL DEFAULT '',
  attempts    integer NOT NULL DEFAULT 0,
  last_error  text COLLATE "C" NOT NULL DEFAULT '',
  wait_reason text COLLATE "C" NOT NULL DEFAULT '',
  next_at     timestamptz NOT NULL DEFAULT now(),
  claimed_by  text COLLATE "C",
  claimed_at  timestamptz,
  completed_at timestamptz,
  PRIMARY KEY (stage, item));
CREATE INDEX IF NOT EXISTS work_ready ON work_items(stage, ready_at, item) WHERE state IN ('ready','waiting');
CREATE INDEX IF NOT EXISTS work_claim ON work_items(stage, claimed_at) WHERE state = 'claimed';
CREATE INDEX IF NOT EXISTS work_source ON work_items(source) WHERE source <> '';
CREATE INDEX IF NOT EXISTS work_active ON work_items(stage, next_at, ready_at, item)
    WHERE state IN ('ready','waiting') OR (state='blocked' AND wait_reason='effect_uncertain');
CREATE INDEX IF NOT EXISTS work_recent_copies ON work_items(completed_at DESC, item) WHERE stage='copies';
CREATE TABLE IF NOT EXISTS work_events(
  id        bigserial PRIMARY KEY,
  stage     text COLLATE "C" NOT NULL,
  item      text COLLATE "C" NOT NULL,
  at        timestamptz NOT NULL DEFAULT now(),
  from_state text COLLATE "C",
  to_state  text COLLATE "C" NOT NULL,
  detail    text COLLATE "C" NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS work_events_item ON work_events(stage, item, id);
DO $grants$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'booksys_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON work_items, work_events TO booksys_app;
    GRANT USAGE ON SEQUENCE work_events_id_seq TO booksys_app;
  END IF;
END $grants$;
"""


class WorkRefused(LibraryError):
    """The current input is outside the accepted scope."""

    reason = 'scope_refused'


class WorkHeld(LibraryError):
    """A missing proof or a conflicting target needs a qualified change."""

    def __init__(self, message: str, *, reason: str = 'operator_decision_pending', hold: str = ''):
        super().__init__(message)
        self.reason = reason
        self.hold = hold or reason


class WorkWait(LibraryError):
    """A shared dependency must recover before the work can proceed."""

    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Item:
    stage: str
    item: str
    input_rev: str
    method: str
    source: str
    attempts: int
    claimed_by: str
    ready_at: datetime
    recovery_only: bool = False


def retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(300 * 3 ** (max(1, attempts) - 1), 3600))


def _instant(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise LibraryError('Work item time needs a time zone')
    return value


class WorkItems:
    def __init__(self, database: Database, *, max_attempts: dict[str, int] | None = None, lease_seconds: int = 300,
                 lease_seconds_by_stage: dict[str, int] | None = None):
        self.db = database
        self.max_attempts = max_attempts or {}
        self.lease_seconds = lease_seconds
        self.lease_seconds_by_stage = dict(lease_seconds_by_stage or {})
        self._local = threading.local()            # one long-lived connection per thread: opening one costs 15 ms

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        """One transaction on the thread's connection. A broken connection is dropped; the next call reconnects."""
        import psycopg
        conn: Any = getattr(self._local, 'conn', None)
        if conn is None or conn.closed:
            conn = psycopg.connect(self.db.dsn, autocommit=True, connect_timeout=10)
            conn.execute(f'SET search_path TO {self.db.schema}')
            conn.execute("SET lock_timeout='5s'")
            conn.execute("SET statement_timeout='30s'")
            conn.execute('SET jit=off')           # see postgres.Database._open
            conn.execute("SET idle_in_transaction_session_timeout='60s'")
            self._local.conn = conn
        try:
            with conn.transaction():
                yield conn
            for report in getattr(conn, 'work_failures', None) or ():
                report()
        except psycopg.OperationalError:
            conn.close()
            self._local.conn = None
            raise
        finally:
            conn.work_failures = None

    def close(self) -> None:
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @staticmethod
    def upgrade(database: Database) -> None:
        """Additive and idempotent. Run with the migration role, never by the workers."""
        with database.connection(write=True) as db:
            db.execute(DDL)

    @staticmethod
    def _stage(stage: str) -> str:
        if not NAME.fullmatch(stage):
            raise LibraryError('Invalid stage name')
        return stage

    def add(self, stage: str, item: str, *, input_rev: str, method: str, source: str = '',
            next_at: datetime | None = None, now: datetime | None = None, replay: bool = False, blocked: str = '') -> str:
        """Create the work, or supersede it when its input changed. Returns created|same|superseded."""
        with self._tx() as db:
            return self.add_in(db, stage, item, input_rev=input_rev, method=method, source=source, next_at=next_at, now=now, replay=replay, blocked=blocked)

    def add_in(self, db: Any, stage: str, item: str, *, input_rev: str, method: str, source: str = '',
               next_at: datetime | None = None, now: datetime | None = None, replay: bool = False, blocked: str = '',
               matches_previous: Callable[[DeadlineConnection, str], bool] | None = None,
               same_input: tuple[str, ...] = ()) -> str:
        """Same as add, inside the caller's transaction (Store.commit creates the successors with the result).

        blocked is the reason an obligation gives (a source scan): the item is held until a later call gives none.
        Historical effect_uncertain rows are retried by claim().
        same_input lists other revisions of this input. A started or failed item keeps its revision and source."""
        stage, at = self._stage(stage), _instant(now)
        row = db.execute('SELECT input_rev, state, method, wait_reason FROM work_items WHERE stage=%s AND item=%s FOR UPDATE',
                         (stage, item)).fetchone()
        if row is None:
            db.execute('INSERT INTO work_items(stage,item,state,wait_reason,input_rev,method,source,ready_at,state_at,next_at) '
                       'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                       (stage, item, 'blocked' if blocked else 'ready', blocked, input_rev, method, source, at, at, next_at or at))
            db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,NULL,%s,'created')",
                       (stage, item, at, 'blocked' if blocked else 'ready'))
            return 'created'
        if row[0] in same_input and row[1] in ('claimed', 'waiting', 'blocked', 'failed'):
            input_rev = row[0]
        if row[0] == input_rev or (matches_previous is not None and matches_previous(db, row[0])):
            if row[0] != input_rev and row[1] != 'claimed':
                # Normalize an equivalent revision without resetting its work.
                # A running claim still has to finish against its original revision.
                db.execute('UPDATE work_items SET input_rev=%s WHERE stage=%s AND item=%s', (input_rev, stage, item))
            # Same input. A new step version re-runs unfinished work, and finished work only when the obligation says replay.
            if row[2] != method and row[1] != 'superseded' and (row[1] != 'done' or replay) and row[1] != 'claimed':
                state = 'blocked' if blocked else 'ready'
                db.execute("UPDATE work_items SET state=%s, method=%s, attempts=0, last_error='', wait_reason=%s, state_at=%s, "
                           "next_at=%s, completed_at=NULL WHERE stage=%s AND item=%s",
                           (state, method, blocked, at, next_at or at, stage, item))
                db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,%s,%s,'method changed')",
                           (stage, item, at, row[1], state))
                return 'superseded'
            if blocked and (row[1] in ('ready', 'waiting')
                            or (row[1] == 'blocked' and row[3] not in (blocked, 'effect_uncertain'))):
                db.execute("UPDATE work_items SET state='blocked', wait_reason=%s, state_at=%s WHERE stage=%s AND item=%s", (blocked, at, stage, item))
                db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,%s,'blocked',%s)", (stage, item, at, row[1], blocked))
            elif not blocked and row[1] == 'blocked' and row[3] != 'effect_uncertain':
                db.execute("UPDATE work_items SET state='ready', wait_reason='', state_at=%s, next_at=%s WHERE stage=%s AND item=%s", (at, next_at or at, stage, item))
                db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,'blocked','ready','obligation unblocked')", (stage, item, at))
            if next_at is not None and row[1] in ('ready', 'waiting'):
                # The obligation moves its due time forward (never back): the old _discover took the later due time.
                db.execute("UPDATE work_items SET next_at=%s WHERE stage=%s AND item=%s AND next_at < %s", (next_at, stage, item, next_at))
            return 'same'
        if row[1] == 'claimed':
            # The running step keeps its claim; the new input is recorded and applies after it ends.
            db.execute("UPDATE work_items SET input_rev=%s, method=%s, source=%s WHERE stage=%s AND item=%s",
                       (input_rev, method, source, stage, item))
            db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,'claimed','claimed','input changed during the step')",
                       (stage, item, at))
            return 'superseded'
        db.execute("UPDATE work_items SET state=%s, input_rev=%s, method=%s, source=%s, attempts=0, last_error='', wait_reason=%s, "
                   "ready_at=%s, state_at=%s, next_at=%s, claimed_by=NULL, claimed_at=NULL, completed_at=NULL "
                   "WHERE stage=%s AND item=%s", ('blocked' if blocked else 'ready', input_rev, method, source, blocked, at, at, next_at or at, stage, item))
        db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,%s,%s,'input changed')",
                   (stage, item, at, row[1], 'blocked' if blocked else 'ready'))
        return 'superseded'

    def claim(self, stage: str, worker: str, *, now: datetime | None = None,
              batch_phase: str = '', batch_members: list[str] | None = None,
              item: str | None = None, method: str | tuple[str, ...] | None = None,
              expired_methods: tuple[str, ...] = (), wait_for_stage: str | None = None,
              recovery_items: list[str] | None = None) -> Item | None:
        """Take the oldest runnable item of a stage. One statement; two workers never take one item."""
        from library.processing_scope import SCOPED_STAGES, adult_claim_parameters, adult_only_enabled, adult_scope_ctes

        stage, at = self._stage(stage), _instant(now)
        adult_only = adult_only_enabled()
        if adult_only and stage == 'collection':
            return None
        priority = "CASE source WHEN 'new' THEN 0 WHEN 'unresolved' THEN 1 WHEN 'backfill' THEN 1 ELSE 2 END, " if stage == 'evidence' else ''
        if stage == 'reading-retire':
            # The catch-up of earlier publications must not delay a new one.
            priority = ("(SELECT created_at FROM copy_operations WHERE namespace='admission' AND id=work_items.input_rev)"
                        " DESC NULLS LAST, ")
        elif stage == 'reading':
            # A repeated check of an earlier hold must not delay a new publication.
            priority = "starts_with(last_error, 'operator_decision_pending'), "
        expired = "state='claimed' AND claimed_at < %(n)s - make_interval(secs => %(l)s)"
        eligible = ("((state IN ('ready','waiting') OR (state='blocked' AND wait_reason='effect_uncertain')) AND next_at <= %(n)s)"
                    f" OR ({expired})")
        if stage == 'evidence' and batch_phase == 'finished':
            # Drain the saved results first. New work cannot join a finished batch and would defer at once, forever.
            priority = 'CASE WHEN item=ANY(%(members)s) THEN 0 ELSE 1 END, ' + priority
        if stage == 'evidence' and batch_phase:
            # Held backfill stays unclaimed. A saved result is fresh proof for a terminal member.
            if batch_phase == 'finished':
                eligible = (f"(({eligible}) AND (item=ANY(%(members)s) OR source NOT IN ('backfill','unresolved')))"
                            " OR (item=ANY(%(members)s) AND (state IN ('failed','done','blocked','superseded') "
                            "OR (state='waiting' AND starts_with(last_error, 'batch_pending '))))")
            else:
                eligible = (f"({eligible}) AND item<>ALL(%(members)s) "
                            "AND (%(collecting)s OR source NOT IN ('backfill','unresolved'))")
        parameters: dict[str, Any] = {'s': stage, 'n': at, 'l': self.lease_seconds_by_stage.get(stage, self.lease_seconds),
                                      'w': worker, 'recovery': worker}
        if item is not None:
            parameters['item'] = item
            eligible = f"({eligible}) AND item=%(item)s"
        if method is not None:
            parameters['methods'] = [method] if isinstance(method, str) else list(method)
            eligible = f"({eligible}) AND (method=ANY(%(methods)s)"
            if expired_methods:
                parameters['expired_methods'] = list(expired_methods)
                eligible += f" OR ({expired} AND method=ANY(%(expired_methods)s))"
            eligible += ')'
        if wait_for_stage is not None:
            parameters['prerequisite'] = self._stage(wait_for_stage)
            # One primary-key lookup per eligible candidate, without a join over the other stage's queue.
            eligible = (f"({eligible}) AND NOT coalesce((SELECT state IN ('ready','claimed','waiting')"
                        " FROM work_items prerequisite WHERE stage=%(prerequisite)s AND item=work_items.item), FALSE)")
        if stage == 'evidence' and batch_phase:
            parameters['members'] = batch_members or []
            if batch_phase == 'finished':
                parameters['recovery'] = f'{worker}-{uuid4().hex}'
            else:
                parameters['collecting'] = batch_phase == 'collecting'
        recovery_only = 'FALSE'
        scope_ctes = ''
        if adult_only and stage in SCOPED_STAGES:
            scope_ctes = adult_scope_ctes(stage, eligible)
            scope = 'item IN (SELECT item FROM adult_items)'
            parameters.update(adult_claim_parameters())
            exceptions = ''
            if stage == 'evidence' and batch_phase == 'finished':
                exceptions = ' OR item=ANY(%(members)s)'
                recovery_only = f'NOT ({scope})'
            elif stage == 'copies':
                exceptions = """ OR (item, input_rev) IN (
                    SELECT op.asset, op.signature FROM copy_operations op
                    WHERE op.namespace='admission'
                      AND op.phase IN ('transforming','prepared','verified','published')
                )"""
                recovery_only = f'NOT ({scope})'
            elif stage == 'reading' and recovery_items:
                parameters['reading_recovery'] = recovery_items
                exceptions = ' OR item=ANY(%(reading_recovery)s)'
                recovery_only = f'NOT ({scope})'
            eligible = f'({eligible}) AND (({scope}){exceptions})'
        terminal = ("pick.state IN ('failed','done','blocked','superseded') AND pick.item=ANY(%(members)s)"
                    if stage == 'evidence' and batch_phase == 'finished' else 'FALSE')
        with self._tx() as db:
            row = db.execute(
                f"WITH {scope_ctes}pick AS (SELECT stage, item, state, ({recovery_only}) AS recovery_only"
                f" FROM work_items WHERE stage=%(s)s AND ({eligible})"
                f" ORDER BY {priority}ready_at, item LIMIT 1 FOR UPDATE SKIP LOCKED), "
                "upd AS (UPDATE work_items w SET state='claimed', claimed_at=%(n)s, state_at=%(n)s, "
                f"  claimed_by=CASE WHEN {terminal} THEN %(recovery)s ELSE %(w)s || ':' || gen_random_uuid()::text END, "
                f"  attempts=CASE WHEN {terminal} THEN 1 ELSE w.attempts+1 END "
                "  FROM pick WHERE w.stage=pick.stage AND w.item=pick.item "
                "  RETURNING w.stage, w.item, w.input_rev, w.method, w.source, w.attempts, w.claimed_by, w.ready_at, "
                "  pick.state AS before, pick.recovery_only), "
                "ev AS (INSERT INTO work_events(stage,item,at,from_state,to_state,detail) "
                "  SELECT stage, item, %(n)s, before, 'claimed', %(w)s FROM upd) "
                "SELECT stage, item, input_rev, method, source, attempts, claimed_by, ready_at, recovery_only FROM upd",
                parameters).fetchone()
        return Item(*row) if row else None

    def _finish(self, item: Item, to_state: str, *, detail: str, now: datetime | None, error: str = '', reason: str = '',
                next_at: datetime | None = None, refund: bool = False, failure_class: str = 'local_fault') -> bool:
        with self._tx() as db:
            return self.finish_in(db, item, to_state, detail=detail, now=now, error=error, reason=reason, next_at=next_at, refund=refund,
                                  failure_class=failure_class)

    def finish_in(self, db: Any, item: Item, to_state: str, *, detail: str = '', now: datetime | None = None, error: str = '',
                  reason: str = '', next_at: datetime | None = None, refund: bool = False,
                  failure_class: str = 'local_fault') -> bool:
        """Fenced end of a claim, inside the caller's transaction. False when the claim was lost."""
        at = _instant(now)
        previous = db.execute('SELECT last_error FROM work_items WHERE stage=%s AND item=%s FOR UPDATE',
                              (item.stage, item.item)).fetchone() if error else None
        row = db.execute(
            "UPDATE work_items SET "
            "state = CASE WHEN input_rev=%(rev)s THEN %(to)s ELSE 'ready' END, state_at=%(at)s, "
            "last_error = CASE WHEN input_rev=%(rev)s THEN %(err)s ELSE '' END, "
            "wait_reason = CASE WHEN input_rev=%(rev)s THEN %(why)s ELSE '' END, claimed_by=NULL, claimed_at=NULL, "
            "next_at = CASE WHEN input_rev=%(rev)s THEN coalesce(%(nx)s, next_at) ELSE %(at)s END, "
            "attempts = CASE WHEN input_rev=%(rev)s THEN attempts-%(refund)s ELSE 0 END, "
            "completed_at = CASE WHEN input_rev=%(rev)s AND %(to)s='done' THEN %(at)s ELSE completed_at END "
            "WHERE stage=%(st)s AND item=%(it)s AND state='claimed' AND claimed_by=%(w)s AND attempts=%(n)s "
            "RETURNING state, input_rev=%(rev)s",
            {'rev': item.input_rev, 'to': to_state, 'at': at, 'err': error, 'why': reason, 'nx': next_at, 'refund': int(refund),
             'st': item.stage, 'it': item.item, 'w': item.claimed_by, 'n': item.attempts}).fetchone()
        if row is None:
            return False            # the claim was lost: the caller must discard its result
        if error and row[1] and row[0] == 'waiting' and previous and previous[0] == error:
            return True
        if row[0] == 'failed':
            detail = f'class={failure_class} {detail or error}'
            refs = [{'kind': 'task', 'id': hashlib.sha256((item.stage + item.item).encode()).hexdigest()}]
            if item.item.startswith('source-') and opaque(item.item[7:]):
                refs.append({'kind': 'source', 'id': item.item[7:]})
            diagnostic_reason = error.partition(' ')[0]
            if getattr(db, 'work_failures', None) is None:
                db.work_failures = []
            db.work_failures.append(lambda: emit(
                service='collector' if item.stage == 'collection' else 'library',
                stage=WORK_STAGES.get(item.stage, 'diagnostics'),
                code='failed', reason=diagnostic_reason if diagnostic_reason in REASONS else 'step_failed',
                refs=refs, request_id=hashlib.sha256(item.item.encode()).hexdigest(), attempt=item.attempts,
                task_state='failed', failure_class=failure_class,
                **({'queue': item.stage} if item.stage in WORK_STAGES else {})))
        db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,'claimed',%s,%s)",
                   (item.stage, item.item, at, row[0], (detail or to_state if row[1] else 'input changed during the step')[:200]))
        return True

    def done(self, item: Item, *, detail: str = '', now: datetime | None = None) -> bool:
        return self._finish(item, 'done', detail=detail or 'done', now=now)

    def wait(self, item: Item, reason: str, until: datetime, *, now: datetime | None = None, error: str = '') -> bool:
        """A prerequisite is missing. No attempt is consumed; the oldest-first order is kept."""
        return self._finish(item, 'waiting', detail=reason, now=now, error=error, reason=reason, next_at=until, refund=True)

    def block(self, item: Item, reason: str, *, now: datetime | None = None, error: str = '') -> bool:
        """Hold a claimed item until discovery clears its prerequisite. Refund the attempt."""
        return self._finish(item, 'blocked', detail=error or reason, now=now, reason=reason, error=error, refund=True)

    def retry(self, item: Item, error: str, delay: timedelta, *, now: datetime | None = None) -> bool:
        """The step failed. Retry later, or fail for good at the stage limit."""
        with self._tx() as db:
            return self.retry_in(db, item, error, delay, now=now)

    def retry_in(self, db: Any, item: Item, error: str, delay: timedelta, *, now: datetime | None = None) -> bool:
        at = _instant(now)
        limit = self.max_attempts.get(item.stage)
        if limit is not None and item.attempts >= limit:
            return self.finish_in(db, item, 'failed', detail='attempts exhausted: ' + error, now=at, error=error)
        return self.finish_in(db, item, 'waiting', detail='retry: ' + error, now=at, error=error, reason='retry', next_at=at + delay)

    def fail(self, item: Item, error: str, *, now: datetime | None = None, failure_class: str = 'local_fault') -> bool:
        return self._finish(item, 'failed', detail=error, now=now, error=error, failure_class=failure_class)

    def claim_item(self, stage: str, item: str, worker: str, *, now: datetime | None = None) -> Item | None:
        """Take one named item that is ready (an operator command), not the oldest one."""
        stage, at = self._stage(stage), _instant(now)
        with self._tx() as db:
            row = db.execute(
                "WITH upd AS (UPDATE work_items w SET state='claimed', claimed_by=%(w)s || ':' || gen_random_uuid()::text, claimed_at=%(n)s, state_at=%(n)s, attempts=w.attempts+1 "
                "  WHERE w.stage=%(s)s AND w.item=%(i)s AND w.state IN ('ready','waiting') "
                "  RETURNING w.stage, w.item, w.input_rev, w.method, w.source, w.attempts, w.claimed_by, w.ready_at), "
                "ev AS (INSERT INTO work_events(stage,item,at,from_state,to_state,detail) SELECT stage, item, %(n)s, 'ready', 'claimed', %(w)s FROM upd) "
                "SELECT * FROM upd", {'s': stage, 'i': item, 'w': worker, 'n': at}).fetchone()
        return Item(*row) if row else None

    def release(self, stage: str, item: str, *, now: datetime | None = None, reason: str | None = None) -> bool:
        """Clear a block (operator or recovery proof). The item keeps its age."""
        at = _instant(now)
        with self._tx() as db:
            row = db.execute("UPDATE work_items SET state='ready', wait_reason='', state_at=%s, next_at=%s "
                             "WHERE stage=%s AND item=%s AND state='blocked' "
                             "AND (%s::text IS NULL OR wait_reason=%s) RETURNING 1",
                             (at, at, self._stage(stage), item, reason, reason)).fetchone()
            if row is None:
                return False
            db.execute("INSERT INTO work_events(stage,item,at,from_state,to_state,detail) VALUES (%s,%s,%s,'blocked','ready','released')", (stage, item, at))
            return True

    def counts(self, stage: str | None = None) -> dict[str, dict[str, int]]:
        """State counts per stage in one aggregate over the index."""
        with self._tx() as db:
            rows = db.execute("SELECT stage, state, count(*) FROM work_items WHERE (%s::text IS NULL OR stage=%s) GROUP BY 1,2", (stage, stage)).fetchall()
        result: dict[str, dict[str, int]] = {}
        for name, state, n in rows:
            result.setdefault(name, {})[state] = int(n)
        return result

    def events(self, stage: str, item: str, *, limit: int = 50) -> list[tuple[Any, ...]]:
        with self._tx() as db:
            return list(db.execute("SELECT at, from_state, to_state, detail FROM work_events WHERE stage=%s AND item=%s ORDER BY id DESC LIMIT %s",
                                   (stage, item, limit)).fetchall())

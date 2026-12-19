from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from contextlib import nullcontext

from booksys_core.diagnostics import context, emit, exception_details, opaque, diagnostic_text, work_diagnostic
from library.locking import commit_guard, effect_guard, mutation_guard
from library.primitives import LibraryError
from booksys_core.network_admission import before_native_write
from booksys_core.scheduler import Deferred
from booksys_core.values import seconds
from library.stage_model import Change, Obligation, StepResult, Task, instant

from library.stage_tasks import StageTasks
from library.work_items import Item, WorkItems, retry_delay

# Poll unmet routing prerequisites hourly. Queue and intake evidence can change without a new submission revision.
WAIT_BACKOFF = {
    'intake_pending': 300,  # Origin validation can change without a new copies revision.
    'retirement_prerequisites': 600,
    'native_package_unavailable': 300,
    'routing_prerequisites': 3600,
}
STAGE_OF = {'collection': 'collection', 'intake': 'local', 'evidence': 'local', 'metadata': 'identity',
            'copies': 'publication', 'reading': 'publication', 'reading-retire': 'retirement', 'routing': 'downloads', 'retirement': 'retirement'}
MAPPED = {'network_budget_wait': 'provider_wait', 'network_authority_unavailable': 'missing_dependency',
          'storage_wait': 'storage_busy'}


def task_view(item: Item, *, source_guard: str = '') -> Task:
    """The Task the business code expects. One attempt is one generation."""
    stamp = instant(item.ready_at)
    key = Obligation(item.stage, item.item, item.input_rev, item.method).key
    return Task(key, item.stage, item.item, item.input_rev, item.method, stamp, stamp, source=item.source,
                generation=item.attempts, attempts=item.attempts, status='active', source_guard=source_guard)


@dataclass(frozen=True)
class WorkBlock:
    """A blocked claim with no catalogue changes or external effects to commit."""

    reason: str
    diagnostic: dict[str, Any]


class WorkActor:
    def __init__(self, store: Any, work: WorkItems, queue: str, execute: Callable[[Task, datetime], str | StepResult | WorkBlock], *,
                 ready: Callable[[Task, datetime], str] = lambda task, stamp: '',
                 gate: Callable[[datetime], str] = lambda stamp: '',
                 clock: Callable[[], datetime] | None = None,
                 receipt: Callable[[Task], tuple[str, str] | StepResult] | None = None,
                 claim: Callable[[datetime], Item | None] | None = None,
                 after_done: Callable[[StepResult], None] | None = None):
        self.receipt, self.claim, self.after_done = receipt, claim, after_done
        self.store, self.work, self.queue = store, work, queue
        self.execute, self.ready, self.gate, self.clock = execute, ready, gate, clock
        self.worker = queue

    # -- reporting (same event codes as StageActor, so logs and health stay comparable) --
    def report(self, code: str, reason: str = 'none', *, item: Item | None = None, **fields: object) -> None:
        refs: list[dict[str, str]] = []
        extra: dict[str, Any] = {}
        if item is not None:
            refs = [{'kind': 'task', 'id': hashlib.sha256((item.stage + item.item).encode()).hexdigest()}]
            if item.item.startswith('source-') and opaque(item.item[7:]):
                refs.append({'kind': 'source', 'id': item.item[7:]})
            extra = {'refs': refs, 'request_id': hashlib.sha256(item.item.encode()).hexdigest(), 'attempt': item.attempts}
        emit(service='collector' if self.queue == 'collection' else 'library', stage=STAGE_OF[self.queue], queue=self.queue,
             code=code, reason=reason, **extra, **fields)

    def _now(self, now: datetime) -> datetime:
        return self.clock() if self.clock is not None else now

    def _task_for(self, item: Item) -> Task:
        """The task of a claim. A source item is bound to its journal input (guard) and, for routing, to its native attempt.

        Raises LibraryError('source_input_missing_or_changed' | 'source_changed_rescan_required') when the input moved.
        """
        if not item.source or item.stage == 'evidence':
            return task_view(item)
        with self.store._database.connection() as db:
            row = db.execute('SELECT guard FROM source_inputs WHERE source=%s AND entity=%s', (item.source, item.item)).fetchone()
            task = task_view(item, source_guard=row[0] if row else '')
            StageTasks._verify_source(db, task)
            task.native_attempt = StageTasks._bind_native_attempt(db, task)
        return task

    # -- the step --
    def step(self, *, now: datetime, gate_result: str | None = None) -> str:
        try:
            with context(queue=self.queue):
                outcome = self._step(now=now, gate_result=gate_result)
        except Exception as exc:
            details = exception_details(exc)
            self.report('failed', **{**details, **work_diagnostic(details)})
            raise
        return outcome

    def _step(self, *, now: datetime, gate_result: str | None) -> str:
        closed = self.gate(now) if gate_result is None else gate_result
        if closed:
            self.report('waiting', **work_diagnostic({'reason': MAPPED.get(closed, closed)}, deferred=True),
                        next_attempt=(now + timedelta(seconds=1)).astimezone(timezone.utc).isoformat())
            return closed
        stamp = self._now(now)
        if self.claim is not None:
            item = self.claim(stamp)
        elif self.queue == 'evidence':
            from library.evidence_stage import claim

            item = claim(self.store, self.work, self.worker, stamp)
        else:
            item = self.work.claim(self.queue, self.worker, now=stamp)
        if item is None:
            return 'idle'
        try:
            if item.stage == 'routing' and item.source:
                from library.codec import decode
                from library.primitives import digest
                with self.store._database.connection(write=True) as db:
                    if db.execute('SELECT 1 FROM source_inputs WHERE source=%s AND entity=%s', (item.source, item.item)).fetchone() is None:
                        for source, payload in db.execute('SELECT source,payload FROM retirement_acquisitions'):
                            retired = decode(payload)
                            if (retired.get('phase') == 'retired' and 'source-' + digest(source) == item.item.split(':')[-1]
                                    and digest(retired.get('submission')) == item.input_rev):
                                return 'done' if self.work.finish_in(db, item, 'superseded', now=self._now(now)) else 'idle'
            task = self._task_for(item)
            # A stale copy must settle or wait before any publication journal readback.
            reason = self.ready(task, self._now(now)) if item.stage == 'copies' else None
            if reason == 'superseded':
                if self.work.done(item, detail='Current copy projection is already admitted', now=self._now(now)):
                    self.report('completed', item=item, outcome='done')
                    return 'done'
                return 'idle'
            if reason != 'inputs_changed' and item.attempts > 1 and self.receipt is not None:
                settled = self._reconcile(item, task, now=self._now(now))
                if settled != 'absent':
                    return settled
            if reason != 'inputs_changed' and item.attempts > self.work.max_attempts.get(item.stage, item.attempts):
                raise LibraryError('Attempts exhausted after claim expiry')
            if reason is None:
                reason = self.ready(task, self._now(now))
            if reason:
                delay = timedelta(seconds=WAIT_BACKOFF.get(reason, 30))
                stamp = self._now(now)
                due = stamp + delay
                details = work_diagnostic({'reason': MAPPED.get(reason, reason)}, deferred=True)
                self.work.wait(item, reason, due, now=stamp, error=diagnostic_text(details))
                self.report('waiting', item=item, next_attempt=due.astimezone(timezone.utc).isoformat(), **details)
                return reason
            return self._run(item, task, now=self._now(now))
        except Deferred as exc:
            stamp = self._now(now)
            due = datetime.fromtimestamp(seconds(exc.record.get('not_before')), timezone.utc)
            if due <= stamp:
                due = stamp + timedelta(seconds=300)
            reason = exc.record.get('wait_reason') or 'processing_lock_busy'
            diagnostic = {**exception_details(exc), 'reason': MAPPED.get(reason, reason)}
            details = work_diagnostic(diagnostic, deferred=True)
            self.work.wait(item, reason, due, now=stamp, error=diagnostic_text(details))
            self.report('waiting', item=item, next_attempt=due.astimezone(timezone.utc).isoformat(),
                        outcome='defer', stack=diagnostic['stack'], **details)
            return 'defer'
        except Exception as exc:
            details = exception_details(exc)
            if item.stage == 'copies':
                if isinstance(exc, LibraryError) and exc.args == ('processing_lock_busy',):
                    details['reason'] = 'processing_lock_busy'
                reason = details['reason']
                if reason in ('processing_lock_busy', 'storage_busy'):
                    stamp = self._now(now)
                    self.work.wait(item, reason, stamp + timedelta(seconds=30), now=stamp,
                                   error=diagnostic_text(work_diagnostic(details, deferred=True)))
                    self._report_result(item, 'defer', details)
                    return 'defer'
            # Persist the same filtered cause that reaches stderr, never raw exception text.
            self.work.retry(item, diagnostic_text(work_diagnostic(details)), retry_delay(item.attempts), now=self._now(now))
            self._report_result(item, 'retry', details)
            return 'retry'

    def _acting(self, item: Item, task: Task | None = None) -> Any:
        """Before every external effect and every commit: this process must still hold the claim."""
        from contextlib import contextmanager

        @contextmanager
        def acting() -> Any:
            def check(db: Any) -> None:
                row = db.execute("SELECT input_rev FROM work_items WHERE stage=%s AND item=%s AND state='claimed' AND claimed_by=%s AND attempts=%s",
                                 (item.stage, item.item, item.claimed_by, item.attempts)).fetchone()
                if row is None or row[0] != item.input_rev:
                    raise LibraryError('Stale acting attempt')
                if task is not None and item.source and item.stage != 'evidence':
                    StageTasks._verify_source(db, task)      # the journal input is still the one this attempt started from

            def before_effect() -> None:
                with self.store._database.connection() as db:
                    check(db)

            before_effect()
            tokens = (effect_guard.set(before_effect), commit_guard.set(check), before_native_write.set(before_effect),
                      mutation_guard.set(lambda change: nullcontext()))
            try:
                yield
            finally:
                mutation_guard.reset(tokens[3])
                before_native_write.reset(tokens[2])
                commit_guard.reset(tokens[1])
                effect_guard.reset(tokens[0])
        return acting()

    def _commit(self, item: Item, step: StepResult, outcome: str, now: datetime) -> None:
        """Result, end of claim and successors in one transaction (Store.commit with the work claim)."""
        prepared = step.prepared
        diagnostic = step.diagnostic if outcome == 'done' else work_diagnostic(step.diagnostic, deferred=outcome == 'defer')
        self.store.commit(prepared.change if prepared else Change(), expected_revision=prepared.revision if prepared else 0,
                          conflict=prepared.conflict if prepared else None, work_claim=(self.work, item), now=now,
                          outcome=outcome, due_at=step.due_at, proof=diagnostic_text(diagnostic) if diagnostic else '', obligations=step.successors,
                          source_progress=step.source_progress, completions=prepared.completions if prepared else None)
        # No commit_key: the store derives it from the content, so an identical retry is idempotent and a different result
        # after a given-back attempt is a different commit (a key built from the attempt number collided: 49 lost results).

    def _reconcile(self, item: Item, task: Task, *, now: datetime) -> str:
        assert self.receipt is not None
        found = self.receipt(task)
        step = found if isinstance(found, StepResult) else StepResult(found[0])
        outcome = step.outcome
        if outcome == 'absent':
            return 'absent'
        if outcome != 'done':
            raise LibraryError('External readback did not resolve the effect')
        with self._acting(item):
            self._commit(item, step, 'done', now)
        self.report('recovered', item=item, outcome=outcome)
        return 'done'

    def _run(self, item: Item, task: Task, *, now: datetime) -> str:
        started = time.monotonic()
        self.report('started', item=item)
        with context(refs=[{'kind': 'task', 'id': task.key}],
                     request_id=hashlib.sha256(item.item.encode()).hexdigest(), attempt=item.attempts), self._acting(item, task):
            result = self.execute(task, now)
            if isinstance(result, WorkBlock):
                if not self.work.block(item, result.reason, now=now):
                    return 'idle'
                outcome, diagnostic = 'blocked', result.diagnostic
            else:
                step = result if isinstance(result, StepResult) else StepResult(result)
                outcome, diagnostic = step.outcome, step.diagnostic
                if outcome not in ('done', 'retry', 'defer'):
                    raise LibraryError('Unknown business step outcome')
                self._commit(item, step, outcome, now)
        if outcome == 'done' and self.after_done is not None:
            self.after_done(step)
        self._report_result(item, outcome, diagnostic, duration_ms=int((time.monotonic() - started) * 1000))
        return outcome

    def _report_result(self, item: Item, outcome: str, diagnostic: dict[str, Any], **fields: Any) -> None:
        reason = 'none'
        if outcome != 'done':
            # Input drift and exhausted attempts can change the requested outcome.
            try:
                with self.store._database.connection() as db:
                    row = db.execute('SELECT state,next_at FROM work_items WHERE stage=%s AND item=%s',
                                     (item.stage, item.item)).fetchone()
            except (LibraryError, OSError) as exc:
                # Observing the result must not turn an already committed success into another retry.
                self.report('degraded', item=item, **exception_details(exc))
                row = None
            if row is not None:
                fields['task_state'] = row[0]
                if row[0] == 'waiting':
                    fields['next_attempt'] = row[1].astimezone(timezone.utc).isoformat()
            details = work_diagnostic(diagnostic, deferred=outcome in ('defer', 'blocked'))
            reason = details.pop('reason')
            fields.update(details)
            fields.update({key: value for key, value in diagnostic.items()
                           if key in ('stack', 'cause_type')})
        if outcome != 'blocked':
            fields['outcome'] = outcome
        self.report('failed' if fields.get('task_state') == 'failed' else 'completed' if outcome == 'done' else 'waiting',
                    reason, item=item, **fields)

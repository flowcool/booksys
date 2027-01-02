"""One supervised direct-claim actor. Activation is a separate, exact-candidate step."""
from __future__ import annotations

import argparse
from functools import partial
from multiprocessing.connection import Connection
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import threading
import time
from typing import Any


from booksys_core.browser import Solver
from booksys_core.downloader import Pyload
from booksys_core.errors import CollectionError
from booksys_core.network_admission import RollingBudget
from library.launcher import verify_startup
from library.metadata import Providers
from library.primitives import LibraryError, lock
from library.stage_model import QUEUES
from library.stage_runtime import StageRuntime, TIMEOUTS
from library.stage_supervisor import copy_boundary, deadline, notify, supervise_copies
from library.locking import defer_contention


def verify_activation(root: Path) -> dict[str, Any]:
    # Lab rule (Florent 2026-11-17): a Komodo deploy needs no activation step. Only the record schema is checked;
    # the code digest, shared cgroup envelope, I/O device, receipt, mode and supervisor are no longer compared.
    from library.operational_state import RuntimeObservation
    from library.postgres import Database
    value = RuntimeObservation(Database.configured(root/'state')).activation()
    if value.get('schema') != 1:
        raise LibraryError('Unknown independent queue activation record')
    return dict(value)


def snapshot(runtime: StageRuntime) -> None:
    """One observer owns native GETs; no HTTP request dispatches this work."""
    from mirrors import logical_snapshot
    queue = logical_snapshot(runtime.client, runtime.collector/'mirror-routing.yaml')
    if not isinstance(queue, list):
        raise LibraryError('Invalid native observation')
    from library.operational_state import RuntimeObservation
    observation=RuntimeObservation(runtime.catalog.backend()._database)
    observation.publish(queue,at=time.time(),remaining=None,overshoot=None)


# Poll the native queue once per minute and escalate a snapshot failure after five minutes without a good observation.
def snapshot_failure_code(database: Any, *, now: float, limit: float = 300) -> str:
    """A failed snapshot is a warning first and an error once the last good one is old.

    On 2026-11-11 the snapshot failed every minute for 8 hours at level INFO and the whole
    pipeline waited on it without any visible error.
    """
    from library.operational_state import RuntimeObservation
    try:
        age = now - RuntimeObservation(database).capacity()['observed_at']
    except (LibraryError, OSError, KeyError):
        return 'failed'
    return 'failed' if age > limit else 'degraded'


def verify_budgets(state: Path) -> None:
    """Read retained allowances; a concurrent owner never means missing state."""
    for name in ('provider', 'native'):
        RollingBudget(state/f'{name}-admission.yaml').next_due()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('root', 'collector', 'reception', 'credentials'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--queue', choices=(*QUEUES, 'discovery', 'serial'), required=True)
    parser.add_argument('--endpoint', default='http://127.0.0.1:8000')
    parser.add_argument("--solver", default=os.environ.get("BOOKSYS_SOLVER_ENDPOINT", "http://127.0.0.1:8191/v1"))
    parser.add_argument("--byparr", dest="solver", help=argparse.SUPPRESS)
    args = parser.parse_args()
    split = os.environ.get('BOOKSYS_COPIES_SPLIT', '0')
    if args.queue == 'copies' and split not in ('0', '1'):
        raise LibraryError('BOOKSYS_COPIES_SPLIT must be 0 or 1')
    if args.queue == 'copies' and split == '1':
        if not os.environ.get('BOOKSYS_READING_ROOT'):
            raise LibraryError('Split copies require a reading root')
        from library.operational_state import RuntimeObservation
        from library.postgres import Database
        observation = RuntimeObservation(Database.configured(args.root/'state'))

        def heartbeat(stamp: float) -> None:
            try:
                observation.heartbeat('copies', at=stamp)
            except Exception as exc:
                from booksys_core.diagnostics import emit, exception_details
                emit(service='library', stage='diagnostics', queue='copies', code='degraded', **exception_details(exc))
            notify('WATCHDOG=1')

        supervise_copies(partial(run, args), heartbeat)
        return
    run(args)


def run(args: argparse.Namespace, lane: str = '', channel: Connection | None = None) -> None:
    from booksys_core.diagnostics import install_logging, emit, exception_details
    service = 'collector' if args.queue in ('collection', 'discovery') else 'retirement' if args.queue == 'retirement' else 'library'
    install_logging(service)
    emit(service=service, stage='diagnostics', queue=args.queue, code='started')
    activation = verify_activation(args.root)
    from library.runtime import lab_preflight
    lab_preflight(args.reception, args.root/'library', args.root/'state', (args.collector, args.credentials))
    verify_startup(args.root/'state', channels=True)
    os.environ['BOOKSYS_ADMISSION_STATE'] = str(args.root/'state')
    # Read existing authorities. Constructors must not create a fresh allowance.
    verify_budgets(args.root/'state')
    runtime = StageRuntime(args.root, args.reception, args.collector,
        providers=Providers(args.root/'state/library-provider-cache'),
        client=Pyload(args.endpoint, json.loads(args.credentials.read_text())['api_key']),
        browser=Solver(args.solver) if args.queue in ('collection', 'serial') else None)
    stop = threading.Event()
    def request_stop(*_: object) -> None:
        stop.set()  # Finish the current synchronous effect before releasing ownership.
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    def watchdog() -> None:
        # Use finite heartbeat freshness and health retries; a heartbeat proves liveness only.
        while not stop.wait(5):
            try:
                if channel is not None:
                    channel.send(time.time())
                    continue
                for queue in QUEUES if args.queue == 'serial' else (args.queue,):
                    from library.operational_state import RuntimeObservation
                    RuntimeObservation(runtime.catalog.backend()._database).heartbeat(queue,at=time.time())
            except Exception as exc:  # A busy database must not end the thread: a dead thread leaves the heartbeat stale forever.
                emit(service=service, stage='diagnostics', queue=args.queue, code='degraded', **exception_details(exc))
            notify('WATCHDOG=1')
    pulse = threading.Thread(target=watchdog, daemon=True)
    pulse.start()
    try:
        if args.queue == 'discovery':
            from library.telegram_pull import POLL_SECONDS, TelegramPull
            try:
                telegram = TelegramPull.configured(runtime.catalog)
            except LibraryError as exc:
                emit(service=service, stage='diagnostics', queue=args.queue, code='degraded',
                     reason='invalid_content', detail=str(exc))
                telegram = None
            with lock(args.root/'state/stage-discovery.lock', blocking=False):
                with (args.root/'state/library-cycle.lock').open('a') as serial:
                    fcntl.flock(serial, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    policy = runtime.tasks.policy
                    assert policy is not None
                    for queue in ('collection', 'routing'):
                        policy.register(queue, args.collector/'monitor.yaml')
                    notify('READY=1')
                    snapshot_at = time.monotonic()
                    telegram_at = snapshot_at
                    intake_at = snapshot_at + 5
                    release_at = snapshot_at + 10
                    trim_at = snapshot_at + 20
                    while not stop.is_set():
                        stamp = datetime.now(timezone.utc)
                        with defer_contention(), (args.root/"state/stage-checkpoint.lock").open("a") as boundary:
                            try:
                                fcntl.flock(boundary, fcntl.LOCK_SH | fcntl.LOCK_NB)
                            except BlockingIOError:
                                stop.wait(1)
                                continue
                            if telegram is not None and time.monotonic() >= telegram_at:
                                telegram_at = time.monotonic() + POLL_SECONDS
                                telegram.poll(now=stamp)
                            if time.monotonic() >= snapshot_at:
                                snapshot_at = time.monotonic() + 60
                                try:
                                    snapshot(runtime)
                                except (CollectionError, LibraryError, OSError) as exc:
                                    code = snapshot_failure_code(runtime.catalog.backend()._database, now=time.time())
                                    emit(service=service, stage='diagnostics', queue=args.queue, code=code, **exception_details(exc))
                                    pass  # Prior observation ages; disk workers defer safely.
                                try:
                                    from library.dependency_recovery import DependencyRecovery
                                    DependencyRecovery(args.root/'state/dependency-readiness.yaml').probe(
                                        runtime.business.providers, at=stamp.timestamp())
                                except (CollectionError, LibraryError, OSError) as exc:
                                    emit(service=service, stage='diagnostics', queue=args.queue, code='degraded', **exception_details(exc))
                                    pass  # Unproved recovery cannot reopen exhausted work.
                            runtime.discover_business(now=stamp)
                            if time.monotonic() >= trim_at:
                                trim_at = time.monotonic() + 300
                                # Discovery re-arms changed inputs and methods. Maintenance never resets failures.
                                try:
                                    from library.versioned import trim
                                    trim(runtime.catalog.backend()._database)  # keep table_changes small
                                except (CollectionError, LibraryError, OSError) as exc:
                                    emit(service=service, stage='diagnostics', queue=args.queue, code='degraded', **exception_details(exc))
                            if time.monotonic() >= release_at:
                                release_at = time.monotonic() + 30
                                try:
                                    from library.release import Release
                                    from library.retirement import Retirement
                                    from library.runtime import configured_scripts
                                    hooks = Retirement(runtime.client, runtime.catalog, args.reception, args.collector/'monitor.yaml',
                                                       args.collector/'state.yaml', scripts=configured_scripts())._hooks_safe
                                    moved = Release(runtime.client, runtime.catalog.backend()._database, args.reception,
                                                      args.collector, hooks_safe=hooks).run(limit=40)  # one delete call per batch
                                    if moved['released']:
                                        emit(service=service, stage='retirement', queue=args.queue, code='completed',
                                             detail=f"released={moved['released']} candidates={moved['candidates']}")
                                except (CollectionError, LibraryError, OSError) as exc:
                                    emit(service=service, stage='retirement', queue=args.queue, code='failed', **exception_details(exc))
                            runtime.tasks.scan_next(now=stamp)
                            try:
                                if time.monotonic() >= intake_at:
                                    before = runtime.tasks.changes
                                    runtime.native.discover_intake(runtime.tasks, now=stamp)
                                    # 100 sources per sweep: a sweep that changed nothing waits 30 s, one that did runs again in 5 s.
                                    intake_at = time.monotonic() + (30 if runtime.tasks.changes == before else 5)  # Revisit unchanged intake discovery after thirty seconds and changed passes after five seconds.
                            except (CollectionError, LibraryError, OSError) as exc:
                                emit(service=service, stage='diagnostics', queue=args.queue, code='degraded', **exception_details(exc))
                                pass  # Missing snapshot cannot create an intake obligation.
                        stop.wait(5)  # Wait five seconds between discovery loops; one-second polling consumed 35 percent of a CPU.
        else:
            expected_mode = 'serial' if args.queue == 'serial' else 'independent'
            if activation['mode'] != expected_mode:
                raise LibraryError('Dispatcher mode differs from selected activation')
            queues = QUEUES if args.queue == 'serial' else (args.queue,)
            actors = [] if lane == 'reading' else [runtime.actor(queue) for queue in queues]
            notify('READY=1')
            next_check: dict[str, float] = {}
            from library.reading_continuous import POLL_SECONDS, RETIRE_SECONDS, STEP_SECONDS, ReadingContinuous, service as reading_service
            reading: ReadingContinuous | None = None
            reading_enabled = args.queue == 'copies' and lane != 'private' and bool(os.environ.get('BOOKSYS_READING_ROOT'))
            reading_pass_seconds = 120
            if reading_enabled:
                try:
                    reading_pass_seconds = int(os.environ.get('BOOKSYS_READING_PASS_SECONDS', '120'))
                except ValueError as exc:
                    raise LibraryError('BOOKSYS_READING_PASS_SECONDS must be a positive integer') from exc
                if reading_pass_seconds <= 0:
                    raise LibraryError('BOOKSYS_READING_PASS_SECONDS must be a positive integer')
            reading_at = retirement_at = retirement_discovery_at = 0.0

            def retirement_slot() -> bool:
                nonlocal retirement_at, retirement_discovery_at
                if stop.is_set() or not isinstance(reading, ReadingContinuous):
                    return False
                tick = time.monotonic()
                claim = tick >= retirement_at
                discover = tick >= retirement_discovery_at
                if not (claim or discover):
                    return False
                outcome = ''
                try:
                    with copy_boundary(args.root/'state', 'reading-retire' if lane else ''), deadline(RETIRE_SECONDS):
                        if stop.is_set():
                            return False
                        outcome = reading.retire_step(discover=discover, claim=claim)
                except (LibraryError, OSError) as exc:
                    emit(service=service, stage='diagnostics', queue='copies', code='waiting',
                         **exception_details(exc))
                finished = time.monotonic()
                if discover:
                    retirement_discovery_at = finished + POLL_SECONDS
                if claim:
                    retirement_at = finished if outcome == 'done' else finished + POLL_SECONDS
                return True

            while not stop.is_set():
                retirement_ran = False
                if reading_enabled and time.monotonic() >= reading_at:
                    reading_until = time.monotonic() + reading_pass_seconds
                    try:
                        while not stop.is_set() and time.monotonic() < reading_until:
                            with deadline(STEP_SECONDS):
                                if reading is None:
                                    reading = reading_service(runtime.catalog, args.root/'library', args.reception)
                                result = reading.step()
                            if result not in ('done', 'retry', 'blocked'):
                                reading_at = time.monotonic() + POLL_SECONDS
                                break
                            retirement_ran = retirement_slot() or retirement_ran
                    except (LibraryError, OSError) as exc:
                        emit(service=service, stage='diagnostics', queue='copies', code='waiting',
                             **exception_details(exc))
                        reading_at = time.monotonic() + POLL_SECONDS
                for actor in actors:
                    if next_check.get(actor.queue, 0) > time.monotonic():
                        continue
                    # A reading pass can hold the loop for reading_pass_seconds. Give the copies stage the same
                    # budget: with one step per pass, one waiting item (oldest ready_at, 30 s backoff) took every
                    # claim and starved the copies queue (2026-12-05, 798 ready, 0 done for 3 h).
                    actor_until = time.monotonic() + (reading_pass_seconds if reading_enabled or lane == 'private' else 0)
                    while True:
                        with copy_boundary(args.root/'state', actor.queue if lane else ''), deadline(TIMEOUTS[actor.queue]):
                            if stop.is_set():
                                break
                            stamp = datetime.now(timezone.utc)
                            if (actor.queue == 'metadata' and runtime.business.providers.bdnex is not None
                                    and time.monotonic() >= next_check.get('bdnex', 0)):
                                next_check['bdnex'] = time.monotonic() + 60
                                try:
                                    from library.dependency_recovery import DependencyRecovery
                                    DependencyRecovery(args.root/'state/dependency-readiness.yaml').probe_bdnex(
                                        runtime.business.providers.bdnex, at=stamp.timestamp())
                                except (LibraryError, OSError) as exc:
                                    emit(service=service, stage='diagnostics', queue=actor.queue, code='degraded',
                                         **exception_details(exc))
                                stamp = datetime.now(timezone.utc)  # Keep the task claim time independent of probe latency.
                            if actor.queue == 'collection':
                                from booksys_core.scheduler import ScheduledCalls
                                try:
                                    ScheduledCalls(args.collector, runtime.native.browser).recover_cleanup()
                                except (CollectionError, LibraryError, OSError) as exc:
                                    emit(service=service, stage='diagnostics', queue=actor.queue, code='degraded', **exception_details(exc))
                            outcome = actor.step(now=stamp)  # Run one synchronous step per stage worker; independent stages may proceed in parallel.
                        if outcome in ('nas_unavailable', 'schema_invalid'):
                            next_check[actor.queue] = time.monotonic()+30  # Cache successful NAS sentinel checks for thirty seconds and back off unavailable stages for thirty seconds.
                            break
                        if outcome == 'idle':
                            next_check[actor.queue] = time.monotonic()+15     # Recheck an empty stage after fifteen seconds.
                            break
                        retirement_ran = retirement_slot() or retirement_ran
                        if stop.is_set() or time.monotonic() >= actor_until:
                            break
                if not retirement_ran:
                    retirement_slot()
                stop.wait(1)
            if isinstance(reading, ReadingContinuous):
                reading.close()
    finally:
        graceful = stop.is_set()
        stop.set()
        pulse.join(6)
        if graceful:
            emit(service=service, stage='diagnostics', queue=args.queue, code='completed', outcome='stopped')


if __name__ == '__main__':
    main()

"""WorkActor with a real Store on a disposable PostgreSQL (BOOKSYS_TEST_PG_DSN_FILE, mode 0600).

Proves the transaction shape of design.md section 9: result + end of claim + successor commit together or not at all.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from library.admission import projection
from library.catalog import Catalog
from library.operational_state import CopyOperations
from library.primitives import digest
from library.stage_model import METHODS
from library.stage_runtime import StageRuntime
from library.work_actor import WorkActor
from tests.copy_fixture import admission, copy_operation

T0 = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'BOOKSYS_TEST_PG_DSN_FILE is not set')
class WorkActorTests(unittest.TestCase):
    def setUp(self) -> None:
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        from postgres_fixture import create_store
        from library.primitives import empty
        from library.work_items import WorkItems
        from library.work_stages import work_stages
        self.dir = Path(tempfile.mkdtemp(prefix='work-actor-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.dir, ignore_errors=True))
        (self.dir / 'state').mkdir()
        self.store = create_store(self, self.dir / 'state', empty())
        WorkItems.upgrade(self.store._database)
        self.work = WorkItems(self.store._database, max_attempts={'intake': 3, 'copies': 3})
        self.addCleanup(self.work.close)
        os.environ['BOOKSYS_WORK_STAGES'] = 'intake,copies'
        self.addCleanup(lambda: os.environ.pop('BOOKSYS_WORK_STAGES', None))
        self.assertEqual(work_stages(), frozenset({'intake', 'copies'}))

    def actor(self, execute, queue='intake', **hooks):  # type: ignore[no-untyped-def]
        from library.work_actor import WorkActor
        clock = hooks.pop('clock', lambda: T0 + timedelta(minutes=5))
        return WorkActor(self.store, self.work, queue, execute, clock=clock, **hooks)

    def state(self, stage: str, item: str) -> str:
        with self.store._database.connection() as db:
            return str(db.execute('SELECT state FROM work_items WHERE stage=%s AND item=%s', (stage, item)).fetchone()[0])

    def test_adult_only_pauses_standard_intake_and_preserves_its_place(self) -> None:
        from library.telegram_paths import SCOPES
        from library.primitives import telegram_origin_folder
        from library.telegram_pull import TelegramPull, receipt_origin

        catalog = Catalog(self.store.directory, store=self.store)
        state = catalog.read()
        items = []
        for index, scope in enumerate(('BD_FrBe', 'BD_X18', 'BD_Adults'), 1):
            channel, topic = SCOPES[scope]
            key, origin = receipt_origin({
                'peer': channel, 'topic': topic, 'message': index,
                'path': f'{scope}/{index}_Album.cbz',
                'original_name': 'Album.cbz', 'size': 100, 'sha256': 'a' * 64,
                'completion_proof': 'native', 'completion_ref': f'receipts/{index}.json',
            }, scope)
            if scope == 'BD_Adults':
                path = str(telegram_origin_folder(channel, index) / origin['telegram']['original_name'])
                origin.update(source='external:' + path, path=path)
            state['origins'][key] = origin
            item = 'external-' + key
            self.work.add('intake', item, input_rev='r', method='m', now=T0 + timedelta(seconds=index))
            items.append(item)
        catalog.save(state, expected=state['revision'])

        now = T0 + timedelta(minutes=1)
        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '1', 'BOOKSYS_TELEGRAM_PULL': '1',
                                     'BOOKSYS_TELEGRAM_SCOPES': 'BD_FrBe,BD_X18,BD_Adults'}):
            self.assertEqual(TelegramPull.configured(catalog).scopes, ('BD_X18', 'BD_Adults'))
            for expected in items[1:]:
                claimed = self.work.claim('intake', 'worker', now=now)
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed.item, expected)
            self.assertIsNone(self.work.claim('intake', 'worker', now=now))
        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '0'}):
            resumed = self.work.claim('intake', 'worker', now=now)
            self.assertIsNotNone(resumed)
            self.assertEqual((resumed.item, resumed.ready_at, resumed.attempts),
                             (items[0], T0 + timedelta(seconds=1), 1))

    def test_adult_only_limits_asset_claims_and_preserves_saved_effects(self) -> None:
        catalog = Catalog(self.store.directory, store=self.store)
        state = catalog.read()
        standard, adult = 'a' * 64, 'b' * 64
        self.copies_asset(state, standard)
        self.copies_asset(state, adult)
        state['assets'][adult]['work_result'] = {
            'status': 'identified', 'work': {'family': 'BD_X18'},
        }
        catalog.save(state, expected=state['revision'])
        now = T0 + timedelta(minutes=1)

        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '1'}):
            for stage in ('evidence', 'metadata', 'copies', 'reading'):
                with self.subTest(stage=stage):
                    self.work.add(stage, standard, input_rev='c' * 64, method='m', now=T0)
                    self.work.add(stage, adult, input_rev='c' * 64, method='m', now=T0 + timedelta(seconds=1))
                    claimed = self.work.claim(stage, 'worker', now=now)
                    self.assertIsNotNone(claimed)
                    self.assertEqual(claimed.item, adult)
                    self.assertIsNone(self.work.claim(stage, 'worker', now=now))
            self.work.add('collection', 'mixed', input_rev='r', method='m', now=T0)
            self.assertIsNone(self.work.claim('collection', 'worker', now=now))
            self.work.add('routing', 'existing', input_rev='r', method='m', now=T0)
            claimed = self.work.claim('routing', 'worker', now=now)
            self.assertEqual(claimed.item, 'existing')

            proof = copy_operation(standard, standard[:32], phase='prepared')
            CopyOperations(self.store._database, 'admission').phase(proof)
            writer = Mock(side_effect=AssertionError('The adult pause allowed a new standard copy'))
            receipt = Mock(return_value=('absent', 'no durable result'))
            actor = self.actor(writer, queue='copies', receipt=receipt)
            actor.step(now=now)
            receipt.assert_called_once()
            writer.assert_not_called()
            claimed = self.work.claim('evidence', 'worker', now=now,
                                      batch_phase='finished', batch_members=[standard])
            self.assertEqual(claimed.item, standard)
            self.assertTrue(claimed.recovery_only)

    def test_adult_only_idle_copies_with_a_standard_backlog(self) -> None:
        catalog = Catalog(self.store.directory, store=self.store)
        state = catalog.read()
        for index in range(500):
            key = f'{index:064x}'
            self.copies_asset(state, key)
            self.work.add('copies', key, input_rev='r', method='m', now=T0)
        catalog.save(state, expected=state['revision'])

        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '1'}):
            self.assertIsNone(self.work.claim('copies', 'worker', now=T0))
        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '0'}):
            first = self.work.claim('copies', 'worker', now=T0)
            self.assertEqual((first.item, first.ready_at, first.attempts), ('0' * 64, T0, 1))

    def test_reading_does_not_replace_a_missing_recovery_journal_during_the_pause(self) -> None:
        from library.reading_continuous import ReadingContinuous

        catalog = Catalog(self.store.directory, store=self.store)
        publisher = Mock()
        reading = ReadingContinuous(catalog, self.dir / 'library', publisher, T0)
        self.addCleanup(reading.close)
        asset = 'a' * 64
        reading.records = {'old': {'asset': asset, 'pending': True}}
        reading.work.add('reading', asset, input_rev='r', method=reading.method, now=T0)
        # Discovery saw a pending journal. Only read it back, even if it is now absent.
        publisher.records.return_value = {}
        with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '1'}):
            self.assertEqual(reading.actor.step(now=T0, gate_result=''), 'defer')
        publisher.records.assert_called_once()
        publisher.publish.assert_not_called()

    def test_adult_only_stops_new_mixed_fallbacks_even_after_parking(self) -> None:
        from contextlib import nullcontext
        from mirror_routing import route_package

        source = 'https://bookys-ebooks.com/item'
        url = 'https://example.invalid/book'
        client = Mock()
        package = {'pid': 1, 'links': [{'fid': 1, 'url': url, 'status': 8}]}
        entry = {'package_id': 1, 'primary_links': [url]}
        with patch('mirror_routing.native_operation', return_value=nullcontext()), \
                patch('mirror_routing.owned_package', return_value=package), \
                patch('mirror_routing.NativeHistory') as history:
            history.return_value.retirements.return_value = {'schema': 1, 'acquisitions': {}}
            for packages in ({}, {'1': {'source': source, 'phase': 'stopped', 'kind': 'fallback',
                                        'fallback_host': 'example.invalid'}}):
                with self.subTest(packages=packages):
                    history.return_value.routing.return_value = {'schema': 1, 'packages': packages}
                    result = route_package(client, source, entry, {}, {'origins': {}}, self.dir / 'downloads',
                                           self.dir / 'mirror-routing.yaml', apply=True, allow_new_fallback=False)
                    self.assertEqual(result['outcome'], 'fallback_paused')
            client.call.assert_not_called()
            history.return_value.route.assert_not_called()

    def copies_actor(self, execute: Mock) -> WorkActor:
        runtime = StageRuntime(self.dir, self.dir / 'reception', self.dir / 'collector',
                               providers=Mock(), client=None, browser=None, isolated=True)
        self.enterContext(patch.object(runtime.business, 'execute', execute))
        actor: WorkActor = runtime.actor('copies')
        actor.clock = None  # Use the replay timestamps for both claims and deferrals.
        self.addCleanup(actor.work.close)
        return actor

    def copies_asset(self, state: dict[str, Any], key: str, *, validated_origin: bool = True) -> None:
        state['assets'][key] = {'sha256': key, 'status': 'validated', 'size': 100, 'format': 'cbz', 'origins': []}
        if validated_origin:
            self.copies_origin(state, key, key)

    def copies_origin(self, state: dict[str, Any], key: str, checksum: str, *, fid: int = 1) -> str:
        source = 'https://example.invalid/' + key
        oid = digest({'source': source, 'pid': 1, 'fid': fid})
        state['origins'][oid] = {'source': source, 'pid': 1, 'fid': fid, 'path': f'{key}-{fid}.cbz',
                                 'sha256': checksum, 'availability': 'validated'}
        if oid not in state['assets'][key]['origins']:
            state['assets'][key]['origins'].append(oid)
        return oid

    def enqueue_copy(self, state: dict[str, Any], key: str, *, now: datetime) -> None:
        self.work.add('copies', key, input_rev=projection(state, key)['signature'], method=METHODS['copies'], now=now)

    def test_stale_copy_finishes_only_when_the_current_projection_is_admitted(self) -> None:
        catalog = Catalog(self.store.directory, store=self.store)
        state = catalog.read()
        already_admitted = '4' * 64
        awaiting_admission = '5' * 64
        old_signature = 'a' * 64
        operations = CopyOperations(self.store._database, 'admission')
        for key in (already_admitted, awaiting_admission):
            self.copies_asset(state, key, validated_origin=key == already_admitted)
            current = projection(state, key)
            operation = copy_operation(key, key[:32], status=current['status'], phase='committed',
                                       target=current['target'],
                                       signature=current['signature'] if key == already_admitted else 'b' * 64)
            operations.phase(operation)
            state['assets'][key]['admission'] = admission(operation)
        catalog.save(state, expected=state['revision'])
        execute = Mock(side_effect=AssertionError('Stale task reached the copy writer'))
        actor = self.copies_actor(execute)
        with patch('library.stage_runtime.require_nas'), \
                patch.object(actor, 'receipt', side_effect=AssertionError('Stale task opened a copy journal')) as receipt:
            for key, outcome, expected in ((already_admitted, 'done', 'done'),
                                           (awaiting_admission, 'inputs_changed', 'waiting')):
                with self.subTest(asset=key):
                    self.work.add('copies', key, input_rev=old_signature, method=METHODS['copies'], now=T0)
                    claim = self.work.claim('copies', 'previous-worker', now=T0)
                    assert claim is not None
                    self.work.retry(claim, 'interrupted', timedelta(0), now=T0)
                    # An interrupted claim can exceed the normal retry limit.
                    with patch.dict(actor.work.max_attempts, copies=1):
                        self.assertEqual(actor.step(now=T0), outcome)
                    self.assertEqual(self.state('copies', key), expected)
            receipt.assert_not_called()
        execute.assert_not_called()

    def test_waiting_copies_claims_are_bounded_and_backlog_drains(self) -> None:
        catalog = Catalog(self.store.directory, store=self.store)
        state = catalog.read()
        waiting = '0' * 64
        backlog = [f'{index:064x}' for index in range(1, 43)]
        self.copies_asset(state, waiting, validated_origin=False)
        for key in backlog:
            self.copies_asset(state, key)
        catalog.save(state, expected=state['revision'])
        self.enqueue_copy(state, waiting, now=T0 - timedelta(minutes=1))
        for key in backlog:
            self.enqueue_copy(state, key, now=T0)

        execute = Mock(return_value='done')
        actor = self.copies_actor(execute)
        with patch('library.stage_runtime.require_nas'), patch.object(actor, 'report'):
            for offset in range(0, 3600, 30):
                actor.step(now=T0 + timedelta(seconds=offset))

        claims = [at for at, _, target, _ in self.work.events('copies', waiting, limit=250) if target == 'claimed']
        counts = self.work.counts('copies')['copies']
        self.assertEqual((len(claims), counts.get('done', 0)), (12, 42))
        self.assertEqual(counts, {'done': 42, 'waiting': 1})
        self.assertEqual([call.args[0].entity for call in execute.call_args_list], backlog)

    def test_waiting_copy_rechecks_current_origin_after_restart(self) -> None:
        self.enterContext(patch('library.stage_runtime.require_nas'))
        catalog = Catalog(self.store.directory, store=self.store)
        key, replacement = 'a' * 64, 'b' * 64
        state = catalog.read()
        self.copies_asset(state, key, validated_origin=False)
        catalog.save(state, expected=state['revision'])
        self.enqueue_copy(state, key, now=T0)
        execute = Mock(return_value='done')
        actor = self.copies_actor(execute)
        self.assertEqual(actor.step(now=T0), 'intake_pending')

        state = catalog.read()
        oid = self.copies_origin(state, key, key)
        catalog.save(state, expected=state['revision'])
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=1)), 'idle')

        # The origin becomes invalid again before the next claim.
        state = catalog.read()
        state['origins'][oid]['availability'] = 'rejected'
        catalog.save(state, expected=state['revision'])
        actor.work.close()
        actor = self.copies_actor(execute)
        self.assertEqual(actor.step(now=T0 + timedelta(seconds=299)), 'idle')
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=5)), 'intake_pending')

        # The same download slot now holds a validated file with a different hash.
        state = catalog.read()
        self.copies_asset(state, replacement, validated_origin=False)
        state['assets'][replacement]['origins'].append(oid)
        self.copies_origin(state, key, replacement)
        catalog.save(state, expected=state['revision'])
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=10)), 'intake_pending')

        state = catalog.read()
        self.copies_origin(state, key, key, fid=2)
        catalog.save(state, expected=state['revision'])
        self.enqueue_copy(state, key, now=T0 + timedelta(minutes=11))  # Rediscovery of the same revision.
        self.assertEqual(actor.step(now=T0 + timedelta(seconds=899)), 'idle')
        execute.assert_not_called()
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=15)), 'done')
        execute.assert_called_once()
        self.assertEqual((execute.call_args.args[0].entity, execute.call_args.args[0].attempts), (key, 1))
        self.assertEqual(self.state('copies', key), 'done')

    def test_routing_prerequisites_wait_one_hour_before_reclaim(self) -> None:
        from library.work_actor import WorkActor

        self.work.add('routing', 'package', input_rev='r', method='m', now=T0)
        actor = WorkActor(self.store, self.work, 'routing', lambda task, now: self.fail('Routing must wait for prerequisites'),
                          ready=lambda task, now: 'routing_prerequisites')
        self.assertEqual(actor.step(now=T0), 'routing_prerequisites')
        self.assertEqual(self.state('routing', 'package'), 'waiting')

        # Discovery can see the same submission again before the next check.
        rediscovered = T0 + timedelta(minutes=5)
        self.work.add('routing', 'package', input_rev='r', method='m', now=rediscovered)
        self.assertEqual(actor.step(now=rediscovered), 'idle')
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=59, seconds=59)), 'idle')
        self.assertEqual(actor.step(now=T0 + timedelta(hours=1)), 'routing_prerequisites')

    def test_browser_deferred_keeps_deadline_without_spending_attempt(self):
        from booksys_core.scheduler import Deferred, Schedule
        from booksys_core.browser_outcomes import Outcome, BrowserOutcome
        from booksys_core.diagnostics import exception_details
        due = T0 + timedelta(minutes=20)
        schedule = Schedule({}, timestamp=T0.timestamp())
        schedule.record_outcome('source', Outcome('remote_rate_limited', 'remote',
                                retry_after_state='valid', retry_after_seconds=1200), timestamp=T0.timestamp())
        def execute(task, now):
            raise Deferred(schedule.record)
        self.work.add('intake', 'source', input_rev='r', method='m', now=T0)
        actor = self.actor(execute)
        self.assertEqual(actor.step(now=T0), 'defer')
        self.assertEqual(self.state('intake', 'source'), 'waiting')
        with self.store._database.connection() as db:
            error = db.execute("SELECT last_error FROM work_items WHERE stage='intake' AND item='source'").fetchone()[0]
        self.assertEqual(error, 'remote_rate_limited exception_type=Deferred Remote rate limited')
        self.assertIsNone(self.work.claim('intake', 'next', now=due - timedelta(seconds=1)))
        item = self.work.claim('intake', 'next', now=due)
        self.assertEqual(item.attempts, 1)
        self.assertEqual(exception_details(Deferred(schedule.record))['exception_type'], 'Deferred')
        self.assertEqual(exception_details(BrowserOutcome(Outcome('browser_timeout', 'local')))['exception_type'], 'BrowserOutcome')

    def test_copies_contention_defers_at_attempt_limit(self) -> None:
        from unittest.mock import Mock
        from library.primitives import LibraryError, LibraryLockBusy
        from library.work_actor import WorkActor

        self.work.max_attempts['copies'] = 1
        for key, error, reason in (
            ('publication-lock', LibraryLockBusy('Another library operation is active'), 'processing_lock_busy'),
            ('catalogue-lock', LibraryError('processing_lock_busy'), 'processing_lock_busy'),
            ('database-lock', LibraryError('storage_busy'), 'storage_busy'),
            ('invalid-copy', LibraryError('Admission journal missing'), ''),
        ):
            with self.subTest(key=key):
                execute = Mock(side_effect=error)
                self.work.add('copies', key, input_rev='r', method='m', now=T0)
                outcome = WorkActor(self.store, self.work, 'copies', execute).step(now=T0)
                with self.store._database.connection() as db:
                    state, attempts, wait_reason, due = db.execute(
                        "SELECT state,attempts,wait_reason,next_at FROM work_items WHERE stage='copies' AND item=%s",
                        (key,)).fetchone()

                if reason:
                    self.assertEqual((outcome, state, attempts, wait_reason), ('defer', 'waiting', 0, reason))
                    self.assertGreater(due, T0)
                else:
                    self.assertEqual((outcome, state, attempts), ('retry', 'failed', 1))

    def test_wrapped_storage_outage_keeps_age_and_refunds_after_database_recovers(self) -> None:
        from psycopg.errors import DiskFull

        def execute(task, now):
            try:
                raise DiskFull('shared resources exhausted')
            except DiskFull as exc:
                raise RuntimeError('Intake save failed') from exc

        self.work.add('intake', 'asset', input_rev='r', method='m', now=T0)
        run = Mock(side_effect=execute)
        actor = self.actor(run, clock=None)
        with patch.object(self.work, 'wait', side_effect=DiskFull):
            self.assertEqual(actor.step(now=T0), 'defer')
        self.assertEqual(self.state('intake', 'asset'), 'claimed')
        for hours in (1, 2, 3, 4):
            self.assertEqual(actor.step(now=T0 + timedelta(hours=hours)), 'defer')
        self.assertEqual(run.call_count, 4)
        with self.store._database.connection() as db:
            state, attempts, ready, due, error = db.execute(
                "SELECT state,attempts,ready_at,next_at,last_error FROM work_items WHERE stage='intake'"
            ).fetchone()
        self.assertEqual((state, attempts, ready, due), ('waiting', 0, T0, T0 + timedelta(hours=4, minutes=1)))
        self.assertIn('PostgreSQL storage or shared memory exhausted', error)
        run.side_effect = None
        run.return_value = 'done'
        self.assertEqual(actor.step(now=due), 'done')

    def test_statement_deadlines_spend_attempts_and_lock_waits_do_not(self) -> None:
        from psycopg import Connection, errors

        def execute(task, now):
            with self.store._database.connection(write=True, seconds=1) as db:
                if task.attempts == 1 and now == T0:
                    db.execute('SELECT singleton FROM meta FOR UPDATE')
                elif task.attempts == 1:
                    db.execute("SET LOCAL statement_timeout = '10ms'")
                    db.execute('SELECT pg_sleep(0.1)')
                elif task.attempts == 2:
                    db.deadline = 0
                    db.execute('SELECT 1')
                else:
                    with patch.object(Connection, 'wait', side_effect=errors._WaitTimeout):
                        db.execute('SELECT 1')
            self.fail('The operation should have timed out')

        self.work.add('intake', 'asset', input_rev='r', method='m', now=T0)
        actor = self.actor(execute, clock=None)
        with self.store._database.connection(write=True) as db:
            db.execute('SELECT singleton FROM meta FOR UPDATE')
            self.assertEqual(actor.step(now=T0), 'defer')
        with self.store._database.connection() as db:
            self.assertEqual(db.execute(
                "SELECT state,attempts,wait_reason FROM work_items WHERE stage='intake'"
            ).fetchone(), ('waiting', 0, 'storage_busy'))
        for minutes in (1, 6, 21):
            self.assertEqual(actor.step(now=T0 + timedelta(minutes=minutes)), 'retry')
        with self.store._database.connection() as db:
            state, attempts, error = db.execute(
                "SELECT state,attempts,last_error FROM work_items WHERE stage='intake'"
            ).fetchone()
        self.assertEqual((state, attempts), ('failed', 3))
        self.assertTrue(error.startswith('operation_timeout '))

    def test_provider_outage_waits_even_at_the_attempt_limit(self) -> None:
        from urllib.error import URLError

        from library.stage_model import StepResult

        self.work.max_attempts['metadata'] = 1
        self.work.add('metadata', 'asset', input_rev='r', method='m', now=T0)
        execute = Mock(side_effect=[StepResult('retry', diagnostic={'reason': 'provider_unavailable'}),
                                    URLError(TimeoutError())])
        run = self.actor(execute, queue='metadata', clock=None)
        for minutes in (0, 15):
            self.assertEqual(run.step(now=T0 + timedelta(minutes=minutes)), 'defer')
            with self.store._database.connection() as db:
                self.assertEqual(db.execute(
                    "SELECT state,attempts,next_at FROM work_items WHERE stage='metadata'"
                ).fetchone(), ('waiting', 0, T0 + timedelta(minutes=minutes + 15)))

    def test_refunded_routing_outage_reads_back_before_another_effect(self) -> None:
        from library.stage_model import StepResult

        self.work.add('routing', 'asset', input_rev='r', method='m', now=T0)
        run = Mock(return_value=StepResult('retry', diagnostic={'reason': 'provider_unavailable'}))
        receipt = Mock(return_value=('done', 'existing receipt'))
        actor = self.actor(run, queue='routing', clock=None, receipt=receipt)
        self.assertEqual(actor.step(now=T0), 'defer')
        receipt.assert_not_called()
        self.assertEqual(actor.step(now=T0 + timedelta(minutes=15)), 'done')
        receipt.assert_called_once()
        run.assert_called_once()

    def test_native_refusal_keeps_three_attempts_and_reads_back(self) -> None:
        from booksys_core.errors import NativeRefusal

        self.work.max_attempts['routing'] = 3
        self.work.add('routing', 'asset', input_rev='r', method='m', now=T0)
        run = Mock(side_effect=NativeRefusal('pyLoad rejected get_package_data'))
        receipt = Mock(return_value=('absent', 'no effect'))
        actor = self.actor(run, queue='routing', clock=None, receipt=receipt)
        for minutes, state in ((0, 'waiting'), (5, 'waiting'), (20, 'failed')):
            self.assertEqual(actor.step(now=T0 + timedelta(minutes=minutes)), 'retry')
            self.assertEqual(self.state('routing', 'asset'), state)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(receipt.call_count, 2)
        self.assertIn('class=local_fault attempts exhausted: submission_refused',
                      self.work.events('routing', 'asset')[0][3])

    def test_nested_failure_keeps_request_and_attempt_when_refs_change(self):
        from unittest.mock import patch
        from booksys_core.diagnostics import event, emit
        def execute(task, now):
            emit(service='collector', stage='collection', code='failed', reason='unknown_effect',
                 refs=[{'kind': 'source', 'id': 'synthetic-source'}])
            raise OSError('synthetic failure')
        self.work.add('intake', 'source', input_rev='r', method='m', now=T0)
        events = []
        with patch('booksys_core.diagnostics._default') as sink:
            sink.emit.side_effect = lambda value: events.append(value) or True
            self.assertEqual(self.actor(execute).step(now=T0), 'retry')
        failures = [event(**{k: v for k, v in value.items() if k not in
                    ('schema', 'event_id', 'at', 'level')}) for value in events if value['code'] in ('failed', 'waiting')]
        self.assertEqual(len(failures), 2)
        self.assertEqual([value['code'] for value in failures], ['failed', 'waiting'])
        self.assertEqual(failures[1]['task_state'], 'waiting')
        self.assertEqual(failures[1]['outcome'], 'retry')
        self.assertEqual(failures[1]['next_attempt'], (T0 + timedelta(minutes=10)).isoformat())
        self.assertEqual(failures[0]['refs'], [{'kind': 'source', 'id': 'synthetic-source'}])
        self.assertEqual(failures[0]['request_id'], failures[1]['request_id'])
        self.assertEqual([value['attempt'] for value in failures], [1, 1])

    def test_evidence_exception_keeps_type_and_filtered_message_at_attempt_limit(self):
        from unittest.mock import patch
        from booksys_core.diagnostics import event
        from booksys_core.errors import ResultInputsChanged

        def execute(task, now):
            raise ResultInputsChanged('Evidence result conflicts with current input {"api_key": "CANARY"}')

        self.work.max_attempts['evidence'] = 1
        self.work.add('evidence', 'asset', input_rev='r', method='m', now=T0)
        events = []
        with patch('booksys_core.diagnostics._default') as sink:
            sink.emit.side_effect = lambda value: events.append(event(**value)) or True
            self.assertEqual(self.actor(execute, queue='evidence').step(now=T0), 'retry')
        failed = [value for value in events if value['code'] == 'failed']
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]['task_state'], 'failed')
        self.assertEqual(failed[0]['failure_class'], 'local_fault')
        self.assertTrue(self.work.events('evidence', 'asset')[0][3].startswith('class=local_fault '))
        self.assertEqual(failed[0]['reason'], 'inputs_changed')
        self.assertEqual(failed[0]['exception_type'], 'ResultInputsChanged')
        self.assertEqual(failed[0]['message'], 'Evidence result conflicts with current input {[private field]}')
        with self.store._database.connection() as db:
            error = db.execute("SELECT last_error FROM work_items WHERE stage='evidence' AND item='asset'").fetchone()[0]
        self.assertIn('inputs_changed exception_type=ResultInputsChanged', error)
        self.assertIn(failed[0]['message'], error)
        self.assertNotIn('CANARY', error)














if __name__ == '__main__':
    unittest.main()

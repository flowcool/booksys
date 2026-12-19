"""Native bounded stage adapters keep exact source and package ownership."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import os

from library.native_stages import NativeStages
from library.source_tasks import SourcePolicy
from library.stage_tasks import StageTasks
from library.catalog import empty, Catalog
from postgres_fixture import create_store
from library.operational_state import CollectorState, NativeHistory
from library.primitives import digest

AT = datetime(2026, 11, 9, tzinfo=timezone.utc)
SOURCE = 'https://www.bookys-ebooks.com/123-album'

class NativeStageTests(unittest.TestCase):
    def test_collection_method_change_rearms_exhausted_task_on_source_rescan(self):
        from library.stage_model import METHODS
        from library.work_items import WorkItems
        old_method = 'collection-step-v3-browser-budget'
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, BOOKSYS_WORK_STAGES='collection'):
            root = Path(directory)
            store = create_store(self, root, empty())
            WorkItems.upgrade(store._database)
            state = CollectorState(root)
            state.category('https://www.bookys-ebooks.com/category', {'deep_page': 6})
            tasks = StageTasks(store, policy=SourcePolicy(root/'task-policy.yaml', store=store))
            work = WorkItems(store._database, max_attempts={'collection': 3})
            self.addCleanup(work.close)
            at = AT
            with patch.dict(METHODS, collection=old_method):
                self.assertFalse(tasks.scan('collection', root/'monitor.yaml', now=at).blocked)
                for attempt in range(1, 4):
                    exhausted = work.claim('collection', 'old-release', now=at)
                    self.assertIsNotNone(exhausted)
                    self.assertEqual(exhausted.attempts, attempt)
                    work.retry(exhausted, 'BrowserOutcome: browser_timeout',
                               timedelta(minutes=5), now=at)
                    at += timedelta(minutes=5)
                self.assertEqual(work.counts('collection'), {'collection': {'failed': 1}})
                work.close()  # A restart and elapsed time must not reset the allowance.
                self.assertFalse(tasks.scan('collection', root/'monitor.yaml', now=at).blocked)
                self.assertIsNone(work.claim('collection', 'same-release', now=at))
            self.assertFalse(tasks.scan('collection', root/'monitor.yaml', now=at).blocked)
            rearmed = work.claim('collection', 'fixed-release', now=at)
            self.assertIsNotNone(rearmed, 'The fixed collection method must re-arm the exhausted task')
            self.assertEqual((rearmed.item, rearmed.input_rev), (exhausted.item, exhausted.input_rev))
            self.assertNotEqual(rearmed.method, old_method)
            self.assertEqual(rearmed.attempts, 1)
            work.done(rearmed, now=at)
            self.assertFalse(tasks.scan('collection', root/'monitor.yaml', now=at).blocked)
            self.assertIsNone(work.claim('collection', 'fixed-release', now=at))

    def test_collection_continuation_commits_with_claim_and_resumes_without_duplicates(self):
        from unittest.mock import Mock
        from library.work_items import WorkItems
        from library.work_actor import WorkActor
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, BOOKSYS_WORK_STAGES='collection'):
            root = Path(directory)
            store = create_store(self, root, empty())
            WorkItems.upgrade(store._database)
            work = WorkItems(store._database, max_attempts={'collection': 3})
            self.addCleanup(work.close)
            state = CollectorState(root)
            category = 'https://www.bookys-ebooks.com/category'
            state.category(category, {'deep_page': 6})
            sources = [f'https://www.bookys-ebooks.com/{number}-synthetic' for number in range(21)]
            for source in sources:
                state.capture(source, {'title': 'Synthetic', 'downloads': {}, 'complete_hosters': ['*']})
            policy = SourcePolicy(root/'task-policy.yaml', store=store)
            tasks = StageTasks(store, policy=policy)
            client = Mock()
            def call(method):
                if method == 'status_server':
                    return {'pause': False, 'download': True}
                self.assertIn(method, ('get_queue_data', 'get_collector_data'))
                self.assertNotIn('continuation', state.monitor()['categories'][category])
                return []
            client.call.side_effect = call
            submitted = []
            def submit(source, record, journal, path):
                self.assertNotIn(source, submitted)
                submitted.append(source)
                entry = {'status': 'queued', 'package_id': len(submitted)}
                journal['submissions'][source] = entry
                state.submission(source, entry)
            client.submit.side_effect = submit
            native = NativeStages(Catalog(root, store=store), root, root, root, browser=Mock(), client=client)
            actor = WorkActor(store, work, 'collection', lambda task, stamp: native.execute(task, now=stamp),
                              after_done=native.export_completed_pass)
            with patch('booksys_core.collection.ScheduledCalls'), \
                    patch('booksys_core.collection.catalogue', return_value=(sources, None)) as pages, \
                    patch('booksys_core.collection.CRAWL_PAGES', 1):
                tasks.scan('collection', root/'monitor.yaml', now=AT)
                self.assertEqual(actor.step(now=AT), 'done')
                self.assertEqual(len(submitted), 20)
                self.assertFalse((root/'catalogue.yaml').exists())
                self.assertTrue(state.monitor()['categories'][category]['continuation'])
                # Complete fiches are outside this test's category work.
                for source in sources[:20]:
                    state.fiche(source, {'status': 'complete'})
                resumed_at = datetime.fromisoformat(state.monitor()['categories'][category]['last_cycle'])
                tasks.scan('collection', root/'monitor.yaml', now=resumed_at)
                self.assertEqual(actor.step(now=resumed_at), 'done')
                self.assertEqual(submitted, sources)
                self.assertTrue((root/'catalogue.yaml').exists())
                self.assertTrue((root/'all-links.txt').exists())
                self.assertEqual(pages.call_count, 1)
                self.assertNotIn('continuation', state.monitor()['categories'][category])


    def test_routing_reads_only_its_retirement_before_the_effect_guard(self) -> None:
        from types import SimpleNamespace
        from typing import Any
        from unittest.mock import Mock

        from library.stage_model import METHODS, Obligation, Task
        from booksys_core.errors import CollectionError
        from mirror_routing import route_package
        from retirement_history import evidence_digest

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector = root / 'collector'
            store = create_store(self, collector, empty())
            state = CollectorState(collector)
            history = NativeHistory(collector)
            url = 'https://host.invalid/file'
            package = {'pid': 1, 'name': 'Booksys-owned', 'folder': 'owned',
                       'links': [{'fid': 2, 'url': url, 'status': 2}]}
            entry: dict[str, Any] = {'status': 'queued', 'package_id': 1, 'name': package['name']}
            state.capture(SOURCE, {'title': 'Synthetic', 'downloads': {'1': {'hoster': 'Host', 'urls': [url]}}})
            candidate = {'phase': 'retired', 'source': SOURCE, 'submission': entry,
                         'packages': {'1': package}, 'origins': {}, 'routing': {}, 'files': {}, 'unrelated': {}}
            proof = {**candidate, 'evidence_digest': evidence_digest(candidate)}
            history.retire(SOURCE, proof)
            history.retire(SOURCE + '-unrelated', {**proof, 'evidence_digest': 'bad'})
            native = Mock(return_value=package)
            adapter = NativeStages(Catalog(collector, store=store), root / 'reception', root / 'library',
                                   collector, browser=None, client=SimpleNamespace(call=native))

            def task_for(submission: dict[str, Any]) -> Task:
                state.submission(SOURCE, submission)
                work = Obligation('routing', 'source-' + digest(SOURCE), digest(submission), METHODS['routing'])
                return Task(work.key, work.stage, work.entity, work.input_revision, work.method, None, AT.isoformat())

            retired_task = task_for(entry)
            with patch.object(NativeHistory, 'retirements', autospec=True, side_effect=NativeHistory.retirements) as reads, \
                    patch('mirrors.public_hosts') as hosts:
                self.assertEqual(adapter.ready(retired_task, now=AT), '')
                self.assertEqual(adapter.execute(retired_task, now=AT).outcome, 'done')
                self.assertEqual([item.kwargs for item in reads.call_args_list],
                                 [{'sources': [SOURCE]}] * 3)
                hosts.assert_not_called()
                native.assert_not_called()

            path = collector / 'mirror-routing.yaml'
            for changed in ({**entry, 'name': 'Booksys-reused'}, {**entry, 'links': [url]}):
                with self.assertRaisesRegex(CollectionError, 'submission ownership changed'):
                    route_package(adapter.client, SOURCE, changed, {}, {}, root / 'reception', path)
            for record, error in (
                ({**proof, 'evidence_digest': 'bad'}, 'Retirement evidence changed'),
                ({**proof, 'phase': 'deleting'}, 'Removal intent needs reconciliation'),
            ):
                history.retire(SOURCE, record)
                with self.assertRaisesRegex(CollectionError, error):
                    route_package(adapter.client, SOURCE, entry, {}, {}, root / 'reception', path)
            native.assert_not_called()

            history.retire(SOURCE, {**candidate, 'phase': 'prepared', 'evidence_digest': evidence_digest(candidate)})
            for primary in ({'primary_links': [url]}, {'primary_host': 'Host', 'links': [url]}, {}):
                with self.subTest(primary=primary), patch('mirrors.public_hosts', return_value={
                        'hosts': {'host': {'status': True, 'domains': ['host.invalid']}}}) as hosts:
                    task = task_for({**entry, **primary})
                    native.reset_mock()
                    result = adapter.execute(task, now=AT)
                    self.assertEqual(result.outcome, 'retry')
                    self.assertIn('Every primary member needs technical proof', result.diagnostic['detail'])
                    native.assert_called_once_with('get_package_data', package_id=1)
                    self.assertEqual(hosts.call_count, 0 if primary else 1)

    def test_routing_recovery_reads_back_a_lost_move_without_resend(self):
        from booksys_core.network_admission import RollingBudget, NativeMutation
        from library.stage_model import Obligation
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector = root/'collector'
            store = create_store(self, collector, empty())
            budget = RollingBudget.create(collector/'native-admission.yaml', requests=30, period=60)
            entry = {'status': 'queued', 'package_id': 1, 'name': 'Booksys-owned'}
            CollectorState(collector).submission(SOURCE, entry)
            operation = {'source': SOURCE, 'pid': 1, 'name': entry['name'], 'phase': 'intent',
                         'kind': 'park', 'original_files': [[2, 'https://host.invalid/file']]}
            journal = collector/'mirror-routing.yaml'
            NativeHistory(collector).route('1', operation)
            mutation = NativeMutation(collector, 'routing:'+SOURCE, journal)
            with mutation.hold():
                mutation.prepare()
            calls = []
            def native_call(method, *, write=False, **parameters):
                self.assertFalse(write)
                calls.append(method)
                self.assertEqual(method, 'get_package_data')
                return {'pid': 1, 'name': entry['name'], 'dest': 0,
                        'links': [{'fid': 2, 'url': 'https://host.invalid/file'}]}
            adapter = NativeStages(Catalog(collector, store=store), root/'reception', root/'library', collector,
                                   browser=None, client=SimpleNamespace(admission=budget, call=native_call))
            from library.stage_model import Task
            work = Obligation('routing', 'source-'+digest(SOURCE), '1', 'v1')
            task = Task(work.key, work.stage, work.entity, work.input_revision, work.method, None, AT.isoformat())
            outcome, proof = adapter.receipt(task)
            self.assertEqual(outcome, 'absent')
            self.assertTrue(proof)
            self.assertEqual(mutation.read()['state'], 'resolved')
            self.assertEqual(NativeHistory(collector).routing()['packages']['1']['phase'], 'parked')
            self.assertEqual(calls, ['get_package_data'])




class SnapshotFreshnessTests(unittest.TestCase):
    def test_queue_snapshot_age_never_blocks_a_stage(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock, patch
        from library.native_stages import NativeStages
        from library.primitives import LibraryError
        from library.stage_model import Task
        stages = object.__new__(NativeStages)
        stages.snapshots = object()
        stages.catalog = MagicMock()
        stages.binding = MagicMock(side_effect=LibraryError('stop after freshness'))
        now = datetime(2026, 11, 11, tzinfo=timezone.utc)
        task = MagicMock(spec=Task)
        task.stage = 'retirement'
        for age, expected in ((120, 'native_prerequisites_unavailable'), (900, 'native_prerequisites_unavailable')):
            with patch('library.native_stages.RuntimeObservation') as observation:
                observation.return_value.queue.return_value = ([], now.timestamp() - age)
                self.assertEqual(stages.ready(task, now=now), expected)


class BudgetReserveTests(unittest.TestCase):
    def test_reserve_waits_until_enough_slots_fit_the_window(self):
        from booksys_core.network_admission import RollingBudget
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector = root/'collector'
            create_store(self, collector, empty())
            budget = RollingBudget.create(collector/'native-admission.yaml', requests=30, period=60)
            base = AT.timestamp()
            for index in range(20):
                budget.debit(timestamp=base + index)
            now = base + 20
            self.assertLessEqual(budget.next_due(timestamp=now), now)
            self.assertLessEqual(budget.next_due(timestamp=now, reserve=10), now)
            self.assertEqual(budget.next_due(timestamp=now, reserve=16), base + 5 + 60)
            self.assertEqual(budget.next_due(timestamp=now, reserve=99), base + 19 + 60)


class QueueSnapshotCacheTests(unittest.TestCase):
    def test_queue_snapshot_is_decoded_once_per_publication(self):
        from unittest.mock import patch
        from library.operational_state import RuntimeObservation
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = create_store(self, root, empty())
            observation = RuntimeObservation(store._database)
            packages = [{'pid': 1, 'name': 'one', 'links': [{'fid': 5, 'status': 0}]},
                        {'pid': 2, 'name': 'two', 'links': []}]
            observation.publish(packages, at=100.0, remaining=None, overshoot=None)
            first, at = observation.queue()
            self.assertEqual((first, at), (packages, 100.0))
            first[0]['links'].clear()  # a caller mutation must not reach the cache
            with patch('library.operational_state.decode', side_effect=AssertionError('decoded again')):
                second, _ = observation.queue()
            self.assertEqual(second, packages)
            observation.publish(packages[:1], at=200.0, remaining=None, overshoot=None)
            third, at = observation.queue()
            self.assertEqual((len(third), at), (1, 200.0))

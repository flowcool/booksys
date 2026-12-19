"""Measure writes at the native discovery and collection boundaries."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from postgres_fixture import create_store

from library.catalog import empty
from library.operational_state import CollectorState
from library.primitives import LibraryError, digest
from library.source_tasks import SourcePolicy
from library.stage_model import Scan, StepResult, Task
from library.stage_tasks import StageTasks
from library.store import Store
from library.work_actor import WorkActor, task_view
from library.work_items import WorkItems


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class SourceInputWriteTests(unittest.TestCase):
    def test_collection_poll_only_writes_changed_inputs(self) -> None:
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, BOOKSYS_WORK_STAGES='collection'), \
                patch('library.stage_model.SOURCE_PAGE', 2):
            root = Path(directory)
            store: Store = create_store(self, root, empty())  # type: ignore[no-untyped-call]
            WorkItems.upgrade(store._database)
            work = WorkItems(store._database)
            self.addCleanup(work.close)
            state = CollectorState(root)
            category = 'https://collection.invalid/category'
            state.category(category, {'deep_page': 6})
            submissions = ('https://collection.invalid/album-1', 'https://collection.invalid/album-2')
            for index, identity in enumerate(submissions, 1):
                state.submission(identity, {'status': 'queued', 'package_id': index})
            journal = root / 'monitor.yaml'
            policy = SourcePolicy(root / 'task-policy.yaml', store=store)
            tasks = StageTasks(store, policy=policy)

            def writes() -> int:
                with store._database.connection() as db:
                    db.execute('SELECT pg_stat_force_next_flush()')
                with store._database.connection() as db:
                    row = db.execute(
                        "SELECT n_tup_ins+n_tup_upd+n_tup_del FROM pg_stat_user_tables "
                        "WHERE relid='source_inputs'::regclass"
                    ).fetchone()
                    assert row is not None
                    return int(row[0])

            self.assertEqual(tasks.scan('collection', journal, now=now), Scan(2, True))
            source, cursor = policy.register('collection', journal)
            self.assertEqual(cursor, min('fiche-' + digest(identity) for identity in submissions))
            progress = {'proof': 'synthetic collection result'}
            category_key = source + ':category-' + digest(category)

            def finish_category(task: Task, stamp: datetime) -> StepResult:
                self.assertEqual(task.entity, category_key)
                return StepResult(source_progress=policy.prepare_progress(task, progress))

            self.assertEqual(WorkActor(store, work, 'collection', finish_category).step(now=now), 'done')
            for minutes, expected_scan, expected_cursor in ((1, Scan(1), ''), (2, Scan(2, True), cursor)):
                before = writes()
                stamp = now + timedelta(minutes=minutes)
                self.assertEqual(tasks.scan('collection', journal, now=stamp), expected_scan)
                self.assertEqual(writes() - before, 0)
                registration = policy.sources()[source]
                self.assertEqual(registration['cursor'], expected_cursor)
                self.assertEqual(registration['last_scan'], stamp.isoformat())
                self.assertEqual(policy.progress(source, category_key), progress)

            # A retained row can have the correct binding and an incomplete scalar projection.
            with store._database.connection(write=True) as db:
                db.execute('UPDATE source_inputs SET original=NULL WHERE source=%s AND entity=%s', (source, category_key))
            before = writes()
            self.assertEqual(tasks.scan('collection', journal, now=now + timedelta(minutes=3)), Scan(1))
            self.assertEqual(writes() - before, 1)
            self.assertEqual(policy.progress(source, category_key), progress)
            with store._database.connection() as db:
                self.assertEqual(db.execute('SELECT original FROM source_inputs WHERE source=%s AND entity=%s',
                                            (source, category_key)).fetchone(), (digest({'deep_page': 6}),))

            active = work.claim('collection', 'in-flight', now=now + timedelta(minutes=3))
            assert active is not None
            local_key = active.item.split(':', 1)[1]
            view = policy.journal(journal, queue='collection')
            identity = view['_native']['bindings'][local_key]['identity']
            held_task = task_view(active, source_guard=digest(view['_native']['guards'][local_key]))
            policy.verify_task(held_task)
            state.submission(identity, {'status': 'queued', 'package_id': 3})
            with self.assertRaisesRegex(LibraryError, '^source_changed_rescan_required$'):
                policy.verify_task(held_task)

            before = writes()
            self.assertEqual(tasks.scan('collection', journal, now=now + timedelta(minutes=4)), Scan(2, True))
            self.assertEqual(writes() - before, 1)
            with self.assertRaisesRegex(LibraryError, '^source_input_missing_or_changed$'):
                policy.verify_task(held_task)

            before = writes()
            state.category(category, {'deep_page': 7})
            self.assertEqual(tasks.scan('collection', journal, now=now + timedelta(minutes=5)), Scan(1))
            self.assertEqual(writes() - before, 1)
            self.assertIsNone(policy.progress(source, category_key))

            before = writes()
            state.fiche(identity, {'status': 'complete'})
            self.assertFalse(tasks.scan('collection', journal, now=now + timedelta(minutes=6)).blocked)
            self.assertEqual(writes() - before, 1)
            self.assertNotIn(active.item, policy.read()['sources'][source]['inputs'])

    def test_claimed_category_projection_does_not_replace_the_unclaimed_generation(self) -> None:
        now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, BOOKSYS_WORK_STAGES='collection'):
            root = Path(directory)
            store = create_store(self, root, empty())
            database = store._database
            worker = WorkItems(database)
            self.addCleanup(worker.close)
            policy = SourcePolicy(root / 'task-policy.yaml', store=store)
            tasks = StageTasks(store, policy=policy)
            journal = root / 'monitor.yaml'
            state_key = 'synthetic-category'
            local_key = 'category-' + digest(state_key)
            state = CollectorState(root)
            state.category(state_key, {'deep_page': 6})
            self.assertEqual(tasks.scan('collection', journal, now=now), Scan(1))
            baseline = policy.journal(journal, queue='collection')
            self.assertEqual(baseline['items'][local_key]['input_revision'], digest({'deep_page': 6}))

            # Model a retained input for a continuing owner. The canonical category and its guard are unchanged.
            held = digest('synthetic-held-input')
            with database.connection(write=True) as db:
                db.execute("UPDATE source_inputs SET input_revision=%s", (held,))
                db.execute("UPDATE work_items SET input_rev=%s", (held,))
            active = worker.claim('collection', 'synthetic-worker', now=now)
            assert active is not None
            projected = policy.journal(journal, queue='collection')
            self.assertEqual(projected['items'][local_key]['input_revision'], held)
            self.assertEqual(projected['items'][local_key]['due_at'], baseline['items'][local_key]['due_at'])
            worker.done(active, now=now)
            self.assertEqual(policy.journal(journal, queue='collection'), baseline)

            entry = {'status': 'queued', 'links': ['synthetic-first-link']}
            state.submission('synthetic-entry', entry)
            fiche_key = 'fiche-' + digest('synthetic-entry')
            before = policy.journal(journal, queue='collection')['items'][fiche_key]
            deadline = now + timedelta(minutes=3)
            state.fiche('synthetic-entry', {'retry_after': deadline.timestamp()})
            state.submission('synthetic-entry', {**entry, 'links': ['synthetic-replacement-link']})
            after = policy.journal(journal, queue='collection')['items'][fiche_key]
            self.assertNotEqual(before['input_revision'], after['input_revision'])
            self.assertEqual(after['due_at'], deadline.isoformat())

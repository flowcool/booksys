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
from library.primitives import digest
from library.source_tasks import SourcePolicy
from library.stage_model import Scan, StepResult, Task
from library.stage_tasks import StageTasks
from library.store import Store
from library.work_actor import WorkActor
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

            self.assertEqual(tasks.scan('collection', journal, now=now), Scan(1))
            source, _ = policy.register('collection', journal)
            progress = {'proof': 'synthetic collection result'}
            category_key = source + ':category-' + digest(category)

            def finish_category(task: Task, stamp: datetime) -> StepResult:
                self.assertEqual(task.entity, category_key)
                return StepResult(source_progress=policy.prepare_progress(task, progress))

            self.assertEqual(WorkActor(store, work, 'collection', finish_category).step(now=now), 'done')
            for minutes in (1, 2):
                before = writes()
                stamp = now + timedelta(minutes=minutes)
                self.assertEqual(tasks.scan('collection', journal, now=stamp), Scan(1))
                self.assertEqual(writes() - before, 0)
                registration = policy.sources()[source]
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

            before = writes()
            state.category(category, {'deep_page': 7})
            self.assertEqual(tasks.scan('collection', journal, now=now + timedelta(minutes=4)), Scan(1))
            self.assertEqual(writes() - before, 1)
            self.assertIsNone(policy.progress(source, category_key))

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

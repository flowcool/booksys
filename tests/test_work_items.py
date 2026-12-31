"""Gate G2 of the state-column design: kill test, two workers, lost claim, supersede.

Needs a disposable PostgreSQL: set BOOKSYS_TEST_PG_DSN_FILE, like the rest of the suite. Each test uses its own schema.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

DSN_FILE = os.environ.get('BOOKSYS_TEST_PG_DSN_FILE', '')
DSN = Path(DSN_FILE).read_text().strip() if DSN_FILE else ''
T0 = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)


class RetryDelayTests(unittest.TestCase):
    def test_the_delay_grows_to_one_hour(self) -> None:
        from library.work_items import retry_delay
        for attempts, seconds in ((1, 300), (2, 900), (3, 2700), (4, 3600), (0, 300)):
            self.assertEqual(retry_delay(attempts), timedelta(seconds=seconds))


def _copy_lane(schema, directory, barrier, lane, pulse):
    import signal
    import time
    from library.postgres import Database
    from library.stage_supervisor import copy_boundary
    from library.work_stages import work_items_for

    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    stage = 'copies' if lane == 'private' else 'reading'
    work = work_items_for(Database(DSN, schema))
    try:
        with copy_boundary(directory, stage):
            item = work.claim(stage, lane, now=T0)
            assert item is not None
            barrier.wait(timeout=15)  # Both claims must be live before either completes.
            assert work.claim(stage, 'other', now=T0 + timedelta(seconds=1)) is None
            barrier.wait(timeout=15)
            assert work.done(item, now=T0 + timedelta(seconds=2))
        pulse.send(time.time())
        stopped.wait(10)
    finally:
        work.close()


@unittest.skipUnless(DSN, 'isolated PostgreSQL required')
class WorkItemsTests(unittest.TestCase):
    def setUp(self) -> None:
        import psycopg
        from library.postgres import Database
        from library.work_items import WorkItems
        self.schema = 'wi_' + uuid.uuid4().hex[:12]
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f'CREATE SCHEMA {self.schema}')
        self.database = Database(DSN, self.schema)
        WorkItems.upgrade(self.database)
        self.make = lambda **kw: WorkItems(self.database, **kw)

    def tearDown(self) -> None:
        import psycopg
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA {self.schema} CASCADE')

    def state(self, stage: str, item: str) -> str:
        with self.database.connection() as db:
            return str(db.execute('SELECT state FROM work_items WHERE stage=%s AND item=%s', (stage, item)).fetchone()[0])

    def test_release_can_require_the_exact_hold_reason(self) -> None:
        work = self.make()
        work.add('reading-retire', 'asset', input_rev='r', method='m', blocked='reading_changed', now=T0)
        self.assertFalse(work.release('reading-retire', 'asset', reason='file_changed', now=T0))
        self.assertEqual(self.state('reading-retire', 'asset'), 'blocked')
        self.assertTrue(work.release('reading-retire', 'asset', reason='reading_changed', now=T0))
        self.assertEqual(self.state('reading-retire', 'asset'), 'ready')
        self.assertFalse(work.release('reading-retire', 'asset', reason='reading_changed', now=T0))

    def test_long_running_claims_outlast_their_supervisor_hard_stop(self) -> None:
        from library.work_stages import work_items_for
        work = work_items_for(self.database)
        self.addCleanup(work.close)
        for stage in ('collection', 'copies', 'routing'):
            work.add(stage, 'x', input_rev='r', method='m', now=T0)
            self.assertIsNotNone(work.claim(stage, 'A', now=T0))
        self.assertIsNone(work.claim('collection', 'B', now=T0 + timedelta(seconds=420)))
        self.assertIsNone(work.claim('collection', 'B', now=T0 + timedelta(seconds=605)))
        # The routing lease remains 300 s.
        self.assertIsNotNone(work.claim('routing', 'B', now=T0 + timedelta(seconds=301)))
        recovered = work.claim('collection', 'B', now=T0 + timedelta(seconds=611))
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.attempts, 2)
        self.assertIsNone(work.claim('copies', 'B', now=T0 + timedelta(seconds=601)))
        self.assertIsNone(work.claim('copies', 'B', now=T0 + timedelta(seconds=3605)))
        recovered_copy = work.claim('copies', 'B', now=T0 + timedelta(seconds=3611))
        self.assertIsNotNone(recovered_copy)
        self.assertEqual(recovered_copy.attempts, 2)

    def test_finished_batch_members_run_before_new_evidence(self) -> None:
        work = self.make()
        work.add('evidence', 'new', input_rev='r', method='m', source='new', now=T0)
        work.add('evidence', 'member', input_rev='r', method='m', source='backfill', now=T0 + timedelta(seconds=1))
        with work._tx() as db:
            db.execute("UPDATE work_items SET state='waiting', last_error='batch_pending Waiting' WHERE item='member'")
        later = T0 + timedelta(minutes=1)
        first = work.claim('evidence', 'A', now=later, batch_phase='finished', batch_members=['member'])
        assert first is not None
        self.assertEqual(first.item, 'member')
        # Outside a finished batch, new work keeps its priority.
        second = work.claim('evidence', 'A', now=later, batch_phase='collecting', batch_members=[])
        assert second is not None
        self.assertEqual(second.item, 'new')

    def test_oldest_first_and_wait_keeps_age(self) -> None:
        work = self.make()
        for index, name in enumerate(('c', 'a', 'b')):
            work.add('routing', name, input_rev='r1', method='m1', now=T0 + timedelta(seconds=index))
        first = work.claim('routing', 'w1', now=T0 + timedelta(minutes=1))
        assert first is not None and first.item == 'c'
        self.assertTrue(work.wait(first, 'network_budget_wait', T0 + timedelta(minutes=10), now=T0 + timedelta(minutes=1)))
        second = work.claim('routing', 'w1', now=T0 + timedelta(minutes=2))
        assert second is not None and second.item == 'a'                     # c waits, a goes next
        work.done(second, now=T0 + timedelta(minutes=2))
        third = work.claim('routing', 'w1', now=T0 + timedelta(minutes=3))
        assert third is not None and third.item == 'b'
        work.done(third, now=T0 + timedelta(minutes=3))
        self.assertIsNone(work.claim('routing', 'w1', now=T0 + timedelta(minutes=4)))   # only c, still waiting
        back = work.claim('routing', 'w1', now=T0 + timedelta(minutes=11))
        assert back is not None and back.item == 'c'                         # its age survived the wait
        self.assertEqual(back.attempts, 1, 'a wait must not consume an attempt')

    def test_a_reopened_reading_hold_runs_after_new_work(self) -> None:
        work = self.make()
        work.add('reading', 'held', input_rev='r', method='m', now=T0)
        claimed = work.claim('reading', 'A', now=T0)
        assert claimed is not None
        self.assertTrue(work.block(claimed, 'reading_scan_choice', now=T0,
                                   error='operator_decision_pending Waiting for a choice'))
        later = T0 + timedelta(minutes=1)
        work.add('reading', 'new', input_rev='r', method='m', now=later)
        # The recheck keeps the age and the error of the hold.
        work.add('reading', 'held', input_rev='r', method='m', now=later)
        order = [item.item for item in (work.claim('reading', 'A', now=later) for _ in range(2)) if item is not None]
        self.assertEqual(order, ['new', 'held'])

    def test_private_copy_and_publication_overlap_with_distinct_claims(self) -> None:
        from functools import partial
        import multiprocessing
        import signal
        from tempfile import TemporaryDirectory
        from library.stage_supervisor import supervise_copies

        work = self.make()
        self.addCleanup(work.close)
        for stage, book in (('copies', 'one'), ('reading', 'two')):
            work.add(stage, book, input_rev='r', method='m', now=T0)
        beats = []

        def heartbeat(stamp):
            beats.append(stamp)
            os.kill(os.getpid(), signal.SIGTERM)

        with TemporaryDirectory() as name:
            barrier = multiprocessing.get_context('spawn').Barrier(2)
            supervise_copies(partial(_copy_lane, self.schema, Path(name), barrier), heartbeat)
        self.assertEqual(len(beats), 1)
        self.assertEqual(self.state('copies', 'one'), 'done')
        self.assertEqual(self.state('reading', 'two'), 'done')

    def test_two_workers_never_take_one_item(self) -> None:
        work = self.make()
        for index in range(240):
            work.add('intake', f'i{index:03}', input_rev='r', method='m', now=T0)
        taken: list[str] = []
        lock = threading.Lock()

        def run(name: str) -> None:
            while True:
                item = work.claim('intake', name, now=T0 + timedelta(seconds=1))
                if item is None:
                    return
                with lock:
                    taken.append(item.item)
                assert work.done(item, now=T0 + timedelta(seconds=2))

        threads = [threading.Thread(target=run, args=(f'w{n}',)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(taken), 240)
        self.assertEqual(len(set(taken)), 240, 'an item was taken twice')
        self.assertEqual(work.counts('intake')['intake'], {'done': 240})

    def test_lost_claim_cannot_finish(self) -> None:
        work = self.make(lease_seconds=60)
        work.add('intake', 'x', input_rev='r', method='m', now=T0)
        a = work.claim('intake', 'A', now=T0)
        assert a is not None
        b = work.claim('intake', 'B', now=T0 + timedelta(seconds=30))
        self.assertIsNone(b, 'the lease is still valid')
        b = work.claim('intake', 'B', now=T0 + timedelta(seconds=120))
        assert b is not None and b.attempts == 2
        self.assertFalse(work.done(a, now=T0 + timedelta(seconds=130)), 'stale worker finished the item')
        self.assertTrue(work.done(b, now=T0 + timedelta(seconds=140)))
        self.assertEqual(self.state('intake', 'x'), 'done')

    def test_kill_at_each_point_ends_in_the_same_state(self) -> None:
        """The worker dies after the claim (before any effect). The next run finishes the item once."""
        env = dict(os.environ, BOOKSYS_TEST_SCHEMA=self.schema)
        work = self.make(lease_seconds=60)
        work.add('intake', 'k', input_rev='r', method='m', now=datetime.now(timezone.utc) - timedelta(hours=1))
        child = ("import os, pathlib; from library.postgres import Database; from library.work_items import WorkItems; "
                 "w=WorkItems(Database(pathlib.Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE']).read_text().strip(), os.environ['BOOKSYS_TEST_SCHEMA']), lease_seconds=60); "
                 "i=w.claim('intake','dying'); assert i is not None; os._exit(17)")
        result = subprocess.run([sys.executable, '-c', child], env=env, cwd=os.getcwd(), capture_output=True)
        self.assertEqual(result.returncode, 17, result.stderr.decode()[-300:])
        self.assertEqual(self.state('intake', 'k'), 'claimed')
        later = datetime.now(timezone.utc) + timedelta(seconds=120)
        item = work.claim('intake', 'next', now=later)
        assert item is not None and item.attempts == 2
        self.assertTrue(work.done(item, now=later))
        self.assertEqual(self.state('intake', 'k'), 'done')
        done_events = [e for e in work.events('intake', 'k') if e[2] == 'done']
        self.assertEqual(len(done_events), 1)

    def test_changed_input_supersedes(self) -> None:
        work = self.make()
        self.assertEqual(work.add('copies', 'a', input_rev='r1', method='m', now=T0), 'created')
        self.assertEqual(work.add('copies', 'a', input_rev='r1', method='m', now=T0), 'same')
        item = work.claim('copies', 'w', now=T0)
        assert item is not None
        self.assertEqual(work.add('copies', 'a', input_rev='r2', method='m', now=T0), 'superseded')   # during the step
        self.assertTrue(work.done(item, now=T0))                       # result of the old input
        self.assertEqual(self.state('copies', 'a'), 'ready', 'the new input must run again')
        again = work.claim('copies', 'w', now=T0)
        assert again is not None and again.input_rev == 'r2' and again.attempts == 1

    def test_result_item_and_successor_commit_together(self) -> None:
        """Store.commit keeps its atomic shape: the domain result, the end of the claim and the successor share one transaction."""
        work = self.make()
        with self.database.connection(write=True) as db:
            db.execute('CREATE TABLE domain(x text PRIMARY KEY)')
        work.add('intake', 'o1', input_rev='r', method='m', now=T0)
        item = work.claim('intake', 'w', now=T0)
        assert item is not None

        class Boom(Exception):
            pass
        with self.assertRaises(Boom):
            with work._tx() as db:                      # the caller's transaction fails after all three writes
                db.execute("INSERT INTO domain VALUES ('result-1')")
                self.assertTrue(work.finish_in(db, item, 'done', now=T0))
                work.add_in(db, 'copies', 'a1', input_rev='r', method='m', now=T0)
                raise Boom()
        with self.database.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM domain').fetchone()[0], 0)
        self.assertEqual(self.state('intake', 'o1'), 'claimed', 'nothing may be half applied')
        self.assertEqual(work.counts('copies'), {})
        with work._tx() as db:                          # the same three writes, now committed together
            db.execute("INSERT INTO domain VALUES ('result-1')")
            self.assertTrue(work.finish_in(db, item, 'done', now=T0))
            self.assertEqual(work.add_in(db, 'copies', 'a1', input_rev='r', method='m', now=T0), 'created')
        self.assertEqual(self.state('intake', 'o1'), 'done')
        self.assertEqual(self.state('copies', 'a1'), 'ready')

    def test_obligation_block_holds_and_releases(self) -> None:
        work = self.make()
        self.assertEqual(work.add('routing', 's:a', input_rev='r', method='m', blocked='remote_review_block', now=T0), 'created')
        self.assertEqual(self.state('routing', 's:a'), 'blocked')
        self.assertIsNone(work.claim('routing', 'w', now=T0 + timedelta(hours=1)), 'a held item is not claimable')
        self.assertEqual(work.add('routing', 's:a', input_rev='r', method='m', now=T0 + timedelta(hours=2)), 'same')
        self.assertEqual(self.state('routing', 's:a'), 'ready', 'the next scan gave no reason: the hold ends')
        work.add('routing', 's:a', input_rev='r2', method='m', blocked='remote_review_block', now=T0 + timedelta(hours=5))
        self.assertEqual(self.state('routing', 's:a'), 'blocked', 'a new input keeps the obligation block')

    def test_unchanged_failure_stays_failed_while_changed_and_periodic_work_advances(self) -> None:
        work = self.make(max_attempts={'metadata': 1, 'collection': 1})
        self.addCleanup(work.close)
        for stage in ('metadata', 'collection'):
            with self.subTest(stage=stage):
                work.add(stage, 'poison', input_rev='r1', method='m1', now=T0)
                item = work.claim(stage, 'w', now=T0)
                self.assertTrue(work.retry(item, 'TimeoutError: unavailable', timedelta(minutes=5), now=T0))
                for days in (1, 7, 30):
                    at = T0 + timedelta(days=days)
                    self.assertEqual(work.add(stage, 'poison', input_rev='r1', method='m1', next_at=at, now=at), 'same')
                    self.assertIsNone(work.claim(stage, 'w', now=at))
                self.assertEqual(self.state(stage, 'poison'), 'failed')
                work.add(stage, 'healthy', input_rev='r1', method='m1', now=T0)
                healthy = work.claim(stage, 'w', now=T0)
                self.assertEqual(healthy.item, 'healthy')
                work.done(healthy, now=T0)
                # A new completed collection checkpoint is a new periodic obligation.
                work.add(stage, 'healthy', input_rev='r2', method='m1', next_at=T0 + timedelta(minutes=5), now=T0)
                self.assertIsNone(work.claim(stage, 'w', now=T0))
                periodic = work.claim(stage, 'w', now=T0 + timedelta(minutes=5))
                self.assertEqual((periodic.item, periodic.attempts), ('healthy', 1))
                work.done(periodic, now=T0)
                work.add(stage, 'poison', input_rev='r2', method='m1', now=T0)
                changed = work.claim(stage, 'w', now=T0)
                self.assertEqual((changed.input_rev, changed.attempts), ('r2', 1))
                work.retry(changed, 'TimeoutError: unavailable', timedelta(minutes=5), now=T0)
                work.add(stage, 'poison', input_rev='r2', method='m2', now=T0)
                changed = work.claim(stage, 'w', now=T0)
                self.assertEqual((changed.method, changed.attempts), ('m2', 1))
                work.done(changed, now=T0)

    def test_new_method_gets_a_new_failure_event(self) -> None:
        work = self.make(max_attempts={'metadata': 1})
        work.add('metadata', 'm', input_rev='r', method='m', now=T0)
        for count, (error, expected) in enumerate((('ValueError: a', 1), ('ValueError: a', 2), ('ValueError: b', 3), ('TypeError: b', 4))):
            at = T0 + timedelta(days=count)
            work.add('metadata', 'm', input_rev='r', method=f'm{count}', now=at)
            item = work.claim('metadata', 'w', now=at)
            assert item is not None and item.attempts == 1
            work.retry(item, error, timedelta(minutes=5), now=at)
            self.assertEqual(sum(event[2] == 'failed' for event in work.events('metadata', 'm')), expected)


if __name__ == '__main__':
    unittest.main()

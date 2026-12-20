"""Business discovery replay against isolated PostgreSQL."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from library import content_screen
from library.automatic import evidence_version
from library.primitives import LibraryError, empty
from library.stage_model import METHODS
from library.stage_runtime import StageRuntime
from tests.postgres_fixture import create_catalog


def asset_key(index):
    return f'{index:064x}'


def asset(index):
    return {'sha256': asset_key(index), 'origins': [], 'size': 1, 'format': 'cbz'}


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class BusinessDiscoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def runtime(self):
        return StageRuntime(self.root, self.root/'downloads', self.root/'collector',
                            providers=MagicMock(), client=None, browser=None, isolated=True)

    def test_key_only_pass_resumes_after_catalogue_changes(self):
        indices = range(2, 205, 2)
        state = empty()
        state['assets'] = {asset_key(index): asset(index) for index in reversed(indices)}
        catalog = create_catalog(self, self.root/'state', state)
        store = catalog.backend()
        runtime = self.runtime()
        def page(runtime, expected):
            with patch.object(runtime.business, 'discover', return_value=0) as discover:
                self.assertEqual(runtime.discover_business(now=self.now), 0)
                if expected:
                    self.assertEqual(discover.call_args.kwargs['keys'], expected)
                else:
                    discover.assert_not_called()

        page(runtime, [asset_key(index) for index in range(2, 201, 2)])
        updated = catalog.read()
        del updated['assets'][asset_key(200)]  # The cursor row itself can disappear.
        del updated['assets'][asset_key(202)]
        updated['assets'][asset_key(204)]['size'] = 2
        updated['assets'].update({asset_key(index): asset(index) for index in (1, 203)})
        catalog.save(updated, expected=updated['revision'])

        page(self.runtime(), [asset_key(index) for index in (1, 203, 204)])
        page(self.runtime(), [])

        # Readers must neither wait on the writer nor advance across its uncommitted revision.
        with store._database.connection(write=True) as db:
            db.execute('SELECT singleton FROM meta WHERE singleton=1 FOR UPDATE')
            db.execute('UPDATE assets SET revision=(SELECT global_revision+1 FROM meta) WHERE id=%s', (asset_key(1),))
            db.execute('UPDATE meta SET global_revision=global_revision+1')
            page(self.runtime(), [])
        page(self.runtime(), [asset_key(1)])
        page(self.runtime(), [])

        with patch.dict(METHODS, evidence='synthetic-new-method'):
            page(self.runtime(), [asset_key(1), *[asset_key(index) for index in range(2, 200, 2)]])

        # The same authority check still runs on a resumed page.
        with store._database.connection(write=True) as db:
            db.execute("UPDATE meta SET authority_id='other'")
        with self.assertRaisesRegex(LibraryError, 'Catalogue authority or schema mismatch'):
            self.runtime().discover_business(now=self.now)

    def test_due_metadata_survives_restart_without_a_new_revision(self):
        state = empty()
        key, oid = asset_key(1), 'synthetic-origin'
        state['origins'][oid] = {'pid': 1, 'fid': 1, 'source': 'https://example.invalid/source',
                                 'path': 'album.cbz', 'sha256': key, 'availability': 'validated'}
        record = {**asset(1), 'origins': [oid], 'pages': 3, 'status': 'validated'}
        due = self.now + timedelta(hours=1)
        record['stage_metadata'] = {'evidence': evidence_version(record), 'method': METHODS['metadata'],
                                    'outcome': 'retry', 'evaluation': 'synthetic', 'next_at': due.isoformat()}
        state['assets'][key] = record
        create_catalog(self, self.root/'state', state)
        for stamp, expected in ((self.now, False), (due - timedelta(seconds=1), False), (due, True)):
            runtime = self.runtime()
            with patch.object(runtime.tasks, 'discover') as discover:
                runtime.discover_business(now=stamp)
            self.assertEqual(any(call.args[0].stage == 'metadata' for call in discover.call_args_list), expected)

    def test_recovery_proof_waits_for_the_attempt_to_fail(self):
        from library.dependency_recovery import DependencyRecovery
        from library.stage_tasks import StageTasks
        from library.work_items import WorkItems

        state = empty()
        key, oid = asset_key(1), 'synthetic-origin'
        state['origins'][oid] = {'pid': 1, 'fid': 1, 'source': 'https://example.invalid/source',
                                 'path': 'album.cbz', 'sha256': key, 'availability': 'validated'}
        record = {**asset(1), 'origins': [oid], 'pages': 3, 'status': 'validated'}
        record['stage_metadata'] = {
            'evidence': evidence_version(record), 'method': METHODS['metadata'],
            'outcome': 'retry', 'evaluation': 'synthetic-evaluation',
            'failed_dependencies': {'example.invalid': self.now.timestamp()},
        }
        state['assets'][key] = record
        catalog = create_catalog(self, self.root/'state', state)
        store = catalog.backend()
        StageTasks.upgrade(store)
        work = WorkItems(store._database, max_attempts={'metadata': 1})
        self.addCleanup(work.close)
        readiness = DependencyRecovery(self.root/'readiness.yaml', database=store._database)
        readiness.observe('example.invalid', available=False, at=self.now.timestamp())
        with patch.dict(os.environ, BOOKSYS_WORK_STAGES='evidence,metadata,copies'):
            runtime = self.runtime()
            runtime.discover_business(now=self.now)
            attempt = work.claim('metadata', 'worker', now=self.now)
            self.assertIsNotNone(attempt)
            recovered = self.now + timedelta(seconds=1)
            readiness.observe('example.invalid', available=True, at=recovered.timestamp())
            runtime.discover_business(now=recovered)
            self.assertTrue(work.retry(attempt, 'Synthetic error', timedelta(seconds=1), now=recovered))
            self.assertEqual(work.counts('metadata'), {'metadata': {'failed': 1}})
            self.runtime().discover_business(now=recovered + timedelta(seconds=60))
            reopened = work.claim('metadata', 'worker', now=recovered + timedelta(seconds=60))
            self.assertIsNotNone(reopened)
            self.assertTrue(reopened.input_rev.startswith('recovery:'))

    def test_discovery_emits_full_closure_decisions_without_preparing_writes(self):
        state = empty()
        past = self.now - timedelta(hours=1)
        future = self.now + timedelta(hours=1)
        for index in range(1, 8):
            ident, origin = asset_key(index), f'origin-{index}'
            record = {**asset(index), 'origins': [origin], 'pages': 3, 'status': 'validated',
                      'cover': 'synthetic attachment', 'embedded': {'Title': f'Album {index}'}}
            state['origins'][origin] = {
                'pid': index, 'fid': index, 'source': 'https://example.invalid/source',
                'path': f'album-{index}.cbz', 'sha256': ident,
                'availability': 'validated' if index != 6 else 'package_missing',
            }
            state['assets'][ident] = record
            if index in (1, 2):
                record['stage_metadata'] = {
                    'evidence': evidence_version(record), 'method': METHODS['metadata'],
                    'outcome': 'retry', 'evaluation': f'retry-{index}',
                    'next_at': (past if index == 1 else future).isoformat(),
                }
        state['assets'][asset_key(3)]['disposition'] = 'defer'
        state['assets'][asset_key(4)].update(adult=True, printed={'pages': [{'text': 'Underage'}]})
        content_screen.exclude(state['assets'][asset_key(5)])
        catalog = create_catalog(self, self.root/'state', state)
        runtime = self.runtime()
        keys = [*state['assets'], asset_key(8)]  # A listed key can be absent at decision time.

        def replay():
            expected = []
            for key in keys:
                closure = catalog.working_set('identify', {'assets': [key]}, media=False)
                if key in closure['assets']:
                    expected.extend(runtime.business.obligations(closure, key, now=self.now,
                                                                 providers=runtime.business.providers))
            tasks = MagicMock()
            with patch('library.conflicts.snapshot', side_effect=AssertionError('prepared a write snapshot')):
                self.assertEqual(runtime.business.discover(tasks, now=self.now, keys=keys), len(expected))
            emitted = [call.args[0] for call in tasks.discover.call_args_list]
            self.assertEqual(emitted, expected)
            self.assertTrue(all(call.kwargs == {'now': self.now} for call in tasks.discover.call_args_list))
            return {(item.entity, item.stage): item for item in emitted}

        with patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies'}):
            before = replay()
            self.assertEqual(before[asset_key(1), 'metadata'].due_at, past)
            self.assertNotIn((asset_key(2), 'metadata'), before)
            self.assertNotIn((asset_key(3), 'copies'), before)
            self.assertTrue(before[asset_key(4), 'metadata'].input_revision.startswith(content_screen.METHOD + ':'))
            self.assertNotIn((asset_key(4), 'copies'), before)
            self.assertTrue(all(key not in (asset_key(5), asset_key(6)) for key, _ in before))

            updated = catalog.read()
            updated['assets'][asset_key(7)]['overrides'] = {'title': 'Revised synthetic title'}
            catalog.save(updated, expected=updated['revision'])
            with patch.dict(METHODS, {'evidence': 'changed-evidence-policy'}):
                after = replay()
            for item in ((asset_key(1), 'evidence'), (asset_key(7), 'copies')):
                self.assertNotEqual(before[item].input_revision, after[item].input_revision)

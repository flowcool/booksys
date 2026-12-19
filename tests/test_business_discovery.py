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
        runtime._done_at = -300

        def page(runtime, after, expected):
            self.assertEqual([key for key, _ in store.scan('assets', after=after)], expected)
            with patch.object(runtime.business, 'discover', return_value=0) as discover, \
                 patch.object(type(store), 'restore', side_effect=AssertionError('page decoded a payload')):
                self.assertEqual(runtime.discover_business(now=self.now), 0)
            discover.assert_called_once_with(runtime.tasks, now=self.now, keys=expected)

        page(runtime, '', [asset_key(index) for index in range(2, 201, 2)])
        updated = catalog.read()
        del updated['assets'][asset_key(200)]  # The cursor row itself can disappear.
        del updated['assets'][asset_key(202)]
        updated['assets'][asset_key(204)]['size'] = 2
        updated['assets'].update({asset_key(index): asset(index) for index in (1, 203)})
        catalog.save(updated, expected=updated['revision'])

        resumed = self.runtime()
        page(resumed, asset_key(200), [asset_key(203), asset_key(204)])
        # After the full pass, incremental discovery catches inserts behind the cursor.
        with patch.object(resumed.business, 'discover', return_value=0) as discover:
            resumed.discover_business(now=self.now)
        self.assertIn(asset_key(1), discover.call_args.kwargs['keys'])

        # The same authority check still runs on a resumed page.
        from library.operational_state import OperationalState
        OperationalState(store._database).save_discovery(asset_key(200))
        with store._database.connection(write=True) as db:
            db.execute("UPDATE meta SET authority_id='other'")
        with self.assertRaisesRegex(LibraryError, 'Catalogue authority or schema mismatch'):
            resumed.discover_business(now=self.now)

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

"""Business discovery replay against isolated PostgreSQL."""
from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from library.primitives import LibraryError, empty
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

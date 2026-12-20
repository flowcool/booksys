"""pyLoad reuses a deleted package's id. A reused id must not freeze the pipeline."""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from booksys_core.errors import CollectionError
from library.codec import encode
from library.operational_fields import sync
from library.operational_state import CollectorState, NativeHistory
from library.primitives import LibraryError, digest, empty
from library.release import Release
from postgres_fixture import create_store
from retirement_history import evidence_digest, retained_snapshot, same_package


def package(pid, name, fid=1, status=0):
    return {'pid': pid, 'name': name, 'folder': name, 'links': [{'fid': fid, 'url': 'https://host.test/' + name, 'name': 'f.cbz', 'status': status}]}


def history(phase, retained):
    record = {'phase': phase, 'packages': {str(retained['pid']): retained}, 'created_at': '2026-11-12T00:00:00+00:00',
              'origins': {}, 'files': {}}
    return {'acquisitions': {'https://www.bookys-ebooks.com/x': record}}


class ReusedIdTests(unittest.TestCase):
    def snapshot(self, phase, retained, live):
        with patch('library.operational_state.NativeHistory') as native:
            native.return_value._snapshot_acquisitions.return_value = history(phase, retained)['acquisitions']
            return retained_snapshot([live], Path('/unused/retirement.yaml'))

    def test_new_package_with_the_id_of_a_retired_one_is_not_an_error(self):
        result = self.snapshot('retired', package(834, 'Booksys-old'), package(834, 'Booksys-new', fid=9))
        self.assertEqual([p['name'] for p in result], ['Booksys-new'])

    def test_new_package_with_the_id_of_a_deleting_one_is_not_an_error(self):
        result = self.snapshot('deleting', package(834, 'Booksys-old'), package(834, 'Booksys-new', fid=9))
        self.assertEqual([p['name'] for p in result], ['Booksys-new'])

    def test_the_retired_package_itself_reappearing_still_stops(self):
        same = package(834, 'Booksys-old')
        with self.assertRaisesRegex(CollectionError, 'reappeared'):
            self.snapshot('retired', same, package(834, 'Booksys-old'))

    def test_same_package_with_changed_state_still_stops_a_deleting_record(self):
        with self.assertRaisesRegex(CollectionError, 'target changed'):
            self.snapshot('deleting', package(834, 'Booksys-old', status=0), package(834, 'Booksys-old', status=12))

    def test_same_package_compares_name_and_links_not_status(self):
        self.assertTrue(same_package(package(1, 'a', status=0), package(1, 'a', status=12)))
        self.assertFalse(same_package(package(1, 'a'), package(1, 'b')))
        self.assertFalse(same_package(package(1, 'a', fid=1), package(1, 'a', fid=2)))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class RetirementGenerationTests(unittest.TestCase):
    def test_pending_recovery_and_snapshot_see_changes_without_sharing_records(self):
        class Downloader:
            def __init__(self):
                self.queue = []
                self.deleted = []

            def call(self, operation, *, write=False, package_ids=None):
                if operation == 'get_queue_data':
                    return copy.deepcopy(self.queue)
                if operation == 'get_collector_data':
                    return []
                if operation == 'delete_packages' and write:
                    self.deleted.extend(package_ids)
                    self.queue = []
                    return None
                raise AssertionError(operation)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = create_store(self, root, empty())._database
            native = NativeHistory(root, database=database)
            release = Release(Downloader(), database, root, root, hooks_safe=lambda: True)
            snapshot = root / 'package-retirement.yaml'
            source = 'synthetic-source'
            retained = package(1, 'Booksys-fixture')
            record = {'phase': 'deleting', 'release': True, 'source': source, 'created_at': '2026-01-01T00:00:00+00:00',
                      'submission': {}, 'packages': {'1': retained}, 'origins': {'synthetic-origin': ['proof']},
                      'routing': {}, 'files': {}, 'unrelated': {}}
            record['evidence_digest'] = evidence_digest(record)

            self.assertEqual(release.reconcile(), 0)
            self.assertEqual(retained_snapshot([], snapshot), [])
            native.retire(source, record)
            release.client.queue = [retained]
            self.assertEqual(retained_snapshot([retained], snapshot), [retained])
            with database.connection(write=True) as db:
                db.execute("UPDATE retirement_acquisitions SET phase='retired'")
            self.assertEqual(release.reconcile(), 0)
            CollectorState(root, database=database).submission(source, {'status': 'queued', 'package_id': 1})
            with self.assertRaisesRegex(LibraryError, 'Operational consistency mismatch'):
                release.candidates(10)
            self.assertEqual(release.client.deleted, [])
            native.retire(source, record)
            self.assertEqual(release.reconcile(), 1)
            self.assertEqual(release.client.deleted, [1])

            first = retained_snapshot([], snapshot)
            expected = [{**retained, 'retirement': 'retired', 'retirement_source': source,
                         'retirement_recorded_at': record['created_at'], 'live': False,
                         'retirement_proof': {'origins': record['origins'], 'files': {}}}]
            self.assertEqual(digest(first), digest(expected))
            first[0]['retirement_proof']['origins'].clear()
            first[0]['links'].clear()
            self.assertEqual(retained_snapshot([], snapshot), expected)
            self.assertEqual(release.reconcile(), 0)

            reused = copy.deepcopy(retained)
            reused['links'][0]['url'] = 'synthetic-replacement'
            self.assertEqual(retained_snapshot([reused], snapshot), [reused])
            with self.assertRaisesRegex(CollectionError, 'reappeared'):
                retained_snapshot([retained], snapshot)

            broken = {**retained['links'][0], 'url': 'synthetic-corruption'}
            with database.connection(write=True) as db:
                db.execute("UPDATE retired_links SET payload=%s", (encode(broken),))
                sync(db, 'retired_links', (source, '1', 0), broken)
            with self.assertRaisesRegex(CollectionError, 'Retirement evidence changed'):
                retained_snapshot([], snapshot)
            self.assertEqual(release.reconcile(), 0)
            self.assertEqual(release.candidates(10), ([], []))
            release.client.queue = [reused]
            with self.assertRaisesRegex(CollectionError, 'Retirement evidence changed'):
                release.candidates(10)

            with database.connection(write=True) as db:
                db.execute('DELETE FROM retired_links')
                db.execute('DELETE FROM retired_packages')
                db.execute('DELETE FROM retirement_acquisitions')
            self.assertEqual(retained_snapshot([], snapshot), [])
            self.assertEqual(release.reconcile(), 0)


if __name__ == '__main__':
    unittest.main()


class SnapshotFailureLevelTests(unittest.TestCase):
    def test_failure_becomes_an_error_once_the_last_snapshot_is_old(self):
        from library.stage_worker import snapshot_failure_code
        with patch('library.operational_state.RuntimeObservation') as observation:
            observation.return_value.capacity.return_value = {'observed_at': 1000.0}
            self.assertEqual(snapshot_failure_code(object(), now=1100.0), 'degraded')
            self.assertEqual(snapshot_failure_code(object(), now=1400.0), 'failed')
            observation.return_value.capacity.side_effect = KeyError('missing')
            self.assertEqual(snapshot_failure_code(object(), now=1100.0), 'failed')

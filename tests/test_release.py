"""The release step deletes pyLoad packages. Only a proved complete package may go, and its files stay."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from library.operational_state import CollectorState, NativeHistory
from library.primitives import empty
from library.release import Release
from postgres_fixture import create_store

SOURCE = 'https://www7.bookys-ebooks.com/{}-book.html'


class Downloader:
    """The pyLoad calls used by the release step. Every deletion is recorded."""
    def __init__(self):
        self.queue, self.active, self.deleted = [], [], []
        self.before_delete = lambda: None
        self.keeps_packages = False

    def call(self, operation, *, write=False, package_ids=None):
        if operation == 'get_queue_data':
            return copy.deepcopy(self.queue)
        if operation == 'get_collector_data':
            return []
        if operation == 'status_downloads':
            return [{'package_id': pid} for pid in self.active]
        if operation == 'delete_packages' and write:
            self.before_delete()
            self.deleted.append(sorted(package_ids))
            if not self.keeps_packages:
                self.queue = [p for p in self.queue if p['pid'] not in package_ids]
            return None
        raise AssertionError(operation)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.reception = self.root / 'downloads'
        self.collector = self.root / 'collector'
        self.collector.mkdir()
        self.database = create_store(self, self.root, empty())._database
        self.client = Downloader()

    def release(self, *, hooks_safe=True):
        return Release(self.client, self.database, self.reception, self.collector, hooks_safe=lambda: hooks_safe)

    def add(self, pid, *, links=1, status=0, content=b'book'):
        """One submitted package with its files on disk."""
        name = f'Booksys-{pid}'
        files = [{'fid': pid * 10 + n, 'url': f'https://host.test/{pid}/{n}', 'name': f'{n}.cbz', 'status': status}
                 for n in range(links)]
        package = {'pid': pid, 'name': name, 'folder': name, 'links': files}
        self.client.queue.append(package)
        if content is not None:
            for item in files:
                path = self.reception / name / item['name']
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        entry = {'status': 'queued', 'package_id': pid, 'name': name, 'links': [f['url'] for f in files]}
        CollectorState(self.collector, database=self.database).submission(SOURCE.format(pid), entry)
        return package

    def phases(self):
        history = NativeHistory(self.collector, database=self.database).retirements()
        return {source: record['phase'] for source, record in history['acquisitions'].items()}

    def test_a_complete_package_goes_after_its_intent_and_its_files_stay(self):
        self.add(1, links=2)
        self.add(2, status=12)
        seen = []
        self.client.before_delete = lambda: seen.append(self.phases())
        self.assertEqual(self.release().run(), {'candidates': 1, 'released': 1})
        self.assertEqual(seen, [{SOURCE.format(1): 'deleting'}])
        self.assertEqual(self.client.deleted, [[1]])
        self.assertEqual([p['pid'] for p in self.client.queue], [2])
        self.assertEqual(self.phases(), {SOURCE.format(1): 'retired'})
        self.assertEqual([p.read_bytes() for p in sorted((self.reception / 'Booksys-1').iterdir())], [b'book'] * 2)
        self.assertEqual(self.release().run(), {'candidates': 0, 'released': 0})
        self.assertEqual(self.client.deleted, [[1]])

    def test_an_unproved_package_is_never_deleted(self):
        def renamed(package):
            package['name'] = 'Booksys-other'

        def other_link(package):
            package['links'][0]['url'] = 'https://host.test/other'

        cases = {'unfinished link': ({'status': 12}, None), 'missing file': ({'content': None}, None),
                 'empty file': ({'content': b''}, None), 'other name': ({}, renamed), 'other link': ({}, other_link)}
        for pid, (label, (options, change)) in enumerate(cases.items(), start=1):
            with self.subTest(label):
                self.client.queue = []
                package = self.add(pid, **options)
                if change:
                    change(package)
                self.assertEqual(self.release().run(), {'candidates': 0, 'released': 0})
        self.assertEqual(self.client.deleted, [])
        self.assertEqual(self.phases(), {})

    def test_an_active_download_or_an_unsafe_hook_stops_the_deletion(self):
        self.add(1)
        self.assertEqual(self.release(hooks_safe=False).run(), {'candidates': 1, 'released': 0})
        self.client.active = [1]
        self.assertEqual(self.release().run(), {'candidates': 0, 'released': 0})
        self.assertEqual((self.client.deleted, self.phases()), ([], {}))
        self.client.active = []
        self.assertEqual(self.release().run()['released'], 1)

    def test_an_unconfirmed_deletion_stays_open_until_a_later_pass_proves_it(self):
        self.add(1)
        self.client.keeps_packages = True
        self.assertEqual(self.release().run(), {'candidates': 1, 'released': 0})
        self.assertEqual(self.phases(), {SOURCE.format(1): 'deleting'})
        self.client.keeps_packages = False
        self.release().run()
        self.assertEqual(self.client.deleted, [[1], [1]])
        self.assertEqual(self.phases(), {SOURCE.format(1): 'retired'})

    def test_a_crash_between_intent_and_deletion_is_finished_by_the_next_pass(self):
        self.add(1)

        def crash():
            raise KeyboardInterrupt

        self.client.before_delete = crash
        with self.assertRaises(KeyboardInterrupt):
            self.release().run()
        self.assertEqual((self.client.deleted, self.phases()), ([], {SOURCE.format(1): 'deleting'}))
        self.client.before_delete = lambda: None
        self.release().run()
        self.assertEqual((self.client.deleted, self.phases()), ([[1]], {SOURCE.format(1): 'retired'}))

    def test_one_complete_hoster_set_is_enough_when_the_mirrors_were_skipped(self):
        package = self.add(1, links=2)
        first, second = package['links']
        second['status'] = 4
        (self.reception / 'Booksys-1' / second['name']).unlink()
        record = {'downloads': {'a': {'hoster': 'One', 'urls': [first['url']]},
                                'b': {'hoster': 'Two', 'urls': [second['url']]}}}
        with patch.object(CollectorState, 'captured', return_value={'items': {SOURCE.format(1): record}}):
            self.assertEqual(self.release().run(), {'candidates': 1, 'released': 1})
        self.assertEqual(self.client.deleted, [[1]])


if __name__ == '__main__':
    unittest.main()

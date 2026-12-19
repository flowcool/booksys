"""Verify the stored projection through the catalogue and reader selection."""
from pathlib import Path
import os
from tempfile import TemporaryDirectory
import unittest

from library.primitives import empty
from library.store import Change
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ReaderIdentityTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = create_store(self, Path(folder.name), empty())
        self.database = self.store._database

    def test_decision_writes_keep_reader_identity_current(self):
        key = 'a' * 64
        record = {'sha256': key, 'format': 'cbz', 'size': 1, 'origins': [],
                  'work_result': {'status': 'identified', 'work': {'title': 'First'}}}
        for revision, title in enumerate(('First', 'Replacement')):
            record['work_result']['work']['title'] = title
            self.store.commit(Change(upserts={'assets': {key: record}}), expected_revision=revision)
            with self.database.connection() as db:
                self.assertEqual(db.execute("""
                    SELECT reader_identity #>> '{work,title}' FROM assets WHERE id=%s
                """, (key,)).fetchone(), (title,))

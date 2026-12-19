"""Operational record fidelity and result fences on a freshly created catalogue."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory

from library.codec import decode, encode
from library.operational_state import CollectorState, CopyOperations, apply_completion
from library.primitives import LibraryError, empty
from library.operational_fields import sync
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class OperationalRecordsTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = create_store(self, Path(folder.name), empty())
        self.database = self.store._database

    def test_legacy_record_fidelity_and_scoped_journal_selection(self):
        asset='a'*64
        raw=encode({'record':{'format':'cbz','size':4,'pages':1,'contested':False,
            'target':'shared','admission':{'target':'shared'},'extra':{'$booksys':True,'zero':0,'null':None,'infinity':float('inf')},
            'page_manifest':[{'name':'one','sha256':'b'*64,'size':4}]}})
        with self.database.connection(write=True) as db:
            db.execute('INSERT INTO assets(id,revision,payload) VALUES(%s,7,%s)',(asset,raw))
            sync(db, 'assets', (asset,), decode(raw)['record'])
        operations = CopyOperations(self.database, 'admission')
        for identity, owner in [('ours', asset), ('other', 'b'*64), ('invalid', None)]:
            operations.phase({'id': identity, 'asset': owner, 'kind': 'legacy', 'manifest': {'book.cbz': ''}})
        state = CollectorState(Path('unused'), database=self.database)
        state.submission('source', {'status': 'queued', 'package_id': 0, 'links': ['u', 'u'], 'primary_links': []})
        self.assertEqual(state.monitor()['submissions']['source']['links'], ['u', 'u'])
        with self.database.connection() as db:
            self.assertEqual(db.execute('SELECT payload FROM assets').fetchone()[0],raw)
            self.assertEqual(db.execute('SELECT contested,size FROM assets').fetchone(),(False,4))
            self.assertEqual(db.execute("SELECT position,url FROM submission_links WHERE role='links' ORDER BY position").fetchall(),[(0,'u'),(1,'u')])
            self.assertEqual(db.execute("SELECT DISTINCT asset FROM asset_destinations WHERE target='shared'").fetchall(),[(asset,)])
        selected=operations.for_asset(asset,lambda record,key:True)
        self.assertEqual([record['id'] for record in selected],['invalid','ours'])

    def test_deadline_and_uncertain_browser_limit_survive_write(self):
        from library.native_projection import project
        schedule={'not_before':'2026-11-16T12:00:00+00:00','remote_deadline':'unrepresentable','review_block':True}
        category={'deep_page':0,'last_cycle':'2026-11-16T11:59:00+00:00'}
        state=CollectorState(Path('unused'),database=self.database)
        state.patch_monitor(schedule=schedule)
        state.category('category', category)
        before=project('collection',state.monitor())
        state.category('category',category)
        after=state.native_view('collection','monitor')
        self.assertEqual(before,after)
        item=next(iter(after['items'].values()))
        self.assertEqual(datetime.fromisoformat(item['due_at']),datetime(2026,11,16,12,4,tzinfo=timezone.utc))
        self.assertEqual(item['blocked'],'remote_review_block')
        with self.database.connection() as db:
            self.assertEqual(db.execute('SELECT remote_deadline_kind,remote_deadline_at FROM collection_checkpoints').fetchone(),('unrepresentable',None))

    def test_stale_completion_cannot_replace_newer_phase(self):
        old={'id':'copy','kind':'legacy','asset':'a'*64,'phase':'intent','manifest':{}}
        owner=CopyOperations(self.database,'admission')
        owner.phase(old)
        completion=owner.prepare({**old,'phase':'committed'})
        owner.phase({**old,'phase':'prepared'})
        with self.assertRaisesRegex(LibraryError,'Copy operation result conflict'):
            with self.database.connection(write=True) as db:
                apply_completion(db,completion)
        self.assertEqual(owner.get('copy'), {**old, 'phase': 'prepared'})
        with self.database.connection() as db:
            self.assertEqual(db.execute("SELECT phase FROM copy_operations WHERE id='copy'").fetchone(),
                             ('prepared',))


if __name__=='__main__':
    unittest.main()

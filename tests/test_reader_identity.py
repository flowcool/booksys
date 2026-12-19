"""Verify the stored projection through the catalogue and reader selection."""
from copy import deepcopy
from pathlib import Path
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from library.admission import AdmissionPublisher
from library.codec import encode
from library.primitives import empty
from library.reader_selection import identity
from library.store import query_values
from tests.postgres_fixture import create_store


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ReaderIdentityTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = create_store(self, Path(folder.name), empty())
        self.database = self.store._database

    def test_payload_writes_keep_reader_identity_current(self):
        insert = 'INSERT INTO assets (id, revision, payload) VALUES (%s, 7, %s)'
        raw = encode({'record': {'work_result': {'status': 'identified', 'work': {'title': 'First'}}}})
        replacement = encode({'record': {'work_result': {'status': 'identified', 'work': {'title': 'Replacement'}}}})
        with self.database.connection(write=True) as db:
            db.execute(insert, ('first', raw))
            db.execute(insert, ('unknown', encode({'record': {}})))
            self.assertEqual(db.execute("""
                SELECT reader_identity #>> '{work,title}' FROM assets WHERE id='first'
            """).fetchone(), ('First',))

            upsert = insert + ' ON CONFLICT(id) DO UPDATE SET payload=excluded.payload'
            db.execute(upsert, ('new', replacement))
            db.execute(upsert, ('first', replacement))
            self.assertEqual(db.execute("""
                SELECT id,reader_identity #>> '{work,title}' FROM assets ORDER BY id
            """).fetchall(), [('first', 'Replacement'), ('new', 'Replacement'), ('unknown', None)])

    def test_classified_order_and_selection_match_legacy_query(self):
        work_result = {
            'status': 'identified',
            'work': {'title': "L’Étoile du Nord", 'series': 'Les Horizons', 'number': '01,0',
                     'integral': False, 'author': 'An Author',
                     'contributors': [{'role': 'dessin', 'name': 'An Artist'}],
                     'summary': 'Unrelated work evidence'},
            'field_conflicts': {'publisher': ['Irrelevant conflict']},
            'concordant_candidates': [
                {'source': 'bedetheque', 'edition_ref': 'edition', 'provenance': {'canonical_album_ref': 'album'}},
                {'source': 'bedetheque', 'edition_ref': 'fallback'},
                {'source': 'other', 'work_ref': 42},
            ],
            'candidates': [{'evidence': 'Unrelated candidate evidence'}],
        }
        asset_ids = [letter * 64 for letter in 'abcdefgh']
        earliest, wrong_edition, selected, tie, conflicted, excluded, pending, incoming = asset_ids
        assets = {}
        with self.database.connection(write=True) as db:
            for key in reversed(asset_ids[:-1]):
                record = {'status': 'validated', 'work_result': deepcopy(work_result),
                          'identity': {'edition': 'matching-edition'}}
                if key == wrong_edition:
                    record['edition'] = 'another-edition'
                if key == conflicted:
                    record['work_result']['field_conflicts']['author'] = ['Conflicting author']
                if key == excluded:
                    record['disposition'] = 'defer'
                page = '1' if key == earliest else '2'
                record['admission'] = self.operation(key, page)
                assets[key] = record
                projection = query_values('assets', record)
                db.execute("""
                    INSERT INTO assets (id,revision,payload,edition_id,identity_status,technical_status,disposition)
                    VALUES (%s, 1, %s, %s, %s, %s, %s)
                """, (key, encode({'record': record}), projection[4], *projection[8:10], projection[11]))
                db.execute("INSERT INTO asset_admission(asset,operation,status) VALUES (%s,%s,'classified')", (key, key))
                db.execute("""
                    INSERT INTO copy_operations(namespace,id,payload,phase,created_at)
                    VALUES ('admission',%s,'{}',%s,%s)
                """, (key, 'prepared' if key == pending else 'committed',
                      '2026-01-01' if key == earliest else '2026-01-02'))
        with self.database.connection() as db:
            old_rows = db.execute("""
                SELECT a.id, a.edition_id, COALESCE(a.payload::jsonb->'record'->'work_result','{}'::jsonb)
                    - ARRAY['candidates','provenance','evidence','candidate_concordance']
                FROM assets a JOIN asset_admission p ON p.asset=a.id
                JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                WHERE a.technical_status='validated' AND a.identity_status='identified'
                    AND (a.disposition IS NULL OR a.disposition NOT IN ('exclude','defer'))
                    AND p.status='classified' AND o.phase='committed'
                ORDER BY o.created_at, a.id
            """).fetchall()
        legacy = [(key, {'edition': edition, 'work_result': result}) for key, edition, result in old_rows]
        candidate = self.store.classified_works()
        self.assertEqual([key for key, _ in candidate], [earliest, wrong_edition, selected, tie, conflicted])
        self.assertEqual([(key, identity(row)) for key, row in candidate],
                         [(key, identity(row)) for key, row in legacy])

        state = {'assets': {incoming: {'work_result': work_result, 'edition': 'matching-edition'}}}
        for page, expected in [('2', (selected, None)), ('3', (None, 'pages_differ'))]:
            decisions = []
            for peers in (legacy, candidate):
                publisher = Mock()
                publisher.store.backend().classified_works.return_value = peers
                publisher.store.result_set.side_effect = lambda action, scope: {
                    'assets': {key: {} if key == incoming else deepcopy(assets[key]) for key in scope['assets']}}
                operation = self.operation(incoming, page)
                with patch('library.admission.verify_admission'), patch('library.admission.verify'):
                    result = AdmissionPublisher.select_reader_copy(publisher, state, operation)
                decisions.append(((result or {}).get('duplicate_of'), operation.get('reader_selection', {}).get('review')))
            self.assertEqual(decisions, [expected, expected])

    @staticmethod
    def operation(asset, page):
        return {'id': asset, 'operation': asset, 'asset': asset, 'status': 'classified', 'target': 'offline',
                'signature': 'signature', 'conflict': 'scoped', 'manifest': {'book.cbz': 'artifact'},
                'transformation': {'status': 'validated', 'source_asset_sha256': asset, 'pages': 1,
                                   'artifact_sha256': 'artifact', 'page_manifest': [{'sha256': page * 64}]}}

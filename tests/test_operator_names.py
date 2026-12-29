"""Operator-approved BD_X18 names, with synthetic names only."""
from __future__ import annotations

from base64 import b64encode
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
import zipfile
from xml.etree import ElementTree

from library.business_stages import BusinessStages
from library.catalog import Catalog
from library.primitives import LibraryError, empty
from library.reading_names import ReadingName
from library.telegram_paths import SCOPES
from library.telegram_pull import receipt_origin
from tests.postgres_fixture import create_catalog

COLUMNS = 'decision;motif;nom_actuel;nom_final;auteur;serie;tome;chapitre;titre;note;pages;asset'


def key(index: int) -> str:
    return f'{index:064x}'


def add(state, index: int, *, scope: str = 'BD_X18', digest: str = '', size: int = 1,
        label: str = 'file.cbz', **asset):
    digest = digest or key(index)
    channel, topic = SCOPES[scope]
    oid, origin = receipt_origin({
        'peer': channel, 'topic': topic, 'message': index, 'path': f'{scope}/{index}_{label}',
        'original_name': label, 'size': size, 'sha256': digest,
        'completion_proof': 'native', 'completion_ref': f'receipts/{index}.json'}, scope)
    state['origins'][oid] = {**origin, 'availability': 'validated', 'sha256': digest}
    state['assets'][digest] = {'sha256': digest, 'origins': [oid], 'size': size,
                               'format': 'cbz', 'pages': 1, 'status': 'validated', **asset}
    return digest


def row(asset: str, *, series: str = 'Sample Saga', volume: str = '', chapter: str = '',
        title: str = '', decision: str = 'OUI', author: str = '', final: str | None = None) -> str:
    if final is None:
        name = (ReadingName('BD_X18', series, title, volume=volume, chapter=chapter) if volume or chapter
                else ReadingName('BD_X18', title=title, kind='one-shot'))
        final = name.target()
    return ';'.join((decision, '', 'file.cbz', final, author, series, volume, chapter, title, '', '1', asset))


def approval(folder: Path, *rows: str) -> Path:
    path = folder / 'list.csv'
    path.write_text('\ufeff' + '\n'.join((COLUMNS, *rows)) + '\n', encoding='utf-8')
    return path


class ApprovalListTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_whole_list_is_refused_on_an_inconsistency(self):
        from library.operator_names import read_list

        good = row(key(1), volume='1')
        for name, rows in {
            'duplicate asset': (good, row(key(1), volume='2', decision='NON')),
            'duplicate path': (good, row(key(2), series='SAMPLE SAGA', volume='01')),
            'different name': (row(key(1), volume='1', final='adult/Other/Other v01.cbz'),),
            'series one-shot': (row(key(1), title='Alone', final='adult/_oneshots/Alone.cbz'),),
            'bad number': (row(key(1), volume='one', final='x'),),
        }.items():
            with self.subTest(name), self.assertRaises(LibraryError):
                read_list(approval(self.folder, *rows))
        _, total, rows = read_list(approval(self.folder, good, row(key(2), volume='1', decision='NON')))
        self.assertEqual((total, [item['asset'] for item in rows]), (2, [key(1)]))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ApprovalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = datetime.now(timezone.utc)
        environment = patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies',
                                              'BOOKSYS_READING_ROOT': ''})
        environment.start()
        self.addCleanup(environment.stop)

    def catalog(self, state) -> Catalog:
        return create_catalog(self, self.folder / 'state', state)

    def approve(self, catalog, *rows, apply=True, **options):
        from library.operator_names import approve_names

        return approve_names(catalog, approval(self.folder, *rows), 'synthetic review',
                             apply_changes=apply, **options)

    def describe(self, catalog, asset):
        from library.reading import describe_asset

        return describe_asset(catalog, asset, catalog.backend().get('assets', asset, media=False),
                              allow_integrals=True)

    def test_records_an_honest_identity_and_names_each_kind(self):
        from library.reader_selection import identity, work_comparison

        state = empty()
        keys = [add(state, index) for index in range(1, 6)]
        catalog = self.catalog(state)
        rows = (row(keys[0], volume='3', title='Night', author='A. Writer'),
                row(keys[1], chapter='3', title='Night'),
                row(keys[2], chapter='3,5'),
                row(keys[3], series='', title='Alone'),
                row(keys[4], volume='3', chapter='5'))
        preview = self.approve(catalog, *rows, apply=False)
        self.assertEqual(preview['counts'], {'approved': 5})
        self.assertNotIn('work_result', catalog.backend().get('assets', keys[0], media=False))
        self.assertEqual(self.approve(catalog, *rows)['counts'], {'approved': 5})

        result = catalog.backend().get('assets', keys[0], media=False)['work_result']
        self.assertEqual((result['status'], result['reason_code'], result['identification_method']),
                         ('identified', 'operator_name', 'operator-name-v1'))
        self.assertEqual((result['candidates'], result['concordant_candidates'], result['field_conflicts']),
                         ([], [], {}))
        self.assertEqual(result['work'], {'family': 'BD_X18', 'series': 'Sample Saga', 'number': '3',
                                          'title': 'Night', 'author': 'A. Writer'})
        proof = result['operator_name']
        self.assertEqual((proof['kind'], proof['volume'], proof['chapter']), ('volume', '3', ''))
        self.assertEqual(proof['approval']['list_sha256'],
                         hashlib.sha256((self.folder / 'list.csv').read_bytes()).hexdigest())
        self.assertEqual([self.describe(catalog, asset).naming().target() for asset in keys], [
            'adult/Sample Saga/Sample Saga v03 - Night.cbz',
            'adult/Sample Saga/Sample Saga c003 - Night.cbz',
            'adult/Sample Saga/Sample Saga c003.5.cbz',
            'adult/_oneshots/Alone.cbz',
            'adult/Sample Saga/Sample Saga v03 c005.cbz'])

        books = [self.describe(catalog, asset) for asset in keys]
        self.assertEqual(len({book.issue_key for book in books}), 5)
        self.assertEqual(len({book.legacy_issue_key for book in books[:2]} | {books[4].legacy_issue_key}), 3)
        works = [identity(catalog.backend().get('assets', asset, media=False)) for asset in keys]
        for other in works[1:]:
            self.assertFalse(work_comparison(works[0], other)[1])

    def test_skips_each_unusable_asset_with_a_reason_and_reruns_without_writes(self):
        state = empty()
        good = add(state, 1)
        other_scope = add(state, 2, scope='BD_Adults')
        screened = add(state, 3, label='underage.cbz')
        identified = add(state, 4, work_result={'status': 'identified', 'work': {'series': 'Known'}})
        deferred = add(state, 5, disposition='defer')
        claimed = add(state, 6)
        approved_text = add(state, 7)
        second = add(state, 8)
        catalog = self.catalog(state)
        from library.work_items import WorkItems

        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        work.add('metadata', claimed, input_rev='r', method='m', now=self.now)
        self.assertIsNotNone(work.claim('metadata', 'worker', now=self.now))
        keys = (good, other_scope, screened, identified, deferred, claimed, key(99), approved_text, second)
        rows = [row(asset, volume=str(number)) for number, asset in enumerate(keys, 1)]
        rows[7] = row(approved_text, volume='8', title='Underage')

        limited = self.approve(catalog, *rows, limit=1)
        self.assertEqual(limited['assets'], {'approved': [good]})
        report = self.approve(catalog, *rows)
        self.assertEqual(report['assets'], {
            'already_approved': [good], 'not_bd_x18': [other_scope],
            'content_screen': [screened, approved_text], 'already_identified': [identified],
            'not_eligible': [deferred], 'in_progress': [claimed], 'unknown_asset': [key(99)],
            'approved': [second]})
        revision = catalog.revision
        self.assertNotIn('approved', self.approve(catalog, *rows)['counts'])
        self.assertEqual(catalog.revision, revision)

    def test_discovery_keeps_the_approval_and_schedules_the_copy(self):
        from library.metadata import prepare_enrichment
        from library.stage_tasks import StageTasks
        from library.work_items import WorkItems
        from booksys_core.errors import ResultInputsChanged

        state = empty()
        asset = add(state, 1, stage_metadata={'outcome': 'retry', 'method': 'old-method',
                                              'next_at': (self.now - timedelta(days=1)).isoformat()})
        catalog = self.catalog(state)
        StageTasks.upgrade(catalog.backend())
        business = BusinessStages(catalog, self.folder, self.folder, MagicMock())
        stale = prepare_enrichment(catalog, asset, MagicMock(), [], family_only=True)
        stale['assets'][asset]['work_result'] = {'status': 'review', 'work': {}}
        self.approve(catalog, row(asset, chapter='2'))
        with self.assertRaises(ResultInputsChanged):
            catalog.save(stale, expected=stale['revision'])

        recorded = catalog.backend().get('assets', asset, media=False)['work_result']
        providers = MagicMock()
        after = prepare_enrichment(catalog, asset, providers, [])
        self.assertEqual(after['assets'][asset]['work_result'], recorded)
        self.assertEqual(providers.mock_calls, [])
        for method in ('metadata-step-v1', None):
            with patch.dict('library.stage_model.METHODS', {'metadata': method} if method else {}):
                closure = catalog.working_set('identify', {'assets': [asset]}, media=False)
                stages = [item.stage for item in business.obligations(closure, asset, now=self.now)]
                self.assertEqual(stages, ['evidence', 'copies'])
        business.discover(StageTasks(catalog.backend()), now=self.now, keys=[asset])
        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        self.assertEqual(work.counts('copies'), {'copies': {'ready': 1}})
        self.assertEqual(work.counts('metadata'), {})

    def test_malformed_contradicted_or_foreign_approval_is_held(self):
        from library.work_items import WorkHeld

        state = empty()
        asset = add(state, 1)
        catalog = self.catalog(state)
        self.approve(catalog, row(asset, chapter='2'))
        original = catalog.read()['assets'][asset]

        def change(record, name):
            if name == 'proof':
                record['work_result']['operator_name']['kind'] = 'volume'
            elif name == 'work':
                record['work_result']['work']['number'] = '2'
            elif name == 'override':
                record['overrides'] = {'series': 'Another'}

        for name in ('proof', 'work', 'override'):
            current = catalog.read()
            record = current['assets'][asset] = {**original, 'work_result': {
                **original['work_result'], 'work': dict(original['work_result']['work']),
                'operator_name': dict(original['work_result']['operator_name'])}}
            change(record, name)
            catalog.save(current, expected=current['revision'])
            with self.subTest(name), self.assertRaises(WorkHeld):
                self.describe(catalog, asset)

        current = catalog.read()
        current['assets'][asset] = original
        other = empty()
        add(other, 1, scope='BD_Adults')
        (oid, origin), = other['origins'].items()
        current['origins'][oid] = origin
        current['assets'][asset] = {**original, 'origins': [oid]}
        catalog.save(current, expected=current['revision'])
        with self.assertRaises(WorkHeld):
            self.describe(catalog, asset)

    def test_cli_previews_by_default(self):
        from contextlib import redirect_stdout
        import io
        import json
        import sys
        from library.cli import main

        state = empty()
        asset = add(state, 1)
        catalog = self.catalog(state)
        path = approval(self.folder, row(asset, volume='1'))
        output = io.StringIO()
        arguments = ['cli', '--state', str(catalog.directory), 'approve-names', str(path), '--label', 'review']
        with patch.object(sys, 'argv', arguments), patch('library.launcher.verify_startup'), redirect_stdout(output):
            self.assertEqual(main(), 0)
        report = json.loads(output.getvalue())
        self.assertEqual((report['applied'], report['counts']), (False, {'approved': 1}))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ApprovalPublicationTests(unittest.TestCase):
    def test_chapter_and_one_shot_reach_the_reading_library(self):
        from library.admission import AdmissionPublisher
        from library.operator_names import approve_names
        from library.reading import ReadingPublisher
        from library.reading_continuous import ReadingContinuous
        from test_library_readers import image_bytes

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        archive, reception, library, reading = (base / name for name in ('archive', 'reception', 'library', 'reading'))
        for folder in (archive / 'BD_X18', reception, reading, base / 'work'):
            folder.mkdir(parents=True, mode=0o755)
        state = empty()
        assets = []
        for index in (1, 2):
            path = archive / 'BD_X18' / f'{index}_file.cbz'
            with zipfile.ZipFile(path, 'w') as book:
                book.comment = str(index).encode()
                book.writestr('001.png', image_bytes())
                book.writestr('ComicInfo.xml', '<ComicInfo><Title>Wrong</Title><Series>Wrong</Series>'
                                               '<Number>9</Number><Volume>9</Volume></ComicInfo>')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            manifest = [{'name': '001.png', 'size': len(image_bytes()),
                         'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
            comicinfo = b64encode(b'<ComicInfo><Title>Wrong</Title><Series>Wrong</Series>'
                                  b'<Number>9</Number></ComicInfo>').decode()
            assets.append(add(state, index, digest=digest, size=path.stat().st_size,
                              page_manifest=manifest, source_comicinfo_base64=comicinfo))
        catalog = create_catalog(self, base / 'state', state)
        approve_names(catalog, approval(base, row(assets[0], chapter='7', title='Night'),
                                        row(assets[1], series='', title='Alone')), 'review', apply_changes=True)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        cutoff = datetime.now(timezone.utc)
        with patch('library.origins.ARCHIVE_ROOT', archive), patch('library.decode.WORK_ROOT', str(base / 'work')):
            for asset in assets:
                AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset)
            service = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(service.close)
            self.assertEqual([service.step(), service.step()], ['done', 'done'])

        expected = {'adult/Sample Saga/Sample Saga c007 - Night.cbz': ('Sample Saga', 'Night'),
                    'adult/_oneshots/Alone.cbz': (None, 'Alone')}
        self.assertEqual(sorted(record['target'] for record in publisher.records().values()), sorted(expected))
        for target, (series, title) in expected.items():
            with zipfile.ZipFile(reading / target) as book:
                info = ElementTree.fromstring(book.read('ComicInfo.xml'))
            self.assertEqual((info.findtext('Series'), info.findtext('Title'), info.findtext('Number'),
                              info.findtext('Volume'), info.findtext('AgeRating')),
                             (series, title, None, None, 'Adults Only 18+'))


if __name__ == '__main__':
    unittest.main()

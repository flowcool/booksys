"""Operator-approved adult names, with synthetic names only."""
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

from library import content_screen
from library.business_stages import BusinessStages
from library.catalog import Catalog
from library.primitives import LibraryError, digest, empty
from library.reading_names import ReadingName
from library.telegram_paths import ADULT_SCOPES, SCOPES
from library.telegram_pull import receipt_origin
from library.work_identity import normalized
from tests.postgres_fixture import create_catalog
from tests.reading_journal_fixture import set_publications

COLUMNS = 'decision;motif;nom_actuel;nom_final;auteur;serie;tome;chapitre;titre;note;pages;asset;double_de'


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
        title: str = '', decision: str = 'OUI', author: str = '', final: str | None = None,
        kept: str = '') -> str:
    if final is None:
        name = (ReadingName('BD_X18', series, title, volume=volume, chapter=chapter) if volume or chapter
                else ReadingName('BD_X18', title=title, kind='one-shot'))
        final = name.target()
    return ';'.join((decision, '', 'file.cbz', final, author, series, volume, chapter, title, '', '1', asset, kept))


def reading_publisher(test, folder: Path):
    from library.reading import ReadingPublisher

    root = folder / 'reading'
    root.mkdir(mode=0o755)
    publisher = ReadingPublisher(root, folder / 'state', check_mount=lambda: None)
    patched = patch('library.reading.configured', return_value=publisher)
    patched.start()
    test.addCleanup(patched.stop)
    return publisher


def double(asset: str, kept: str = '') -> str:
    return row(asset, decision='DOUBLON', final='', series='', kept=kept)


def approval(folder: Path, *rows: str) -> Path:
    path = folder / 'list.csv'
    path.write_text('\ufeff' + '\n'.join((COLUMNS, *rows)) + '\n', encoding='utf-8')
    return path


class OperatorNameHoldTest(unittest.TestCase):
    def test_scoped_hold_and_approved_evidence(self):
        from library import evidence_stage
        from library.operator_names import name_required
        from library.stage_model import Task
        from library.work_items import WorkHeld

        state = empty()
        asset_id = add(state, 1)
        asset = state['assets'][asset_id]
        scope = next(iter(state['origins'].values()))['path'].split('/')[1]
        stamp = datetime(2026, 12, 30, tzinfo=timezone.utc)
        with patch.dict(os.environ, {'BOOKSYS_OPERATOR_NAME_SOURCES': ''}):
            self.assertTrue(any(not task.blocked for task in BusinessStages.obligations(state, asset_id, now=stamp)))
        with patch.dict(os.environ, {'BOOKSYS_OPERATOR_NAME_SOURCES': scope, 'BOOKSYS_WORK_STAGES': 'metadata'}):
            only, = BusinessStages.obligations(state, asset_id, now=stamp)
            self.assertEqual((only.stage, only.blocked), ('metadata', 'operator_name_required'))
        with patch.dict(os.environ, {'BOOKSYS_OPERATOR_NAME_SOURCES': scope, 'BOOKSYS_WORK_STAGES': 'evidence,metadata'}):
            member = {'path': 'bundle-inputs/member.cbz', 'parent': asset['origins'][0]}
            direct = asset['origins']
            state['origins']['member'], asset['origins'] = member, ['member']
            self.assertFalse(name_required(state, asset_id))
            asset['origins'] = direct
            blocked = BusinessStages.obligations(state, asset_id, now=stamp)
            self.assertEqual({task.stage: task.blocked for task in blocked},
                             dict.fromkeys(('evidence', 'metadata'), 'operator_name_required'))
            with patch('library.content_screen.matches', return_value=True):
                screen, = BusinessStages.obligations(state, asset_id, now=stamp)
                self.assertTrue(screen.input_revision.startswith(content_screen.METHOD + ':'))
            pending = blocked[0]
            task = Task(pending.key, 'evidence', asset_id, pending.input_revision, pending.method, None, stamp.isoformat())
            catalog = MagicMock()
            catalog.working_set.return_value = state
            with patch.object(evidence_stage, 'VisionReader') as vision:
                with self.assertRaisesRegex(WorkHeld, 'Operator name required'):
                    evidence_stage.execute(catalog, Path('.'), task, stamp)
                vision.assert_not_called()
            asset['work_result'] = {'status': 'identified', 'work': {'family': 'BD_X18', 'series': 'Example', 'number': '1'}}
            self.assertFalse(name_required(state, asset_id))
            self.assertFalse(any(job.blocked for job in BusinessStages.obligations(state, asset_id, now=stamp)))
            asset['work_result'] = {'status': 'identified', 'reason_code': 'operator_name',
                                    'work': {'family': 'BD_X18', 'series': 'Example', 'number': '1'}}
            self.assertFalse(any(job.blocked for job in BusinessStages.obligations(state, asset_id, now=stamp)))
            reader = MagicMock(model='test', provider='gemini', key='offline')
            with patch.object(evidence_stage, 'scan_barcodes', return_value={}), patch.object(evidence_stage, 'run') as read:
                _, result = evidence_stage.collect(Path('unused'), asset_id, asset, reader, Path('.'))
                self.assertTrue(result['vision_skipped'])
                read.assert_not_called()
                self.assertEqual(reader.mock_calls, [])


    @unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
    def test_approval_releases_stored_items(self):
        from library.operator_names import approve_names
        from library.stage_tasks import StageTasks
        from library.work_items import WorkItems

        raw = empty()
        asset_id = add(raw, 1)
        scope = next(iter(raw['origins'].values()))['path'].split('/')[1]
        stamp = datetime(2026, 12, 30, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            'BOOKSYS_OPERATOR_NAME_SOURCES': scope, 'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies',
        }):
            root = Path(directory)
            catalog = create_catalog(self, root / 'state', raw)
            reading_publisher(self, root)
            backend = catalog.backend()
            stage_tasks = StageTasks(backend)
            work = WorkItems(backend._database)
            stages = BusinessStages(catalog, root, root, MagicMock())
            stages.discover(stage_tasks, keys=[asset_id], now=stamp)
            self.assertEqual(work.counts('evidence'), {'evidence': {'blocked': 1}})
            self.assertEqual(work.counts('metadata'), {'metadata': {'blocked': 1}})
            listing = approval(root, row(asset_id, chapter='1'))
            result = approve_names(catalog, listing, 'review-test', apply_changes=True)
            self.assertEqual(result['counts'], {'approved': 1})
            stages.discover(stage_tasks, keys=[asset_id], now=stamp)
            for queue in ('evidence', 'metadata'):
                with backend._database.connection() as db:
                    self.assertEqual(db.execute('SELECT state,wait_reason FROM work_items WHERE stage=%s AND item=%s',
                                                (queue, asset_id)).fetchone(), ('ready', ''))
            claimed = work.claim_item('metadata', asset_id, 'test', now=stamp)
            self.assertIsNotNone(claimed)
            from library.stage_model import METHODS, Obligation, Task
            pending = Obligation('metadata', asset_id, claimed.input_rev, METHODS['metadata'])
            task = Task(pending.key, 'metadata', asset_id, pending.input_revision, pending.method, None, stamp.isoformat())
            with patch('library.metadata.search') as search:
                self.assertEqual(stages.execute(task, now=stamp).outcome, 'done')
                search.assert_not_called()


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
            'bad kept copy': (double(key(1), '../x.cbz'),),
            'keeps itself': (double(key(1), key(1)),),
        }.items():
            with self.subTest(name), self.assertRaises(LibraryError):
                read_list(approval(self.folder, *rows))
        _, total, rows = read_list(approval(self.folder, good, row(key(2), volume='1', decision='NON')))
        self.assertEqual((total, [item['asset'] for item in rows]), (2, [key(1)]))


STANDARD_COLUMNS = 'decision;nom_final;auteur;serie;tome;titre;asset;double_de;famille'


def standard(asset: str, final: str, *, family: str = 'BD', series: str = 'Plain Saga', volume: str = '',
             title: str = '', decision: str = 'OUI', kept: str = '') -> str:
    return ';'.join((decision, final, '', series, volume, title, asset, kept, family))


def standard_list(folder: Path, *rows: str) -> Path:
    path = folder / 'standard.csv'
    path.write_text('\n'.join((STANDARD_COLUMNS, *rows)) + '\n', encoding='utf-8')
    return path


class StandardListTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def read(self, *rows):
        from library.operator_names import read_list

        return read_list(standard_list(self.folder, *rows))[2]

    def test_the_final_name_gives_the_number_form(self):
        forms = (
            ('BD', 'bd/Plain Saga/Plain Saga v01.cbz', '1', '', 'volume', '1'),
            ('BD', 'bd/Plain Saga/Plain Saga v01bis.cbz', '1bis', '', 'volume', '1bis'),
            ('BD', 'bd/Plain Saga/Plain Saga v01-02.cbz', '1–2', '', 'volume', '1-2'),
            ('BD', 'bd/Plain Saga/Plain Saga c010 - Start.cbz', '10', 'Start', 'chapter', 'c10'),
            ('BD', 'bd/Plain Saga/Plain Saga Intégrale 01.cbz', '1', '', 'integral', 'i1'),
            ('BD', 'bd/Plain Saga/Plain Saga Intégrale.cbz', '', '', 'integral', 'i'),
            ('BD', 'bd/Plain Saga/Plain Saga Hors-série - Extra.cbz', '', 'Extra', 'special', 'h extra'),
            ('Comics', 'comics/Plain Saga/Plain Saga Hors-série 04.cbz', '4', '', 'special', 'h4'),
            ('Comics', 'comics/Plain Saga/Plain Saga #117-118.cbz', '117–118', '', 'issue', '117-118'),
            ('Comics', 'comics/Plain Saga/Plain Saga #142b.cbz', '142b', '', 'issue', '142b'),
            ('Comics', 'comics/Plain Saga/Plain Saga v02 #001.cbz', '1', '', 'issue', 'v2#1'),
            ('Periodical', 'periodicals/Plain Saga/Plain Saga #4318.cbz', '4318', '', 'issue', '4318'),
            ('Periodical', 'periodicals/Plain Saga/Plain Saga Hors-série 10.cbz', '10', '', 'special', 'h10'),
        )
        from library.operator_names import name_of, work_fields

        for index, (family, final, volume, title, kind, number) in enumerate(forms, 1):
            with self.subTest(final):
                proof = self.read(standard(key(index), final, family=family, volume=volume,
                                           title=title))[0]['proof']
                self.assertEqual((proof['kind'], work_fields(proof)['number'], name_of(proof).target()),
                                 (kind, number, final))
                self.assertFalse(name_of(proof).is_adult)
        proof = self.read(standard(key(1), 'manga/_oneshots/Alone.cbz', family='Manga', series='',
                                   title='Alone'))[0]['proof']
        self.assertEqual((proof['kind'], proof['standard']), ('one-shot', True))

    def test_refuses_a_name_that_no_form_gives(self):
        for name, line in {
            'other root': standard(key(1), 'adult/Plain Saga/Plain Saga v01.cbz', volume='1'),
            'other number': standard(key(1), 'bd/Plain Saga/Plain Saga Hors-série 01.cbz', volume='1bis'),
            'unknown family': standard(key(1), 'bd/Plain Saga/Plain Saga v01.cbz', family='Novel', volume='1'),
        }.items():
            with self.subTest(name), self.assertRaises(LibraryError):
                self.read(line)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class StandardPublicationTests(unittest.TestCase):
    def test_standard_names_are_published_and_their_sources_stay(self):
        from library.admission import AdmissionPublisher
        from library.operator_names import approve_names
        from library.reading import ReadingPublisher
        from library.reading_continuous import ReadingContinuous
        from library.source_retirement import SourceHeld, SourceRetirement
        from test_library_readers import image_bytes

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        archive, reception, library, reading = (base / name for name in ('archive', 'reception', 'library', 'reading'))
        for folder in (archive / 'BD_FrBe', reception, reading, base / 'work'):
            folder.mkdir(parents=True, mode=0o755)
        state, assets, files = empty(), [], []
        manifest = [{'name': '001.png', 'size': len(image_bytes()),
                     'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
        for index in (1, 2, 3):
            path = archive / 'BD_FrBe' / f'{index}_file.cbz'
            with zipfile.ZipFile(path, 'w') as book:
                book.comment = str(index).encode()
                book.writestr('001.png', image_bytes())
            files.append(path)
            assets.append(add(state, index, scope='BD_FrBe', digest=hashlib.sha256(path.read_bytes()).hexdigest(),
                              size=path.stat().st_size, page_manifest=manifest, assertions=[]))
        adult = add(state, 4)
        claimed_adult = add(state, 5, scope='BD_FrBe', work_result={
            'status': 'review', 'work': {}, 'field_conflicts': {'adult': []}})
        catalog = create_catalog(self, base / 'state', state)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        first = standard(assets[0], 'periodicals/Plain Weekly/Plain Weekly #012.cbz', family='Periodical',
                         series='Plain Weekly', volume='12')
        second = standard(assets[1], 'comics/Plain Saga/Plain Saga v02 #001.cbz', family='Comics', volume='1')
        rows = (first, second,
                standard(adult, 'bd/Plain Saga/Plain Saga v04.cbz', volume='4'),
                standard(claimed_adult, 'bd/Plain Saga/Plain Saga v05.cbz', volume='5'))
        with patch('library.reading.configured', return_value=publisher):
            report = approve_names(catalog, standard_list(base, *rows), 'review', apply_changes=True)
            self.assertEqual(report['assets'], {'approved': assets[:2], 'not_standard_source': [adult],
                                                'adult_classification': [claimed_adult]})
            # An adult row still needs an adult source.
            report = approve_names(catalog, approval(base, row(assets[2], volume='1')), 'review',
                                   apply_changes=True)
            self.assertEqual(report['assets'], {'not_adult_source': [assets[2]]})
        cutoff = datetime.now(timezone.utc)
        with patch('library.origins.ARCHIVE_ROOT', archive), patch('library.decode.WORK_ROOT', str(base / 'work')):
            for asset in assets[:2]:
                AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset)
            service = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(service.close)
            # The adult-only mode leaves standard files in the queue.
            with patch.dict(os.environ, {'BOOKSYS_ADULT_ONLY': '1'}):
                self.assertEqual(service.step(), 'idle')
            self.assertEqual([service.step(), service.step()], ['done', 'done'])
            self.assertEqual(sorted(item['target'] for item in publisher.records().values()),
                             ['comics/Plain Saga/Plain Saga v02 #001.cbz',
                              'periodicals/Plain Weekly/Plain Weekly #012.cbz'])
            with zipfile.ZipFile(reading / 'comics/Plain Saga/Plain Saga v02 #001.cbz') as book:
                info = ElementTree.fromstring(book.read('ComicInfo.xml'))
            self.assertEqual((info.findtext('Series'), info.findtext('Number'), info.findtext('AgeRating')),
                             ('Plain Saga', '1', None))
            with patch('library.reading.configured', return_value=publisher):
                report = approve_names(catalog, standard_list(
                    base, standard(assets[2], '', decision='DOUBLON', kept=assets[0])), 'review',
                    apply_changes=True)
            self.assertEqual(report['assets'], {'excluded': [assets[2]]})
            # The channel becomes adult later. The approved file and the duplicate keep their sources.
            with (patch('library.source_retirement.configured', return_value=publisher),
                  patch('library.source_retirement.ADULT_SCOPES', (*ADULT_SCOPES, 'BD_FrBe'))):
                retirement = SourceRetirement(catalog, library, publisher)
                for asset in assets:
                    with self.assertRaises(SourceHeld) as held:
                        retirement.retire(asset)
                    self.assertEqual(held.exception.hold, 'standard_file')
        self.assertTrue(all(path.exists() for path in files))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class StandardRefusalTests(unittest.TestCase):
    def test_retained_adult_family_and_a_publication_in_another_family(self):
        from library.operator_names import approve_names
        from library.reading import series_key

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        publisher = reading_publisher(self, base)
        state = empty()
        review = add(state, 1, scope='BD_FrBe', work_result={'status': 'review', 'work': {'family': 'BD_X18'}})
        override = add(state, 2, scope='BD_FrBe', overrides={'family': 'BD_X18'})
        other = add(state, 3, scope='BD_FrBe')
        catalog = create_catalog(self, base / 'state', state)
        target = 'bd/Plain Saga/Plain Saga v01.cbz'
        (publisher.root / target).parent.mkdir(parents=True)
        (publisher.root / target).write_bytes(b'copy')
        publisher.private.mkdir(mode=0o700)
        set_publications(publisher, {series_key('BD', 'Plain Saga') + ':' + digest('1'): {
            'asset': key(9), 'sha256': key(9), 'target': target, 'previous': '', 'pending': False}})
        report = approve_names(catalog, standard_list(
            base, standard(review, 'bd/First/First v01.cbz', series='First', volume='1'),
            standard(override, 'bd/Second/Second v01.cbz', series='Second', volume='1'),
            standard(other, 'manga/Plain Saga/Plain Saga v01.cbz', family='Manga', volume='1')),
            'review', apply_changes=True)
        self.assertEqual(report['assets'], {'adult_classification': [review, override],
                                            'work_already_published': [other]})
        self.assertEqual(report['existing_paths'], {other: target})

    def test_the_same_final_name_in_another_family_is_published(self):
        from library.operator_names import approve_names
        from library.reading import series_key

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        publisher = reading_publisher(self, base)
        state = empty()
        integral, suffixed, special, second = (add(state, number, scope='BD_FrBe') for number in range(1, 5))
        catalog = create_catalog(self, base / 'state', state)
        publisher.private.mkdir(mode=0o700)
        # Each published key has another form than the key of the listed row.
        published = {'Plain Saga Intégrale 01': ['integral'], 'Plain Saga v01bis': '01bis',
                     'Plain Saga Hors-série': 'h plain saga'}
        records = {}
        for number, (name, issue) in enumerate(published.items(), 6):
            target = f'bd/Plain Saga/{name}.cbz'
            (publisher.root / target).parent.mkdir(parents=True, exist_ok=True)
            (publisher.root / target).write_bytes(b'copy')
            records[series_key('BD', 'Plain Saga') + ':' + digest(issue)] = {
                'asset': key(number), 'sha256': key(number), 'target': target, 'previous': '', 'pending': False}
        set_publications(publisher, records)
        report = approve_names(catalog, standard_list(
            base, standard(integral, 'manga/Plain Saga/Plain Saga Intégrale 01.cbz', family='Manga', volume='1'),
            standard(suffixed, 'manga/Plain Saga/Plain Saga v01bis.cbz', family='Manga', volume='1bis'),
            standard(special, 'manga/Plain Saga/Plain Saga Hors-série.cbz', family='Manga'),
            standard(second, 'manga/Plain Saga/Plain Saga Intégrale 02.cbz', family='Manga', volume='2')),
            'review', apply_changes=True)
        self.assertEqual(report['assets'], {'work_already_published': [integral, suffixed, special],
                                            'approved': [second]})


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
        self.reading = reading_publisher(self, self.folder)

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
            'hentai/Sample Saga/Sample Saga c003 - Night.cbz',
            'hentai/Sample Saga/Sample Saga c003.5.cbz',
            'adult/_oneshots/Alone.cbz',
            'hentai/Sample Saga/Sample Saga v03 c005.cbz'])

        books = [self.describe(catalog, asset) for asset in keys]
        self.assertEqual(len({book.issue_key for book in books}), 5)
        self.assertEqual(len({book.legacy_issue_key for book in books[:2]} | {books[4].legacy_issue_key}), 3)
        works = [identity(catalog.backend().get('assets', asset, media=False)) for asset in keys]
        for other in works[1:]:
            self.assertFalse(work_comparison(works[0], other)[1])

    def test_volume_with_a_decimal_chapter_and_a_compound_title(self):
        state = empty()
        first, second = add(state, 1), add(state, 2)
        catalog = self.catalog(state)
        final = 'hentai/Synthetic Series/Synthetic Series v07 c033.1 - Book 3 - Title.cbz'
        self.approve(catalog, row(first, series='Synthetic Series', volume='07', chapter='33,1',
                                  title='Book 3 - Title', final=final),
                     row(second, series='Synthetic Series', volume='7', chapter='33.2', title='Book 3 - Title'))
        books = [self.describe(catalog, asset) for asset in (first, second)]
        self.assertEqual(books[0].naming().target(), final)
        self.assertNotEqual(books[0].issue_key, books[1].issue_key)

    def publish(self, records):
        """Record synthetic receipts: (asset, issue key, reading path, pending)."""
        issues = {}
        for index, (asset, issue, target, pending) in enumerate(records, 1):
            (self.reading.root / target).parent.mkdir(parents=True, exist_ok=True)
            (self.reading.root / target).write_bytes(b'copy')
            issues[issue or f'{key(index)}:{key(index)}'] = {
                'asset': asset, 'sha256': key(index), 'target': target, 'previous': '', 'pending': pending}
        self.reading.private.mkdir(mode=0o700, exist_ok=True)
        set_publications(self.reading, issues)

    def test_adopts_the_family_that_owns_the_series_folder(self):
        from library.reading import Candidate, series_key
        from library.work_items import WorkHeld

        state = empty()
        keys = [add(state, index) for index in range(1, 7)]
        catalog = self.catalog(state)

        def owned(family, series, number=1, year=None):
            identity = digest([family, normalized(series, 'series'), year]) if year else series_key(family, series)
            return (key(900), identity + ':' + digest(str(number)),
                    f'adult/{series}/{series} v{number:02d}.cbz', family == 'Manga')

        mixed = owned('Comics', 'Mixed Saga', 2)
        self.publish([owned('Manga', 'Owned Saga'), owned('BD', 'Mixed Saga'), (key(901), *mixed[1:]),
                      owned('BD', 'Dated Saga', year=2001),
                      (key(902), owned('BD', 'Unrelated')[1], 'adult/Taken Saga/Taken Saga v01.cbz', False)])
        rows = [row(keys[0], series='Owned Saga', volume='2'), row(keys[1], series='Mixed Saga', volume='3'),
                row(keys[2], series='Dated Saga', volume='2'), row(keys[3], series='Taken Saga', volume='2'),
                row(keys[4], series='Fresh Saga', volume='1'), row(keys[5], series='', title='Alone')]
        preview = self.approve(catalog, *rows, apply=False)
        report = self.approve(catalog, *rows)
        self.assertEqual(preview['assets'], report['assets'])
        self.assertEqual(report['assets'], {'approved': [keys[0], keys[4], keys[5]],
                                            'series_conflict': keys[1:4]})
        for asset in keys[1:4]:
            self.assertNotIn('work_result', catalog.backend().get('assets', asset, media=False))
        result = catalog.backend().get('assets', keys[0], media=False)['work_result']
        self.assertEqual((result['work']['family'], result['operator_name']['family']), ('Manga', 'Manga'))
        book = self.describe(catalog, keys[0])
        self.assertEqual((book.family, book.naming().is_adult), ('Manga', True))
        self.assertEqual(self.reading.target(book), 'adult/Owned Saga/Owned Saga v02.cbz')
        taken = Candidate(keys[3], '', Path(), 'BD_X18', 'Taken Saga', '2', '')
        with self.assertRaises(WorkHeld) as held:
            self.reading.target(taken)
        self.assertEqual(held.exception.reason, 'conflict_wait')
        fresh = catalog.backend().get('assets', keys[4], media=False)['work_result']
        self.assertEqual(fresh['work']['family'], 'BD_X18')

    def test_reports_a_work_that_is_already_published(self):
        from library.reading import series_key

        state = empty()
        keys = [add(state, index) for index in range(1, 4)]
        catalog = self.catalog(state)
        one_shot = digest(['Comics', 'one-shot', normalized('Old Story 2', 'title')]) + ':' + digest(['one-shot'])
        self.publish([
            (key(900), series_key('BD', 'Owned Saga') + ':' + digest('1'),
             'adult/Owned Saga/Owned Saga v01 - First.cbz', False),
            (key(901), one_shot, 'adult/_oneshots/Old Story 2.cbz', False)])
        rows = [row(keys[0], series='Owned Saga', volume='1'), row(keys[1], series='', title='Old - Story 2'),
                row(keys[2], series='Owned Saga', volume='2')]
        preview = self.approve(catalog, *rows, apply=False)
        report = self.approve(catalog, *rows)
        self.assertEqual(preview['assets'], report['assets'])
        self.assertEqual(report['assets'], {'work_already_published': keys[:2], 'approved': [keys[2]]})
        self.assertEqual(report['existing_paths'], {keys[0]: 'adult/Owned Saga/Owned Saga v01 - First.cbz',
                                                    keys[1]: 'adult/_oneshots/Old Story 2.cbz'})
        self.assertNotIn('work_result', catalog.backend().get('assets', keys[0], media=False))

    def test_refuses_the_second_row_of_one_work(self):
        state = empty()
        keys = [add(state, index) for index in range(1, 5)]
        catalog = self.catalog(state)
        rows = [row(keys[0], series='', title='New - Story 2'), row(keys[1], series='', title='New Story 2'),
                row(keys[2], volume='4', title='One'), row(keys[3], volume='04', title='Two')]
        preview = self.approve(catalog, *rows, apply=False)
        with patch.object(type(self.reading), 'journal', autospec=True,
                          side_effect=type(self.reading).journal) as journal:
            report = self.approve(catalog, *rows)
        self.assertEqual(journal.call_count, 1 + len(rows))  # Workers can publish between two rows.
        self.assertEqual(preview['assets'], report['assets'])
        self.assertEqual(report['assets'], {'approved': [keys[0], keys[2]],
                                            'same_work_in_list': [keys[1], keys[3]]})
        # A later run, and a list that starts with the refused row, stay refused.
        for again in (rows, rows[::-1]):
            counts = self.approve(catalog, *again)['counts']
            self.assertEqual(counts, {'already_approved': 2, 'same_work_in_list': 2})

    def test_refuses_to_run_without_the_reading_journal(self):
        state = empty()
        asset = add(state, 1)
        catalog = self.catalog(state)
        with patch('library.reading.configured', return_value=None), self.assertRaises(LibraryError):
            self.approve(catalog, row(asset, volume='1'), apply=False)

    def test_excludes_only_duplicates_of_a_confirmed_publication(self):
        state = empty()
        published, pending, by_path, by_selection, waiting, unnamed, chained, screened, dependent = [
            add(state, index) for index in range(1, 10)]
        foreign = add(state, 10, scope='BD_FrBe')
        state['assets'][published]['disposition'] = 'pending'
        state['assets'][by_path]['disposition'] = 'pending'
        state['assets'][by_selection]['reader_selection'] = {'duplicate_of': published}
        content_screen.exclude(state['assets'][screened])
        catalog = self.catalog(state)
        self.publish([(published, '', 'adult/Kept/Kept v01.cbz', False),
                      (pending, '', 'adult/Kept/Kept v02.cbz', True)])
        rows = (double(published, key(99)), double(pending, published),
                double(by_path, 'adult/Kept/Kept v01.cbz'), double(by_selection), double(waiting, pending),
                double(unnamed), double(chained, published), double(screened, published),
                double(dependent, chained), double(foreign, published))
        report = self.approve(catalog, *rows)
        self.assertEqual(report['assets'], {
            'already_published': [published, pending], 'excluded': [by_path, by_selection],
            'kept_copy_not_published': [waiting, dependent], 'kept_copy_missing': [unnamed],
            'kept_by_another_row': [chained], 'content_screen': [screened], 'not_adult_source': [foreign]})

        record = catalog.backend().get('assets', by_path, media=False)
        self.assertEqual((record['disposition'], record['disposition_reason']),
                         ('exclude', 'operator_duplicate'))
        self.assertEqual((record['operator_duplicate']['kept_asset'], record['operator_duplicate']['kept_target']),
                         (published, 'adult/kept/kept v01.cbz'))
        self.assertEqual(catalog.backend().get('assets', screened, media=False)['disposition_reason'],
                         content_screen.REASON)
        revision = catalog.revision
        self.assertEqual(self.approve(catalog, *rows)['assets']['already_excluded'], [by_path, by_selection])
        self.assertEqual(catalog.revision, revision)

    def test_an_excluded_duplicate_gets_no_work_until_restored(self):
        from library.evidence_stage import obligation
        from library.operator_names import restore_duplicate
        from library.stage_runtime import StageRuntime
        from library.work_items import WorkItems

        state = empty()
        published = add(state, 1)
        duplicate = add(state, 2, disposition='pending')
        catalog = self.catalog(state)
        self.publish([(published, '', 'adult/Kept/Kept v01.cbz', False)])
        business = BusinessStages(catalog, self.folder, self.folder, MagicMock())

        def stages():
            closure = catalog.working_set('identify', {'assets': [duplicate]}, media=False)
            return [item.stage for item in business.obligations(closure, duplicate, now=self.now)]

        self.assertEqual(stages(), ['evidence', 'metadata', 'copies'])
        self.approve(catalog, double(duplicate, published))
        self.assertEqual(stages(), [])
        with patch.dict('library.stage_model.METHODS', {'metadata': 'new', 'evidence': 'new', 'copies': 'new'}):
            self.assertEqual(stages(), [])

        # The same bytes arrive again from another message.
        current = catalog.read()
        again = empty()
        add(again, 3, digest=duplicate)
        (oid, origin), = again['origins'].items()
        current['origins'][oid] = origin
        current['assets'][duplicate]['origins'].append(oid)
        catalog.save(current, expected=current['revision'])
        self.assertEqual(stages(), [])
        record = catalog.backend().get('assets', duplicate, media=False)
        self.assertIsNone(obligation(record, duplicate, self.now))

        runtime = StageRuntime(self.folder, self.folder / 'downloads', self.folder / 'collector',
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        with patch.object(runtime.tasks, 'discover') as discover:
            runtime.discover_business(now=self.now)
        self.assertEqual({call.args[0].entity for call in discover.call_args_list}, {published})
        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        self.assertEqual(work.counts('metadata'), {})

        self.assertEqual(restore_duplicate(catalog, duplicate, apply_changes=False)['outcome'], 'restored')
        self.assertEqual(stages(), [])
        restore_duplicate(catalog, duplicate, apply_changes=True)
        record = catalog.backend().get('assets', duplicate, media=False)
        self.assertEqual(record['disposition'], 'pending')
        self.assertNotIn('disposition_reason', record)
        self.assertNotIn('operator_duplicate', record)
        self.assertEqual(stages(), ['evidence', 'metadata', 'copies'])
        with self.assertRaises(LibraryError):
            restore_duplicate(catalog, duplicate, apply_changes=True)

    def test_skips_each_unusable_asset_with_a_reason_and_reruns_without_writes(self):
        state = empty()
        good = add(state, 1)
        other_scope = add(state, 2, scope='BD_FrBe')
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
            'already_approved': [good], 'not_adult_source': [other_scope],
            'content_screen': [screened, approved_text], 'already_identified': [identified],
            'not_eligible': [deferred], 'in_progress': [claimed], 'unknown_asset': [key(99)],
            'approved': [second]})
        revision = catalog.revision
        self.assertNotIn('approved', self.approve(catalog, *rows)['counts'])
        self.assertEqual(catalog.revision, revision)

    def test_accepts_every_adult_source(self):
        state = empty()
        keys = [add(state, index, scope=scope) for index, scope in enumerate(ADULT_SCOPES, 1)]
        catalog = self.catalog(state)
        report = self.approve(catalog, *(row(asset, chapter=str(number)) for number, asset in enumerate(keys, 1)))
        self.assertEqual(report['assets'], {'approved': keys})
        for asset in keys:
            self.assertTrue(self.describe(catalog, asset).name.target().startswith('hentai/Sample Saga/'))

    def test_a_publication_during_the_run_stops_the_exclusion(self):
        from library import operator_names

        state = empty()
        kept, late = add(state, 1), add(state, 2)
        catalog = self.catalog(state)
        records = [(kept, '', 'adult/Kept/Kept v01.cbz', False)]
        self.publish(records)

        claimed = operator_names._claimed

        def then_publish(value, asset):
            result = claimed(value, asset)  # The receipt arrives after the last check outside the lock.
            self.publish([*records, (late, '', 'adult/Late/Late v01.cbz', False)])
            return result

        with patch.object(operator_names, '_claimed', side_effect=then_publish):
            report = self.approve(catalog, double(late, kept))
        self.assertEqual(report['assets'], {'already_published': [late]})
        self.assertNotIn('disposition_reason', catalog.backend().get('assets', late, media=False))

    def test_an_approval_sees_a_publication_during_the_run(self):
        from library.reading import series_key

        state = empty()
        first, second, reader = (add(state, index) for index in (1, 2, 3))
        catalog = self.catalog(state)
        save = catalog.save

        def then_publish(value, *, expected):
            save(value, expected=expected)
            self.publish([(reader, series_key('BD_X18', 'Sample Saga') + ':' + digest(normalized('2', 'number')),
                           'adult/Sample Saga/Sample Saga v02.cbz', False)])

        with patch.object(catalog, 'save', side_effect=then_publish):
            report = self.approve(catalog, row(first, volume='1'), row(second, volume='2'))
        self.assertEqual(report['assets'], {'approved': [first], 'work_already_published': [second]})

    def test_a_withdrawn_copy_is_not_published(self):
        from library.reading import PublicationWithdrawn

        self.catalog(empty())
        with self.assertRaises(PublicationWithdrawn):
            self.reading.publish(MagicMock(), None, eligible=lambda: False)
        self.assertEqual(self.reading.records(), {})

    def test_a_busy_asset_waits_for_a_later_run(self):
        from booksys_core.errors import LibraryLockBusy

        state = empty()
        busy, free = add(state, 1), add(state, 2)
        catalog = self.catalog(state)
        rows = (row(busy, volume='1'), row(free, volume='2'))
        save = catalog.save

        def contended(value, *, expected):
            if busy in value['assets']:
                raise LibraryLockBusy('Another library operation is active')
            save(value, expected=expected)

        with patch.object(catalog, 'save', side_effect=contended):
            self.assertEqual(self.approve(catalog, *rows)['assets'], {'in_progress': [busy], 'approved': [free]})
        self.assertEqual(self.approve(catalog, *rows)['assets'], {'approved': [busy], 'already_approved': [free]})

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
        add(other, 1, scope='BD_FrBe')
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

    def test_cli_applies_beside_discovery_and_another_open_copy(self):
        from contextlib import redirect_stdout
        import io
        import json
        import sys
        from library.cli import main
        from library.operational_state import CopyOperations
        from library.primitives import lock

        state = empty()
        asset, copying = add(state, 1), add(state, 2)
        catalog = self.catalog(state)
        path = approval(self.folder, row(asset, volume='1'), row(copying, volume='2'))
        arguments = ['cli', '--state', str(catalog.directory), 'approve-names', str(path), '--label', 'review', '--apply']

        def run():
            output = io.StringIO()
            with (patch.object(sys, 'argv', arguments), patch('library.launcher.verify_startup'),
                  patch.object(CopyOperations, 'has_nonterminal', lambda _, item=None: item in (None, copying)),
                  redirect_stdout(output)):
                return main(), json.loads(output.getvalue())

        cycle = catalog.directory / 'library-cycle.lock'
        with lock(cycle):  # An exclusive manual cycle still stops the command.
            self.assertEqual(run()[0], 2)
        with lock(cycle, shared=True):  # Discovery holds the shared lock.
            code, report = run()
        self.assertEqual((code, report['assets']), (0, {'approved': [asset], 'in_progress': [copying]}))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class ApprovalPublicationTests(unittest.TestCase):
    def test_chapter_and_one_shot_reach_the_reading_library(self):
        from library.admission import AdmissionPublisher
        from library.intake import receive_external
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
        for index in (1, 2, 3):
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
                              page_manifest=manifest, source_comicinfo_base64=comicinfo, assertions=[],
                              # Manual treatment must not stop an approved name.
                              work_result={'status': 'review', 'work': {}},
                              identification_failures={'count': 3, 'manual': 'three_failed_searches'}))
        catalog = create_catalog(self, base / 'state', state)
        state = catalog.read()
        state['assets'][assets[2]]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD_X18', 'series': 'Other Saga', 'number': '1'}}
        catalog.save(state, expected=state['revision'])
        rows = (row(assets[0], chapter='7', title='Night'), row(assets[1], series='', title='Alone'))
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        with patch('library.reading.configured', return_value=publisher):
            approve_names(catalog, approval(base, *rows), 'review', apply_changes=True)
        cutoff = datetime.now(timezone.utc)
        with patch('library.origins.ARCHIVE_ROOT', archive), patch('library.decode.WORK_ROOT', str(base / 'work')):
            for asset in assets[:2]:
                AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset)
            service = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(service.close)
            self.assertEqual([service.step(), service.step()], ['done', 'done'])
            # The third copy is admitted, then confirmed as a duplicate before any reading claim.
            AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(assets[2])
            with patch('library.reading.configured', return_value=publisher):
                report = approve_names(catalog, approval(base, *rows, double(assets[2], assets[0])),
                                       'review', apply_changes=True)
            self.assertEqual(report['assets']['excluded'], [assets[2]])
            fresh = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(fresh.close)
            self.assertEqual(fresh.step(), 'idle')

            # The same bytes arrive again through ordinary intake.
            channel, _ = SCOPES['BD_X18']
            content = (archive / 'BD_X18/3_file.cbz').read_bytes()
            (archive / 'BD_X18/4_file.cbz').write_bytes(content)
            oid, origin = receipt_origin({
                'peer': channel, 'topic': None, 'message': 4, 'path': 'BD_X18/4_file.cbz',
                'original_name': 'file.cbz', 'size': len(content), 'sha256': assets[2],
                'completion_proof': 'native', 'completion_ref': 'receipts/4.json'}, 'BD_X18')
            current = catalog.read()
            current['origins'][oid] = origin
            catalog.save(current, expected=current['revision'])
            successors = []
            with patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies'}):
                catalog.backend().commit(
                    (prepared := receive_external(catalog, oid, at=cutoff, successors=successors)).change,
                    expected_revision=prepared.revision, conflict=prepared.conflict)
            record = catalog.backend().get('assets', assets[2], media=False)
            self.assertIn(oid, record['origins'])
            self.assertEqual(record['disposition_reason'], 'operator_duplicate')
            self.assertEqual([item for item in successors if item.entity == assets[2]], [])

        expected = {'hentai/Sample Saga/Sample Saga c007 - Night.cbz': ('Sample Saga', 'Night'),
                    'adult/_oneshots/Alone.cbz': (None, 'Alone')}
        self.assertEqual(sorted(record['target'] for record in publisher.records().values()), sorted(expected))
        for target, (series, title) in expected.items():
            with zipfile.ZipFile(reading / target) as book:
                info = ElementTree.fromstring(book.read('ComicInfo.xml'))
            self.assertEqual((info.findtext('Series'), info.findtext('Title'), info.findtext('Number'),
                              info.findtext('Volume'), info.findtext('AgeRating')),
                             (series, title, None, None, 'Adults Only 18+'))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class OutOfScopeDuplicateTests(unittest.TestCase):
    """The BD_X18 copy was settled as a duplicate of a copy that reading never publishes."""

    def setUp(self):
        from library.admission import AdmissionPublisher
        from test_library_readers import image_bytes

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = base = Path(temporary.name)
        archive, originals, reception = base / 'archive', base / 'originals', base / 'reception'
        for folder in (archive / 'BD_X18', originals, reception, base / 'work'):
            folder.mkdir(parents=True)
        for target, value in (('library.origins.ARCHIVE_ROOT', archive), ('library.intake.EXTERNAL_ROOT', originals),
                              ('library.decode.WORK_ROOT', str(base / 'work'))):
            patched = patch(target, value)
            patched.start()
            self.addCleanup(patched.stop)
        manifest = [{'name': '001.png', 'size': len(image_bytes()),
                     'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
        work = {'family': 'BD', 'series': 'Old Saga', 'number': '2', 'title': 'Shared Night',
                'author': 'A. Writer'}
        state = empty()
        files = []
        for index, path in enumerate((originals / 'original.cbz', archive / 'BD_X18/1_file.cbz'), 1):
            with zipfile.ZipFile(path, 'w') as book:
                book.comment = str(index).encode()
                book.writestr('001.png', image_bytes())
            files.append((path, hashlib.sha256(path.read_bytes()).hexdigest()))
        (path, self.original), (copy, self.asset) = files
        stamp = path.stat()
        origin = {'source': 'external:original.cbz', 'path': 'original.cbz', 'pid': None, 'fid': None,
                  'sha256': self.original, 'size': stamp.st_size, 'mtime_ns': stamp.st_mtime_ns,
                  'availability': 'validated'}
        oid = digest({'external': 'original.cbz', 'size': stamp.st_size, 'mtime_ns': stamp.st_mtime_ns})
        state['origins'][oid] = origin
        state['assets'][self.original] = {
            'sha256': self.original, 'origins': [oid], 'size': stamp.st_size, 'format': 'cbz', 'pages': 1,
            'status': 'validated', 'page_manifest': manifest,
            'work_result': {'status': 'identified', 'work': work}}
        add(state, 1, digest=self.asset, size=copy.stat().st_size, page_manifest=manifest,
            work_result={'status': 'identified', 'work': work})
        self.catalog = create_catalog(self, base / 'state', state)
        self.publisher = reading_publisher(self, base)
        self.cutoff = datetime.now(timezone.utc)
        self.admit = AdmissionPublisher(self.catalog, reception, base / 'library', isolated=True)
        self.admit.publish_asset(self.original)
        # Seed the duplicate link left by earlier admissions.
        with patch('library.operator_names.never_read', return_value=False):
            self.admit.publish_asset(self.asset)
        self.assertEqual(self.record(self.asset)['reader_selection']['duplicate_of'], self.original)
        self.business = BusinessStages(self.catalog, reception, base / 'library', MagicMock())
        self.rows = [row(self.asset, series='Old Saga', volume='2', title='Shared Night', author='A. Writer')]

    def record(self, asset):
        return self.catalog.backend().get('assets', asset, media=False)

    def original_enters_the_reading_scope(self):
        """The kept copy also arrives through Telegram."""
        channel, _ = SCOPES['BD_X18']
        state = self.catalog.read()
        asset = state['assets'][self.original]
        oid, origin = receipt_origin({
            'peer': channel, 'topic': None, 'message': 9, 'path': 'BD_X18/9_file.cbz',
            'original_name': 'file.cbz', 'size': asset['size'], 'sha256': self.original,
            'completion_proof': 'native', 'completion_ref': 'receipts/9.json'}, 'BD_X18')
        state['origins'][oid] = {**origin, 'availability': 'validated', 'sha256': self.original}
        asset['origins'].append(oid)
        self.catalog.save(state, expected=state['revision'])

    def approve(self, apply=True):
        from library.operator_names import approve_names

        return approve_names(self.catalog, approval(self.base, *self.rows), 'review',
                             apply_changes=apply)['counts']

    def obligations(self, asset):
        closure = self.catalog.working_set('identify', {'assets': [asset]}, media=False)
        with patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'metadata,copies'}):
            return {item.stage: item for item in self.business.obligations(closure, asset,
                                                                          now=datetime.now(timezone.utc))}

    def test_approval_publishes_the_copy_and_leaves_the_original(self):
        from library.reading_continuous import ReadingContinuous

        original = self.record(self.original)
        files = sorted((path, path.read_bytes()) for path in (self.base / 'library').rglob('*') if path.is_file())
        self.assertEqual(self.approve(apply=False), {'approved': 1})
        self.assertEqual(self.approve(), {'approved': 1})
        proof = self.record(self.asset)['work_result']['operator_name']
        self.assertEqual(proof['replaced_selection']['duplicate_of'], self.original)

        copies = self.obligations(self.asset)['copies']
        self.admit.publish_asset(self.asset, expected_signature=copies.input_revision)
        record = self.record(self.asset)
        self.assertNotIn('reader_selection', record)
        self.assertEqual(record['admission']['status'], 'classified')
        service = ReadingContinuous(self.catalog, self.base / 'library', self.publisher, self.cutoff)
        self.addCleanup(service.close)
        # The queue also gives the original its ordinary check, outside the reading scope.
        self.assertEqual([service.step() for _ in range(3)], ['done', 'done', 'idle'])
        self.assertEqual([(item['asset'], item['target']) for item in self.publisher.records().values()],
                         [(self.asset, 'adult/Old Saga/Old Saga v02 - Shared Night.cbz')])

        # A second pass finds nothing to do, and no new duplicate link.
        self.assertEqual(self.obligations(self.asset), {})
        self.assertEqual(self.obligations(self.original), {})
        self.admit.publish_asset(self.asset)
        self.assertNotIn('reader_selection', self.record(self.asset))
        self.assertEqual(service.step(), 'idle')
        self.assertEqual(self.approve(), {'already_approved': 1})
        self.assertEqual(self.record(self.original), original)
        for path, content in files:
            if self.original in str(path):
                self.assertEqual(path.read_bytes(), content)

    def test_other_duplicates_keep_todays_outcomes(self):
        # A kept copy in the reading scope has only to wait its turn.
        self.original_enters_the_reading_scope()
        for apply in (False, True):
            self.assertEqual(self.approve(apply), {'kept_copy_pending': 1})
        self.publisher.private.mkdir(mode=0o700, exist_ok=True)
        set_publications(self.publisher, {f'{key(1)}:{key(1)}': {
            'asset': self.original, 'sha256': key(1), 'target': 'bd/Old Saga/Old Saga v02.cbz',
            'previous': '', 'pending': False}})
        self.assertEqual(self.approve(), {'already_identified': 1})
        self.assertNotIn('operator_name', self.record(self.asset)['work_result'])

    def test_a_published_original_keeps_the_duplicate_rules(self):
        self.approve()
        self.publisher.private.mkdir(mode=0o700, exist_ok=True)
        set_publications(self.publisher, {f'{key(1)}:{key(1)}': {
            'asset': self.original, 'sha256': key(1), 'target': 'bd/Old Saga/Old Saga v02.cbz',
            'previous': '', 'pending': False}})
        self.admit.publish_asset(self.asset)
        self.assertEqual(self.record(self.asset)['reader_selection']['duplicate_of'], self.original)

    def test_a_path_that_differs_from_the_list_is_never_used(self):
        from library.reading import candidate
        from library.work_items import WorkHeld

        moved = 'adult/Moved Saga/Moved Saga v02 - Shared Night.cbz'
        with patch('library.reading.ReadingPublisher.choose_target', return_value=moved):
            self.assertEqual(self.approve(), {'path_differs': 1})
        self.assertNotIn('operator_name', self.record(self.asset)['work_result'])

        # The series moves after the approval.
        self.approve()
        self.admit.publish_asset(self.asset)
        book = candidate(self.catalog, self.base / 'library', self.asset)
        with (patch('library.reading.ReadingPublisher.choose_target', return_value=moved),
              self.assertRaisesRegex(WorkHeld, 'approved path')):
            self.publisher.publish(book, None)
        self.assertEqual(self.publisher.records(), {})

    def test_two_in_scope_copies_still_follow_the_duplicate_rules(self):
        self.approve()
        self.original_enters_the_reading_scope()
        self.admit.publish_asset(self.asset)
        self.assertEqual(self.record(self.asset)['reader_selection']['duplicate_of'], self.original)


if __name__ == '__main__':
    unittest.main()

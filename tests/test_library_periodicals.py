from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from library.admission import AdmissionPublisher, projection, publication_comicinfo
from library.metadata import prepare_enrichment
from library.primitives import empty, validate
from postgres_fixture import create_store
from test_library_publish import setup_library


KEY = 'a' * 64


class Snapshot:
    def __init__(self, embedded):
        self.state = empty()
        self.state['assets'][KEY] = {
            'sha256': KEY, 'size': 1, 'format': 'cbz', 'origins': [], 'embedded': embedded,
            'overrides': {'series': 'Other series', 'number': '99'},
        }

    def result_set(self, *_, media=True):
        return deepcopy(self.state)


class NoProviders:
    def __getattr__(self, name):
        raise AssertionError(f'Unexpected provider access: {name}')


def adult_issue(label, embedded):
    store = Snapshot(embedded)
    store.state['assets'][KEY]['origins'] = ['adult']
    path = 'telegram-archive/BD_X18/' + label
    store.state['origins']['adult'] = {'sha256': KEY, 'path': path, 'source': 'external:' + path,
                                       'telegram': {'channel': 1235693416, 'topic': None, 'original_name': label}}
    return store


class PeriodicalTests(unittest.TestCase):
    def test_adult_periodical_respects_embedded_issue_and_special_marker(self):
        cases = (
            ("L'Immanquable - HS03 - Juillet 2021.cbz", {'Series': 'L’Immanquable Hors-série'}, 'periodical'),
            ("L'Immanquable - N_03 - Juillet 2021.cbz", {'Series': 'L’Immanquable Hors-série'}, 'review'),
            ('Penthouse BD - N_15 - Mars 1997.cbz', {'Number': '16'}, 'review'),
        )
        for label, embedded, status in cases:
            with self.subTest(label=label, embedded=embedded):
                store = adult_issue(label, embedded)

                state = prepare_enrichment(store, KEY, NoProviders(), [])

                self.assertEqual(state['assets'][KEY]['work_result']['status'], status)

    def test_explicit_album_reference_keeps_adult_periodical(self):
        label = 'Penthouse BD - N_15 - Mars 1997.cbz'
        store = adult_issue(label, {})

        state = prepare_enrichment(store, KEY, NoProviders(), [('openlibrary', 'OL123M')])

        result = state['assets'][KEY]['work_result']
        self.assertEqual(result['status'], 'periodical')
        self.assertEqual(result['work'], {'series': 'BD Penthouse Comix', 'number': '15'})

    @patch.dict('os.environ', {'BOOKSYS_SERIES_IDENTIFIED': '1'})
    @unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
    def test_adult_periodical_requires_one_file_title_and_issue(self):
        from unittest.mock import Mock

        from library.primitives import LibraryError
        from library.readers import sha256
        from library.reading import describe_asset, ReadingPublisher

        cases = (
            ('Penthouse BD - N_15 - Mars 1997@BD_fr.cbz', {}, '',
             'BD Penthouse Comix', '15', '1997-03'),
            ('110 - La poudre aux rêves (fr)(68)@BD_fr.cbr',
             {'series': 'La Poudre aux Rêves', 'volume_number': '110', 'confidence': .98},
             'ISBN 1579-931X', 'La Poudre aux Rêves', '110', ''),
            ('110 - La poudre aux rêves (fr)(68)@BD_fr.cbr',
             {'series': 'La Poudre aux Rêves', 'volume_number': '110', 'confidence': .98},
             '', 'La Poudre aux Rêves', '110', ''),
            ('110 - La poudre aux rêves (fr)(68)@BD_fr.cbr',
             {'series': 'La Poudre aux Rêves', 'title': 'BD Penthouse Comix',
              'volume_number': '110', 'confidence': .98}, '', '', '', ''),
            ('110 - La poudre aux rêves (fr)(68)@BD_fr.cbr',
             {'series': 'Another magazine', 'volume_number': '110', 'confidence': .98,
              'page_role': 'cover'}, '', '', '', ''),
            ('110 - La poudre aux rêves - BD Penthouse Comix.cbr', {}, '', '', '', ''),
            ('La poudre aux rêves - N110 - N109.cbr', {}, '', '', '', ''),
            ('109 - La poudre aux rêves (fr)(68)@BD_fr.cbr',
             {'series': 'La Poudre aux Rêves', 'volume_number': '110', 'confidence': .98},
             'ISBN 1579-931X', '', '', ''),
            ("L'Immanquable - HS03 - Juillet 2021.cbz", {}, '',
             'L’Immanquable Hors-série', '3', '2021-07'),
            ("L'Immanquable - N_03 - Juillet 2021.cbz", {}, '', '', '', ''),
        )
        for label, fields, printed, title, issue, month in cases:
            with self.subTest(label=label, fields=fields, printed=printed):
                store = Snapshot({})
                asset = store.state['assets'][KEY]
                asset['origins'] = ['adult']
                path = ('booksys/telegram/1235693416_1/' + label if label.startswith('Penthouse')
                        else 'telegram-archive/BD_X18/1_' + label)
                origin = {'sha256': KEY, 'path': path, 'source': 'external:' + path,
                          'telegram': {'channel': 1235693416, 'topic': None, 'message': 1, 'original_name': label}}
                store.state['origins']['adult'] = origin
                asset['printed'] = {'asset': KEY, 'status': 'ok', 'pages': [
                    {'page': 1, 'fields': fields, 'text': printed}]}
                state = prepare_enrichment(store, KEY, NoProviders(), [])
                asset = state['assets'][KEY]
                result = asset['work_result']
                if not title:
                    self.assertEqual(result['reason_code'], 'periodical_issue_uncertain')
                    continue
                self.assertEqual(result['work'], {'series': title, 'number': issue})
                catalog = Mock()
                catalog.backend.return_value.get_many.return_value = {'adult': origin}
                book = describe_asset(catalog, KEY, asset, allow_integrals=False, proofs={})
                name = book.naming()
                self.assertTrue(name.is_adult)
                self.assertEqual(name.month, month)
                self.assertTrue(name.target().startswith('periodicals/' + title + '/'))
                with TemporaryDirectory() as directory:
                    root = Path(directory)
                    reading = root / 'reading'
                    reading.mkdir(mode=0o755)
                    private_copy = root / 'original.cbz'
                    with ZipFile(private_copy, 'w') as archive:
                        archive.writestr('001.png', b'page')
                    book = replace(book, source=private_copy, sha256=sha256(private_copy))
                    create_store(self, root, empty())
                    publisher = ReadingPublisher(reading, root, check_mount=lambda: None)
                    self.assertEqual(publisher.publish(book, name.target()), 'published')
                    self.assertEqual(publisher.publish(book, name.target()), 'already_published')
                    with self.assertRaisesRegex(LibraryError, 'different asset'):
                        publisher.publish(replace(book, asset='b' * 64), None)
                    self.assertEqual(len(publisher.records()), 1)
                    with ZipFile(reading / name.target()) as archive:
                        xml = ElementTree.fromstring(archive.read('ComicInfo.xml'))
                    self.assertEqual(xml.findtext('AgeRating'), 'Adults Only 18+')

    def test_explicit_adult_extract_stays_private_when_the_magazine_is_known(self):
        store = adult_issue('110 - La poudre aux rêves - Extrait.cbz', {})
        store.state['assets'][KEY]['pages'] = 8
        state = prepare_enrichment(store, KEY, NoProviders(), [])
        self.assertEqual(state['assets'][KEY]['work_result']['status'], 'private')
        self.assertEqual(state['assets'][KEY]['work_result']['reason_code'], 'extract')

    def test_periodical_uses_file_fields_and_separate_publication(self):
        store = Snapshot({'Series': 'Fluide Glacial', 'Number': '006', 'Title': 'An album'})
        state = prepare_enrichment(store, KEY, NoProviders(), [])
        asset = state['assets'][KEY]
        result = asset['work_result']
        self.assertEqual(result['status'], 'periodical')
        self.assertEqual(result['work'], {'series': 'Fluide Glacial', 'number': '6'})
        self.assertEqual({claim['field'] for claim in result['provenance']}, {'series', 'number'})
        desired = projection(state, KEY)
        self.assertEqual(desired['status'], 'periodical')
        self.assertTrue(desired['target'].startswith('Périodiques/Fluide Glacial/6/'))
        comicinfo = ElementTree.fromstring(publication_comicinfo(asset, desired, KEY))
        self.assertEqual([(field.tag, field.text) for field in comicinfo], [('Series', 'Fluide Glacial'), ('Number', '6')])
        asset['admission'] = {'status': desired['status'], 'target': desired['target'],
                              'signature': desired['signature'], 'operation': 'b' * 32,
                              'manifest': {'book.cbz': 'c' * 64, 'fiche.md': 'd' * 64}}
        validate(state)

    def test_missing_or_conflicting_issue_stays_in_review_without_using_album_candidates(self):
        for embedded in ({'Series': 'Fillette'}, {'Series': 'Fillette', 'Number': '3'}):
            with self.subTest(embedded=embedded):
                store = Snapshot(embedded)
                if 'Number' in embedded:
                    asset = store.state['assets'][KEY]
                    asset['origins'] = ['file']
                    store.state['origins']['file'] = {'sha256': KEY, 'path': 'Fillette - T04.cbz', 'source': 'external:x'}
                result = prepare_enrichment(store, KEY, NoProviders(), [])['assets'][KEY]['work_result']
                self.assertEqual(result['status'], 'review')
                self.assertEqual(result['work'], {})

    def test_a_title_removed_from_the_list_returns_to_normal_metadata(self):
        from library.periodicals import PERIODICAL_TITLES
        from library.automatic import evidence_version

        store = Snapshot({'Series': 'Nouveau Tintin', 'Number': '14'})
        before = prepare_enrichment(store, KEY, NoProviders(), [])
        asset = before['assets'][KEY]
        self.assertEqual(asset['work_result']['status'], 'periodical')
        old_version = evidence_version(asset)
        class NoReference:
            bdnex = None
            events = []
            def get(self, _):
                return {'status': 'unavailable'}

        store.state = before
        with patch.dict(PERIODICAL_TITLES, {'fillette': 'Fillette'}, clear=True):
            self.assertNotEqual(evidence_version(asset), old_version)
            after = prepare_enrichment(store, KEY, NoReference(), [])
        self.assertEqual(after['assets'][KEY]['work_result']['status'], 'no_match')
        self.assertEqual(projection(after, KEY)['status'], 'holding')

    def test_persisted_periodical_copy_can_be_read_and_reconciled(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            catalog, reception, _, key = setup_library(root, self)
            state = catalog.read()
            state['assets'][key]['embedded'] = {'Series': 'Fillette', 'Number': '12', 'Title': 'Ignored'}
            catalog.save(state, expected=state['revision'])
            result = prepare_enrichment(catalog, key, NoProviders(), [])
            catalog.save(result, expected=result['revision'])
            publisher = AdmissionPublisher(catalog, reception, root / 'library', isolated=True)
            operation = publisher.publish_asset(key)
            target = publisher.root / operation['target']
            self.assertEqual(target.relative_to(publisher.root).parts[:3], ('Périodiques', 'Fillette', '12'))
            self.assertEqual(catalog.read()['assets'][key]['admission']['status'], 'periodical')
            self.assertEqual(publisher.reconcile(asset=key)[0]['phase'], 'committed')
            with ZipFile(target / 'book.cbz') as archive:
                xml = ElementTree.fromstring(archive.read('ComicInfo.xml'))
                self.assertEqual([(field.tag, field.text) for field in xml], [('Series', 'Fillette'), ('Number', '12')])

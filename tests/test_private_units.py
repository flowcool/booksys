from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import Mock

from library.admission import projection
from library.automatic import evidence_version
from library.business_stages import BusinessStages
from library.metadata import prepare_enrichment, Providers
from library.presentation import reader_publication
from library.primitives import empty
from library.stage_model import METHODS
from postgres_fixture import create_store


KEY = 'a' * 64


def snapshot(label, *, pages=22, web=None, adult=True):
    path = 'telegram-archive/BD_X18/1_' + label
    origin = {'sha256': KEY, 'path': path, 'source': 'external:' + path, 'availability': 'validated',
              'telegram': {'channel': 1235693416 if adult else 1219883119, 'topic': None, 'original_name': label}}
    asset = {'sha256': KEY, 'status': 'validated', 'pages': pages, 'origins': ['origin'],
             'embedded': {'Web': web} if web else {}}
    return {'assets': {KEY: asset}, 'origins': {'origin': origin}}


class PrivateUnitsTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
    def test_confirmed_adult_series_and_chapter_publish_without_earlier_chapters(self):
        from base64 import b64encode
        from dataclasses import replace
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from xml.etree import ElementTree
        from zipfile import ZipFile

        from library.admission import publication_comicinfo
        from library.reading import ReadingPublisher, describe_asset
        from library.readers import sha256
        from library.work_items import WorkHeld

        state = snapshot('Example Series - Chapitre 7.cbz')
        asset = state['assets'][KEY]
        asset['printed'] = {'asset': KEY, 'status': 'ok', 'pages': [
            {'page': 1, 'fields': {'series': 'Example Series', 'page_role': 'title page', 'confidence': .98}},
        ]}
        asset['source_comicinfo_base64'] = b64encode(b'<ComicInfo><Genre>Fantasy</Genre></ComicInfo>').decode()
        store, providers = Mock(), Mock(spec=Providers)
        for label, series in (
                ('Example Series - Chapitre 7.cbz', 'Other Series'),
                ('Example Series - Chapitre 7.5.cbz', 'Example Series'),
                ('Example Series - Chapitre 7, 8.cbz', 'Example Series')):
            with self.subTest(label=label, series=series):
                conflicting = deepcopy(state)
                conflicting['origins']['origin']['telegram']['original_name'] = label
                conflicting['assets'][KEY]['printed']['pages'][0]['fields']['series'] = series
                store.result_set.return_value = conflicting
                prepare_enrichment(store, KEY, providers, [])
                self.assertEqual(projection(conflicting, KEY)['status'], 'holding')

        store.result_set.return_value = state
        prepare_enrichment(store, KEY, providers, [])
        self.assertEqual(asset['work_result']['status'], 'series_identified')
        admission = projection(state, KEY)
        self.assertEqual(admission['status'], 'classified')
        book = describe_asset(store, KEY, asset, allow_integrals=False, proofs={})
        target = 'adult/Example Series/Example Series c007.cbz'
        self.assertEqual(book.naming().target(), target)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.cbz'
            with ZipFile(source, 'w') as archive:
                archive.writestr('001.png', b'page')
                archive.writestr('ComicInfo.xml', publication_comicinfo(asset, admission, KEY))
            original_hash = sha256(source)
            reading = root / 'reading'
            reading.mkdir(mode=0o755)
            create_store(self, root, empty())
            publisher = ReadingPublisher(reading, root, check_mount=lambda: None)
            book = replace(book, source=source, sha256=original_hash)
            self.assertEqual(publisher.publish(book, target), 'published')
            with ZipFile(reading / target) as archive:
                xml = ElementTree.fromstring(archive.read('ComicInfo.xml'))
                self.assertEqual(xml.findtext('Series'), 'Example Series')
                self.assertEqual(xml.findtext('Number'), '7')
                self.assertEqual(xml.findtext('AgeRating'), 'Adults Only 18+')
                self.assertEqual(xml.findtext('Genre'), 'Fantasy')
                self.assertEqual(archive.read('001.png'), b'page')
            self.assertEqual(sha256(source), original_hash)
            self.assertEqual(publisher.publish(book, target), 'already_published')
            album_asset = {'work_result': {'status': 'identified', 'work': {
                'family': 'BD_X18', 'series': 'Example Series', 'number': '7'}}}
            album = describe_asset(store, 'c' * 64, album_asset, allow_integrals=False, proofs={})
            album = replace(album, source=source, sha256=original_hash)
            self.assertEqual(publisher.publish(album, 'adult/Example Series/Example Series v07.cbz'), 'published')
            with self.assertRaises(WorkHeld):
                publisher.publish(replace(book, asset='b' * 64), target)

    def test_bare_chapter_label_requires_embedded_number_and_printed_series(self):
        state = snapshot('Chapitre 3.cbz')
        asset = state['assets'][KEY]
        asset['embedded'] = {'Series': 'Example Series', 'Number': '03', 'Title': 'Chapitre 3'}
        asset['printed'] = {'asset': KEY, 'status': 'ok', 'pages': [
            {'page': 1, 'fields': {'series': 'Example Series', 'page_role': 'title page', 'confidence': .90}},
        ]}
        store, providers = Mock(), Mock(spec=Providers)
        for field, value in (('Series', 'Other Series'), ('Number', '4'), ('Number', ''),
                             ('Title', 'Chapitre 4'), ('Title', 'Album complet')):
            with self.subTest(field=field, value=value):
                conflicting = deepcopy(state)
                conflicting['assets'][KEY]['embedded'][field] = value
                store.result_set.return_value = conflicting
                prepare_enrichment(store, KEY, providers, [])
                self.assertEqual(projection(conflicting, KEY)['status'], 'holding')

        for field, value in (('title', 'Other title'), ('volume_number', '3')):
            with self.subTest(field=field, value=value):
                conflicting = deepcopy(state)
                conflicting['assets'][KEY]['printed']['pages'][0]['fields'][field] = value
                store.result_set.return_value = conflicting
                prepare_enrichment(store, KEY, providers, [])
                self.assertEqual(projection(conflicting, KEY)['status'], 'holding')

        no_print = deepcopy(state)
        no_print['assets'][KEY].pop('printed')
        store.result_set.return_value = no_print
        prepare_enrichment(store, KEY, providers, [])
        self.assertEqual(projection(no_print, KEY)['status'], 'holding')

        store.result_set.return_value = state
        prepare_enrichment(store, KEY, providers, [])
        self.assertEqual(asset['work_result']['status'], 'series_identified')
        self.assertEqual(projection(state, KEY)['fields']['number'], '3')

    def test_later_exact_album_reopens_a_private_chapter(self):
        album = 'https://www.bedetheque.com/BD-Example-9.html'
        state = snapshot('A story - Chapitre 3.cbz', pages=48, web=album)
        store, providers, tasks = Mock(), Mock(spec=Providers), Mock()
        store.result_set.return_value = state
        store.backend.return_value.discovery_set.return_value = state
        providers.bdnex = None
        providers.events = []
        providers.get.return_value = {'status': 'no_match'}
        providers.cached_page.return_value = {'status': 'no_match'}
        stage = BusinessStages(store, Mock(), Mock(), providers)
        when = datetime(2026, 12, 5, tzinfo=timezone.utc)

        prepare_enrichment(store, KEY, providers, [])
        asset = state['assets'][KEY]
        self.assertEqual(asset['work_result']['status'], 'private')
        asset['stage_metadata'] = {'method': METHODS['metadata'], 'evidence': evidence_version(asset),
                                   'next_at': (when + timedelta(days=7)).isoformat()}

        def metadata():
            tasks.reset_mock()
            stage.discover(tasks, now=when, keys=[KEY])
            return [call.args[0] for call in tasks.discover.call_args_list if call.args[0].stage == 'metadata']

        self.assertEqual(metadata(), [])
        providers.cached_page.side_effect = lambda url: (
            {'status': 'ok', 'body': ('<link rel="canonical" href="' + album + '"><dl class="bdt-sheet">'
                                     '<dt>Identifiant</dt><dd>9</dd><dt>Planches</dt><dd>80</dd></dl>')}
            if url == album else {'status': 'no_match'})
        self.assertEqual([item.due_at for item in metadata()], [when])

        prepare_enrichment(store, KEY, providers, [])
        self.assertNotEqual(asset['work_result']['status'], 'private')

    def test_isbn_replay_is_immediately_due_once_without_an_album_reference(self):
        state = snapshot('Original label.cbz', adult=False)
        asset = state['assets'][KEY]
        when = datetime(2026, 12, 5, tzinfo=timezone.utc)
        asset.update(admission={'status': 'holding'}, work_result={'status': 'review'},
                     printed={'status': 'ok', 'asset': KEY, 'pages': [{'text': 'ISBN 9782800159454'}]})
        asset['stage_metadata'] = {'method': 'metadata-step-v15-series-origin', 'evaluation': 'previous',
                                   'evidence': evidence_version(asset), 'outcome': 'done',
                                   'next_at': (when + timedelta(days=7)).isoformat()}
        asset['identification_failures'] = {'count': 1}

        def metadata():
            return [item for item in BusinessStages.obligations(state, KEY, now=when) if item.stage == 'metadata']

        replay, = metadata()
        self.assertEqual(replay.due_at, when)
        self.assertEqual(replay.method, METHODS['metadata'])
        self.assertTrue(replay.input_revision.startswith('identification-replay:'))
        asset['work_result']['candidates'] = [{'url': 'https://www.bedetheque.com/album/index/i/1'}]
        self.assertEqual(metadata(), [])
        asset['work_result'].pop('candidates')
        asset['stage_metadata'].update(method=replay.method, evaluation=replay.input_revision)
        self.assertEqual(metadata(), [])

    def test_accented_episode_in_opening_text_uses_one_metadata_replay(self):
        state = snapshot('A story.cbz')
        asset = state['assets'][KEY]
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        asset.update(work_result={'status': 'review'}, printed={'asset': KEY, 'status': 'ok', 'pages': [
            {'page': 1, 'fields': {'title': 'E\u0301pisode 14', 'page_role': 'title page', 'confidence': .98}},
        ]})
        asset['stage_metadata'] = {'method': 'metadata-step-v16-identification-fallbacks',
                                   'evidence': evidence_version(asset),
                                   'next_at': (now + timedelta(days=7)).isoformat()}
        replay, = [item for item in BusinessStages.obligations(state, KEY, now=now) if item.stage == 'metadata']
        self.assertEqual(replay.due_at, now)
        store, providers = Mock(), Mock(spec=Providers)
        store.result_set.return_value = state
        prepare_enrichment(store, KEY, providers, [])
        self.assertEqual(asset['work_result']['reason_code'], 'chapter')
        self.assertEqual(asset['work_result']['private_evidence']['markers'][0]['number'], '14')
        self.assertEqual(projection(state, KEY)['status'], 'holding')
        self.assertNotIn('metadata', [item.stage for item in BusinessStages.obligations(state, KEY, now=now)])

    def test_explicit_chapter_stays_private_and_only_new_evidence_reopens_it(self):
        state = snapshot('A story - Chapitre 3.cbz')
        store, providers = Mock(), Mock(spec=Providers)
        store.result_set.return_value = state
        when = datetime(2026, 12, 5, tzinfo=timezone.utc)

        prepare_enrichment(store, KEY, providers, [])
        asset = state['assets'][KEY]
        self.assertEqual(asset['work_result']['status'], 'private')
        self.assertEqual(asset['work_result']['reason_code'], 'chapter')
        self.assertEqual(projection(state, KEY)['status'], 'holding')
        self.assertEqual(reader_publication(asset)[0], 'Privé')
        self.assertEqual(providers.mock_calls, [])

        asset['stage_metadata'] = {'method': METHODS['metadata'], 'evidence': evidence_version(asset),
                                   'next_at': (when + timedelta(days=7)).isoformat()}
        later = when + timedelta(days=21)
        self.assertNotIn('metadata', [item.stage for item in BusinessStages.obligations(state, KEY, now=later)])
        updated = deepcopy(state)
        updated['origins']['origin']['telegram']['original_name'] = 'A story - Intégrale.cbz'
        self.assertIn('metadata', [item.stage for item in BusinessStages.obligations(updated, KEY, now=later)])
        providers.bdnex = None
        providers.get.return_value = {'status': 'unavailable'}
        providers.events = []
        store.result_set.return_value = updated
        prepare_enrichment(store, KEY, providers, [])
        self.assertNotEqual(updated['assets'][KEY]['work_result']['status'], 'private')

    def test_short_file_needs_its_own_canonical_album_pagination(self):
        album = 'https://www.bedetheque.com/BD-Example-9.html'
        good = ('<link rel="canonical" href="' + album + '"><dl class="bdt-sheet">'
                '<dt>Identifiant</dt><dd>9</dd><dt>Planches</dt><dd>80</dd></dl>')
        unrelated = good.replace('<dd>9</dd>', '<dd>8</dd>')
        for pages, body, expected_extract in ((15, good, True), (48, good, False), (15, unrelated, False)):
            with self.subTest(pages=pages, body=body):
                state = snapshot('Unresolved.cbz', pages=pages, web=album)
                store, providers = Mock(), Mock(spec=Providers)
                store.result_set.return_value = state
                providers.bdnex = None
                providers.events = []
                providers.cached_page.side_effect = lambda url: (
                    {'status': 'ok', 'body': body} if url == album
                    else {'status': 'unavailable'})
                providers.get.return_value = {'status': 'unavailable'}
                prepare_enrichment(store, KEY, providers, [])
                result = state['assets'][KEY]['work_result']
                self.assertEqual(result.get('reason_code') == 'extract', expected_extract)
                if expected_extract:
                    self.assertEqual(result['private_evidence']['album']['pages'], 80)

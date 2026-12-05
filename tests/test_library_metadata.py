import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
import yaml

from postgres_fixture import create_store
from library.asset_evidence import file_years
from library.primitives import empty

from library.metadata import enrich, prepare_enrichment, Providers
from library.operational_state import ProviderCache


EMBEDDED = {'ISBN': '9781569319017', 'Title': 'One Piece, Vol. 1', 'Writer': 'Eiichiro Oda',
            'Number': '1', 'LanguageISO': 'en', 'Publisher': 'SHONEN JUMP'}
CANDIDATE = {'isbn': '9781569319017', 'title': 'One Piece, Vol. 1', 'author': 'Eiichiro Oda',
             'number': '1', 'language': 'en', 'publisher': 'SHONEN JUMP', 'date': '2003',
             'revision': '1 edition', 'work_ref': '/works/OL8215661W',
             'edition_ref': '/books/OL8692999M', 'source': 'openlibrary', 'upstream': 'openlibrary',
             'url': 'https://openlibrary.org/books/OL8692999M'}




class ProviderTests(unittest.TestCase):
    def test_discovery_cleans_release_labels_without_changing_asset_evidence(self) -> None:
        key = 'a' * 64
        cases = (
            ('016 - Kiss Comix (fr)(68)@BD_fr', 'Kiss Comix', '', '016', ['Kiss Comix']),
            ('Georges_Pichard_Les_sorcières_de_Thessalie_French@BD_fr',
             'Georges Pichard Les sorcières de Thessalie', '', '', ['Georges Pichard Les sorcières de Thessalie']),
            ('[Seto Yuuki] Allargando Ch. 1-4 [French] [HHH]@BD_fr',
             'Allargando Ch. 1-4', 'Seto Yuuki', '', ['Allargando Ch. 1-4']),
            ('Selen_BDX_29_Fernando_Caretta_Sur_le_bout_de_la_langue',
             'Selen BDX 29 Fernando Caretta Sur le bout de la langue', '', '', ['Selen BDX']),
            ("Lorna - T03 - L'arche - [AZPIRI]", 'Lorna', 'AZPIRI', '03', ['Lorna', "L'arche"]),
            ('Les Étoiles (Jane Writer) {Team} full (2024)', 'Les Étoiles', 'Jane Writer', '', ['Les Étoiles']),
            ('Les Étoiles (INTÉGRALE) [Traduction IA]', 'Les Étoiles (INTÉGRALE)', '', '',
             ['Les Étoiles (INTÉGRALE)']),
            ('Les Étoiles (Édition 2024) vf', 'Les Étoiles (Édition 2024)', '', '',
             ['Les Étoiles (Édition 2024)']),
        )
        for label, title, author, number, queries in cases:
            with self.subTest(label=label), patch.dict('os.environ', {'BOOKSYS_SERIES_IDENTIFIED': '1'}):
                asset = {'sha256': key, 'origins': ['o'], 'captured_hints': {'caption': {'title': label}},
                         'printed': {'status': 'ok', 'asset': key, 'pages': [
                             {'page': 1, 'fields': {'confidence': .9}}]}}
                store = Mock()
                store.result_set.return_value = {'assets': {key: asset}, 'origins': {'o': {
                    'sha256': key, 'path': label + '.cbz', 'source': 'fixture'}}}
                providers = Mock(spec=Providers)
                providers.get.return_value = {'status': 'unavailable'}
                providers.discover.return_value = {'status': 'unavailable'}
                providers.resolve_discovery.return_value = []

                result = prepare_enrichment(store, key, providers, [])['assets'][key]['work_result']

                providers.discover.assert_called_once_with(title, author=author, number=number)
                self.assertEqual(list(dict.fromkeys(attempt['query'] for attempt in result['attempts'])), queries)
                self.assertEqual(list(result['evidence']['series_queries']), queries)
                self.assertEqual(result['evidence']['labels'], [label])
                self.assertEqual(file_years(result['evidence']), {'2024'} if '(2024)' in label else set())
                self.assertEqual(result['work'], {})

    def test_printed_isbn_requires_one_cached_album_with_its_own_isbn(self) -> None:
        code = '9782800159454'
        key = 'a' * 64
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/BD-Example-2.html'
        own = ('<h1><a>Les Étoiles</a></h1><meta itemprop="name" content="Le départ">'
               '<meta itemprop="genre" content="Franco-Belge">'
               '<input id="EAN" value="978-2-8001-5945-4">')
        related = ('<input id="EAN" value="9782800140964"><dl class="bdt-sheet--compact">'
                   '<dt>Identifiant</dt><dd>1</dd><dt>EAN/ISBN</dt><dd>9782800159454</dd></dl>')
        policy = 'https://www.bedetheque.com/robots.txt'

        def fetch(url: str) -> tuple[int, str]:
            self.assertTrue(url.startswith(('https://catalogue.bnf.fr/', 'https://openlibrary.org/')), url)
            return 404, ''

        for pages, filename, attempt, status in (
                ({first: own}, None, 'ok', 'identified'),
                ({first: own, second: related}, None, 'ok', 'identified'),
                ({first: own, second: own}, None, 'ambiguous', 'review'),
                ({second: related}, None, 'no_match', 'review'),
                ({}, None, 'no_match', 'review'),
                ({first: own}, 'Étoiles - T01.cbz', 'ok', 'identified'),
                ({first: own}, 'Autre série - T01.cbz', 'ok', 'review')):
            with self.subTest(pages=list(pages), filename=filename, attempt=attempt, status=status):
                cache = Mock()
                cache.bedetheque_album_urls.return_value = set(pages) | {
                    'https://www.bedetheque.com/BD-Missing-3.html'}
                responses = {url: {'status': 'ok', 'body': body, 'expires': 0,
                                   'retrieved_at': '2026-12-01T00:00:00+00:00'}
                             for url, body in pages.items()}
                responses[policy] = {'status': 'unavailable', 'expires': float('inf')}
                cache.get.side_effect = responses.get
                with patch('library.operational_state.ProviderCache', return_value=cache), \
                     patch('booksys_core.network_admission.configured_budget', return_value=None), \
                     patch('library.bdnex.configured_client', return_value=None):
                    providers = Providers(Path('cache'), fetch=fetch, binary_fetch=self.fail, interval=0)
                asset: dict[str, Any] = {
                    'sha256': key, 'origins': ['o'] if filename else [],
                    'printed': {'status': 'ok', 'asset': key, 'pages': [{'text': 'ISBN ' + code}]},
                }
                store = Mock()
                store.result_set.return_value = {'assets': {key: asset}, 'origins': {
                    'o': {'sha256': key, 'path': filename, 'source': 'fixture'}}}
                result = prepare_enrichment(store, key, providers, [])['assets'][key]['work_result']
                self.assertEqual(result['status'], status)
                recorded = [item for item in asset['source_attempts'] if item.get('source') == 'bedetheque']
                self.assertEqual([(item['isbn'], item['status']) for item in recorded], [(code, attempt)])
                self.assertEqual([item['url'] for item in result['candidates']], [first] if attempt == 'ok' else [])
                if status == 'identified':
                    self.assertEqual(result['work']['title'], 'Le départ')
                    self.assertEqual(result['identification_method'], 'printed-isbn-bedetheque-v1')
                    self.assertEqual(result['evidence']['printed_isbn_bedetheque'], {
                        'method': 'printed-isbn-bedetheque-v1', 'isbn': code, 'url': first, 'edition_ref': '1'})
                elif attempt == 'ok':
                    self.assertEqual(result['reason'], 'Printed ISBN album contradicts asset labels')

    def test_cached_isbn_index_normalizes_and_refreshes_album_urls(self) -> None:
        code = '9782800159454'
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/BD-Example-2.html'
        record = {'status': 'ok', 'body': code}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            cache.retain(first, {**record, 'body': '<input id="EAN" value="978-2-8001-5945-4">'})
            cache.retain('https://www.bedetheque.com/serie-42.html', record)
            ProviderCache(directory, 'other').retain(second, record)
            with patch('library.operational_state.monotonic', return_value=0) as clock:
                self.assertEqual(cache.bedetheque_album_urls(code), {first})
                cache.retain(second, {**record, 'body': f'{code} {code} 9782800159455'})
                clock.return_value = 86399
                self.assertEqual(cache.bedetheque_album_urls(code), {first})
                clock.return_value = 86401
                self.assertEqual(cache.bedetheque_album_urls(code), {first, second})
                self.assertEqual(cache.bedetheque_album_urls('9782800159455'), set())

    def test_malformed_edition_does_not_hide_later_discovery_candidates(self):
        import json
        def fetch(url):
            if '/books/OL1M.json' in url:
                return 200, json.dumps({'type': None, 'authors': [None]})
            if '/books/OL2M.json' in url:
                return 200, json.dumps({'type': {'key': '/type/edition'}, 'key': '/books/OL2M',
                                       'title': 'Album', 'authors': [None]})
            if '/books/OL3M.json' in url:
                return 200, json.dumps({'type': {'key': '/type/edition'}, 'key': '/books/OL3M', 'title': 'Album'})
            self.fail(url)
        with tempfile.TemporaryDirectory() as folder:
            create_store(self, Path(folder), empty())
            providers = Providers(Path(folder)/"cache", fetch=fetch, interval=0)
            results = providers.resolve_discovery({'candidates': [
                {'edition_key': ['OL1M']}, {'edition_key': ['OL2M']}, {'edition_key': ['OL3M']}]})
            self.assertEqual([item['status'] for item in results], ['unavailable', 'unavailable', 'ok'])

    def test_cache_request_budget_and_source_failures(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return 429, 'rate limit'
        with tempfile.TemporaryDirectory() as folder:
            create_store(self, Path(folder), empty())
            providers = Providers(Path(folder)/"cache", fetch=fetch, interval=0, budget=1)
            first = providers.discover('Album')
            self.assertEqual(first['status'], 'unavailable')
            self.assertNotIn('public', first)
            self.assertEqual(providers.discover('Album')['status'], 'unavailable')
            self.assertEqual(len(calls), 1)
            self.assertEqual(providers.discover('Other')['status'], 'unavailable')
            self.assertEqual(len(calls), 1)

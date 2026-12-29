import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
import yaml

from postgres_fixture import create_store
from library.asset_evidence import file_years
from library.primitives import digest, empty

from library.metadata import enrich, prepare_enrichment, Providers
from library.operational_state import ProviderCache
from library.postgres import DeadlineConnection


EMBEDDED = {'ISBN': '9781569319017', 'Title': 'One Piece, Vol. 1', 'Writer': 'Eiichiro Oda',
            'Number': '1', 'LanguageISO': 'en', 'Publisher': 'SHONEN JUMP'}
CANDIDATE = {'isbn': '9781569319017', 'title': 'One Piece, Vol. 1', 'author': 'Eiichiro Oda',
             'number': '1', 'language': 'en', 'publisher': 'SHONEN JUMP', 'date': '2003',
             'revision': '1 edition', 'work_ref': '/works/OL8215661W',
             'edition_ref': '/books/OL8692999M', 'source': 'openlibrary', 'upstream': 'openlibrary',
             'url': 'https://openlibrary.org/books/OL8692999M'}




class ProviderTests(unittest.TestCase):
    def test_mistral_label_hint_requires_key_and_catalog_directory(self) -> None:
        key = 'a' * 64
        for has_directory, api_key in ((False, 'fixture'), (True, '')):
            with self.subTest(has_directory=has_directory), tempfile.TemporaryDirectory() as folder:
                asset = {'sha256': key, 'origins': ['o'], 'label_hint': {
                    'method': 'label-hint-mistral-v1', 'labels_digest': digest(['Unrelated']),
                    'fields': {'series': 'Example', 'number': '7'},
                }}
                state = {'assets': {key: asset}, 'origins': {'o': {
                    'sha256': key, 'path': 'Unrelated.cbz', 'source': 'fixture'}}}
                store = Mock()
                store.result_set.return_value = state
                if has_directory:
                    store.directory = Path(folder)
                providers = Mock(spec=Providers)
                with (patch('library.file_evidence.configured_key', return_value=api_key),
                      patch('library.file_evidence.request') as request):
                    result = prepare_enrichment(store, key, providers, [])['assets'][key]['work_result']
                request.assert_not_called()
                providers.get.assert_not_called()
                self.assertEqual(result['attempts'], [])

    @patch.dict('os.environ', {'BOOKSYS_SERIES_IDENTIFIED': '1'})
    def test_mistral_label_hint_only_adds_discovery_for_unresolved_assets(self) -> None:
        key = 'a' * 64
        base = 'https://www.bedetheque.com'
        series_url = base + '/serie-1-Example.html'
        album_url = base + '/BD-Example-Tome-7-Departure-2.html'
        fields = {'series': 'Example', 'number': '7', 'title': 'Departure',
                  'author': 'Jane Writer', 'content_type': 'album'}
        pages = {
            base + '/robots.txt': 'User-agent: *',
            base + '/bandes_dessinees_U.html': f'<a href="{series_url}">Unrelated</a>',
            base + '/bandes_dessinees_E.html': f'<a href="{series_url}">Example</a>',
            series_url: f'<ul class="bdt-box-albums-liste"><li><a href="{album_url}">Departure</a></li></ul>',
        }

        def page(url: str) -> dict[str, str]:
            return {'status': 'ok', 'body': pages[url]}

        for case in ('valid', 'no_hint', 'extra_key', 'invalid', 'truncated', 'rate_limited', 'recovered',
                     'identified', 'series_identified'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                body: dict[str, str | None] = {**fields, 'extra': 'untrusted'} if case == 'extra_key' else dict(fields)
                if case == 'no_hint':
                    body = {**dict.fromkeys(fields), 'content_type': 'unknown'}
                content = '{' if case == 'invalid' else json.dumps(body)
                finish = 'length' if case == 'truncated' else 'stop'
                http_status = 429 if case == 'rate_limited' else 200
                reply = {'choices': [{'finish_reason': finish, 'message': {'content': content}}],
                         'usage': {'total_tokens': 123}}
                status = case if case.endswith('identified') else 'review'
                printed = {'status': 'ok', 'asset': key, 'pages': [{'text': ''}]}
                asset: dict[str, Any] = {'sha256': key, 'origins': ['o'],
                                         'work_result': {'status': status, 'work': {}}, 'printed': copy.deepcopy(printed)}
                store = Mock(directory=Path(folder))
                store.result_set.return_value = {'assets': {key: asset}, 'origins': {'o': {
                    'sha256': key, 'path': 'Unrelated_Release_French@Uploader.cbz', 'source': 'fixture'}}}
                providers = Mock(spec=Providers, events=[])
                providers.get.side_effect = page
                responses = [(429, reply), (200, reply)] if case == 'recovered' else [(http_status, reply)] * 2
                with (patch('library.file_evidence.configured_key', return_value='fixture'),
                      patch('library.file_evidence.configured_model', return_value='fixture-model'),
                      patch('library.file_evidence.time.sleep'),
                      patch('library.file_evidence.request', side_effect=responses) as request):
                    for _ in range(2):
                        prepare_enrichment(store, key, providers, [])
                if status != 'review':
                    request.assert_not_called()
                    self.assertEqual(asset['work_result']['status'], status)
                    continue
                final = case in ('extra_key', 'invalid', 'truncated')
                self.assertEqual(request.call_count, 1 if case in ('valid', 'no_hint') or final else 2)
                payload, api_key = request.call_args.args
                self.assertEqual(api_key, 'fixture')
                self.assertEqual(payload['response_format'], {'type': 'json_object'})
                self.assertEqual(json.loads(payload['messages'][1]['content']), {
                    'labels': ['Unrelated_Release_French@Uploader']})
                record = asset['label_hint']
                self.assertEqual((record['method'], record['model']), ('label-hint-mistral-v1', 'fixture-model'))
                self.assertRegex(record['labels_digest'], r'^[0-9a-f]{64}$')
                self.assertEqual(record['calls'], [{'status': status_code, 'total_tokens': 123}
                                                   for status_code, _ in responses[:request.call_count]])
                if case in ('valid', 'recovered', 'no_hint'):
                    self.assertEqual(record['fields'], body)
                elif final:
                    self.assertEqual((record['fields'], record['final']), (None, True))
                else:
                    self.assertNotIn('fields', record)
                result = asset['work_result']
                queries = [attempt['query'] for attempt in result['attempts']]
                expected = ['Unrelated Release']
                if case in ('valid', 'recovered'):
                    expected += ['Example', 'Example 7']
                    providers.get.assert_any_call(series_url)
                self.assertEqual(queries, expected)
                self.assertEqual(result['work'], {})
                self.assertEqual(result['candidate_concordance']['mode'], 'none')
                self.assertEqual(result['candidates'], [])
                self.assertEqual(asset['printed'], printed)
                self.assertNotIn(album_url, [call.args[0] for call in providers.get.call_args_list])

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
        alias = 'https://www.bedetheque.com/album/index/i/1'
        second = 'https://www.bedetheque.com/BD-Example-2.html'
        own = ('<h1><a>Les Étoiles</a></h1><meta itemprop="name" content="Le départ">'
               '<meta itemprop="genre" content="Franco-Belge">'
               '<meta itemprop="alternativeheadline" content="Tome 1">'
               '<input id="EAN" value="978-2-8001-5945-4">')
        credited = own.replace('Les Étoiles', 'Les Étoiles (Dupont/Martin)') + (
            '<div class="liste-auteurs"><span><a>Jeanne Dupont</a><small>Scénario</small></span>'
            '<span><a>Louis Martin</a><small>Dessin</small></span></div>')
        plain = credited.replace(' (Dupont/Martin)', '')
        related = ('<input id="EAN" value="9782800140964"><dl class="bdt-sheet--compact">'
                   '<dt>Identifiant</dt><dd>1</dd><dt>EAN/ISBN</dt><dd>9782800159454</dd></dl>')
        policy = 'https://www.bedetheque.com/robots.txt'

        def fetch(url: str) -> tuple[int, str]:
            self.assertTrue(url.startswith(('https://catalogue.bnf.fr/', 'https://openlibrary.org/')), url)
            return 404, ''

        for pages, filename, embedded, attempt, status in (
                ({first: own}, None, {}, 'ok', 'identified'),
                ({first: own, alias: own, second: related}, None, {}, 'ok', 'identified'),
                ({first: own, second: own}, None, {}, 'ambiguous', 'review'),
                ({second: related}, None, {}, 'no_match', 'review'),
                ({}, None, {}, 'no_match', 'review'),
                ({first: own}, 'Étoiles - T01.cbz', {}, 'ok', 'identified'),
                ({first: own}, 'Étoiles - T02.cbz', {}, 'ok', 'review'),
                ({first: plain}, 'Jeanne Dupont - Les Étoiles - T01 - Le départ.cbz', {}, 'ok', 'identified'),
                ({first: plain}, 'Dupont - Les Étoiles - T01 - Le départ.cbz', {}, 'ok', 'review'),
                ({first: plain}, 'Jeanne Dupont - Les Étoiles - T01 - Autre titre.cbz', {}, 'ok', 'review'),
                ({first: plain}, 'Jeanne Dupont - Autre série - T01 - Le départ.cbz', {}, 'ok', 'review'),
                ({first: plain}, 'Jeanne Dupont - Les Étoiles - T02 - Le départ.cbz', {}, 'ok', 'review'),
                ({first: plain}, 'Étoiles - T01.cbz', {'Series': 'Jeanne Dupont - Les Étoiles'}, 'ok', 'review'),
                ({first: credited}, 'Étoiles - T01.cbz', {}, 'ok', 'identified'),
                ({first: credited}, 'Étoiles - T02.cbz', {}, 'ok', 'review'),
                ({first: credited}, 'Étoiles.cbz', {'Series': 'Les Étoiles'}, 'ok', 'review'),
                ({first: credited.replace('Dupont/Martin', 'Dupont/Intégrale')},
                 'Étoiles - T01.cbz', {}, 'ok', 'review'),
                ({first: own}, 'Étoiles - T01.cbz', {'Number': '2'}, 'ok', 'review'),
                ({first: own}, 'Autre série - T01.cbz', {}, 'ok', 'review'),
                ({first: own}, 'Étoiles - T01 - Le départ (Dupont) [DIGITAL].cbz', {}, 'ok', 'identified'),
                ({first: own}, 'Étoiles - T01 - Autre histoire (Dupont) [DIGITAL].cbz', {}, 'ok', 'review'),
                ({first: own}, None, {'Title': 'Autre histoire'}, 'ok', 'review'),
                ({first: own}, None, {'Title': 'LE  DÉPART !'}, 'ok', 'identified'),
                ({first: own}, None, {'Series': 'Fluide Glacial'}, None, 'review')):
            with self.subTest(pages=list(pages), filename=filename, attempt=attempt, status=status):
                cache = Mock()
                responses = {url: {'status': 'ok', 'body': body, 'expires': 0,
                                   'retrieved_at': '2026-12-01T00:00:00+00:00'}
                             for url, body in pages.items()}
                cache.bedetheque_album_urls.return_value = set(responses)
                responses[policy] = {'status': 'unavailable', 'expires': float('inf')}
                cache.get.side_effect = responses.get
                with patch('library.operational_state.ProviderCache', return_value=cache), \
                     patch('booksys_core.network_admission.configured_budget', return_value=None), \
                     patch('library.bdnex.configured_client', return_value=None):
                    providers = Providers(Path('cache'), fetch=fetch, binary_fetch=self.fail, interval=0)
                asset: dict[str, Any] = {
                    'sha256': key, 'origins': ['o'] if filename else [], 'embedded': embedded,
                    'printed': {'status': 'ok', 'asset': key, 'pages': [{'text': 'ISBN ' + code}]},
                }
                store = Mock()
                store.result_set.return_value = {'assets': {key: asset}, 'origins': {
                    'o': {'sha256': key, 'path': filename, 'source': 'fixture'}}}
                result = prepare_enrichment(store, key, providers, [])['assets'][key]['work_result']
                self.assertEqual(result['status'], status)
                recorded = [item for item in asset.get('source_attempts', []) if item.get('source') == 'bedetheque']
                self.assertEqual([(item['isbn'], item['status']) for item in recorded],
                                 [(code, attempt)] if attempt else [])
                self.assertEqual([item['url'] for item in result['candidates']], [first] if attempt == 'ok' else [])
                if status == 'identified':
                    self.assertEqual(result['work']['title'], 'Le départ')
                    self.assertEqual(result['identification_method'], 'printed-isbn-bedetheque-v1')
                    self.assertEqual(result['evidence']['printed_isbn_bedetheque'], {
                        'method': 'printed-isbn-bedetheque-v1', 'isbn': code, 'url': first, 'edition_ref': '1'})
                elif attempt == 'ok':
                    self.assertEqual(result['reason'], 'Printed ISBN album contradicts asset labels')
                elif attempt is None:
                    self.assertEqual(result['reason_code'], 'periodical_issue_uncertain')
                    cache.bedetheque_album_urls.assert_not_called()

    def test_album_marker_tracks_changed_isbn_entries(self) -> None:
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/album/index/i/2'
        record = {'status': 'ok', 'body': '9782800159454'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = create_store(self, root, empty())
            one, two = ProviderCache(root, 'fixture'), ProviderCache(root, 'fixture')

            def marker() -> str | None:
                with store._database.connection() as db:
                    row = db.execute("SELECT payload FROM collection_checkpoints WHERE kind='provider-album-cache'").fetchone()
                return row[0] if row else None

            one.retain(first, {'status': 'ok', 'body': 'No ISBN'})
            self.assertIsNone(marker())
            one.retain(first, record)
            initial = marker()
            self.assertIsNotNone(initial)
            two.retain(first, {**record, 'body': '<input value="978-2-8001-5945-4">'})
            self.assertEqual(marker(), initial)
            two.retain(second, record)
            second_album = marker()
            self.assertNotEqual(second_album, initial)
            two.retain(first, {**record, 'body': '9782800140964'})
            self.assertNotEqual(marker(), second_album)

    def test_cached_isbn_scans_once_for_two_lookups(self) -> None:
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/BD-Example-2.html'
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            cache.retain(first, {'status': 'ok', 'body': '9782800159454'})
            cache.retain(second, {'status': 'ok', 'body': '9782800140964'})
            with patch.object(DeadlineConnection, 'execute', autospec=True,
                              side_effect=DeadlineConnection.execute) as execute:
                self.assertEqual(cache.bedetheque_album_urls('9782800159454'), {first})
                self.assertEqual(cache.bedetheque_album_urls('9782800140964'), {second})
            scans = [call for call in execute.call_args_list if 'regexp_matches' in call.args[1]]
            self.assertEqual(len(scans), 1)

    def test_cached_isbn_sees_other_writers_at_once_and_rebuilds_after_24_hours(self) -> None:
        code = '9782800159454'
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/album/index/i/2'
        third = 'https://www.bedetheque.com/BD-Example-3.html'
        excluded = 'https://www.bedetheque.com/BD-Example-4.html'
        record = {'status': 'ok', 'body': code}
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.operational_state.monotonic', return_value=0) as clock):
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            cache.retain(first, {**record, 'body': '<input id="EAN" value="978-2-8001-5945-4">'})
            cache.retain('https://www.bedetheque.com/serie-42.html', record)
            ProviderCache(directory, 'other').retain(excluded, record)
            self.assertEqual(cache.bedetheque_album_urls(code), {first})
            other_writer = ProviderCache(directory, 'fixture')
            other_writer.retain(second, {**record, 'body': '<input id="EAN" value="978 2 8001 5945 4">'})
            other_writer.retain(third, {**record, 'body': '<input id="EAN" value="978.2.8001.5945.4">'})
            clock.return_value = 86399
            # Another writer's pages are found at once by the delta, without a full scan.
            with patch.object(DeadlineConnection, 'execute', autospec=True,
                              side_effect=DeadlineConnection.execute) as execute:
                self.assertEqual(cache.bedetheque_album_urls(code), {first, second, third})
            self.assertFalse([call for call in execute.call_args_list if 'regexp_matches' in call.args[1]])
            clock.return_value = 86400
            self.assertEqual(cache.bedetheque_album_urls(code), {first, second, third})
            self.assertEqual(cache.bedetheque_album_urls('9782800159455'), set())

    def test_label_hint_history_keeps_the_last_five_calls(self) -> None:
        from library.file_evidence import label_hint_queries
        with tempfile.TemporaryDirectory() as folder:
            asset: dict[str, Any] = {}
            with (patch('library.file_evidence.configured_key', return_value='fixture'),
                  patch('library.file_evidence.time.sleep'),
                  patch('library.file_evidence.request', return_value=(429, {})) as request):
                for _ in range(8):
                    label_hint_queries(asset, ['Label'], Path(folder))
            self.assertEqual(request.call_count, 8)
            self.assertEqual(len(asset['label_hint']['calls']), 5)

    def test_label_hint_final_and_retryable_statuses(self) -> None:
        from library.file_evidence import label_hint_queries
        for status, calls in ((400, 1), (404, 1), (422, 1), (401, 2), (403, 2), (503, 2)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                asset: dict[str, Any] = {}
                with (patch('library.file_evidence.configured_key', return_value='fixture'),
                      patch('library.file_evidence.time.sleep'),
                      patch('library.file_evidence.request', return_value=(status, {})) as request):
                    for _ in range(2):
                        label_hint_queries(asset, ['Label'], Path(folder))
                self.assertEqual(request.call_count, calls)

    def test_other_instance_page_with_the_same_isbn_makes_the_lookup_ambiguous_at_once(self) -> None:
        code = '9782800159454'
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/album/index/i/2'
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.operational_state.monotonic', return_value=0)):
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            one, two = ProviderCache(directory, 'fixture'), ProviderCache(directory, 'fixture')
            one.retain(first, {'status': 'ok', 'body': code})
            self.assertEqual(one.bedetheque_album_urls(code), {first})
            two.retain(second, {'status': 'ok', 'body': code})
            two.retain('https://www.bedetheque.com/BD-Unavailable.html', {'status': 'unavailable', 'body': code})
            with patch.object(DeadlineConnection, 'execute', autospec=True,
                              side_effect=DeadlineConnection.execute) as execute:
                self.assertEqual(one.bedetheque_album_urls(code), {first, second})
                self.assertEqual(one.bedetheque_album_urls(code), {first, second})
            self.assertFalse([call for call in execute.call_args_list if 'regexp_matches' in call.args[1]])

    def test_failed_delta_keeps_the_current_index(self) -> None:
        code = '9782800159454'
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.operational_state.monotonic', return_value=0)):
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            cache.retain(first, {'status': 'ok', 'body': code})
            self.assertEqual(cache.bedetheque_album_urls(code), {first})
            with patch.object(type(cache._database), 'connection', side_effect=RuntimeError('down')):
                self.assertEqual(cache.bedetheque_album_urls(code), {first})

    def test_failed_isbn_scan_degrades_and_is_not_retried_at_once(self) -> None:
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.operational_state.monotonic', return_value=0) as clock):
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            with patch.object(type(cache._database), 'connection', side_effect=RuntimeError('canceled')) as connection:
                self.assertEqual(cache.bedetheque_album_urls('9782800159454'), set())
                self.assertEqual(cache.bedetheque_album_urls('9782800159454'), set())
                self.assertEqual(connection.call_count, 1)
                clock.return_value = 900
                self.assertEqual(cache.bedetheque_album_urls('9782800159454'), set())
                self.assertEqual(connection.call_count, 2)

    def test_retaining_an_album_page_updates_the_isbn_index_without_a_rescan(self) -> None:
        code = '9782800159454'
        first = 'https://www.bedetheque.com/BD-Example-1.html'
        second = 'https://www.bedetheque.com/BD-Example-2.html'
        third = 'https://www.bedetheque.com/BD-Example-3.html'
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.operational_state.monotonic', return_value=0)):
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache = ProviderCache(directory, 'fixture')
            cache.retain(first, {'status': 'ok', 'body': code})
            cache.retain('https://www.bedetheque.com/BD-Never-Built.html', {'status': 'ok', 'body': code})
            self.assertEqual(cache.bedetheque_album_urls(code), {first, 'https://www.bedetheque.com/BD-Never-Built.html'})
            with patch.object(DeadlineConnection, 'execute', autospec=True,
                              side_effect=DeadlineConnection.execute) as execute:
                cache.retain(second, {'status': 'ok', 'body': '<input id="EAN" value="978 2 8001 5945 4">'})
                cache.retain(third, {'status': 'unavailable', 'body': code})
                urls = cache.bedetheque_album_urls(code)
            self.assertEqual(urls, {first, second, 'https://www.bedetheque.com/BD-Never-Built.html'})
            self.assertFalse([call for call in execute.call_args_list if 'regexp_matches' in call.args[1]])

    def test_cached_isbn_identifies_an_album_with_a_dotted_isbn10(self) -> None:
        url = 'https://www.bedetheque.com/album/index/i/1'
        body = ('<h1><a>Example</a></h1><meta itemprop="name" content="Album">'
                '<meta itemprop="genre" content="Franco-Belge">'
                '<input id="EAN" value="0.8044.2957.x">')
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            create_store(self, directory, empty())  # type: ignore[no-untyped-call]
            cache_path = directory / 'cache'
            ProviderCache(directory, str(cache_path)).retain(url, {
                'status': 'ok', 'body': body, 'expires': 0, 'retrieved_at': '2026-12-01T00:00:00+00:00'})
            providers = Providers(cache_path, fetch=self.fail, binary_fetch=self.fail)
            result = providers.cached_bedetheque_isbn('9780804429573')
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['candidate']['url'], url)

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

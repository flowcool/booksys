"""Offline author/title identification through the metadata entry point."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from library import decode
from library.file_evidence import printed_evidence
from library.metadata import Providers as MetadataProviders, prepare_enrichment
from library.readers import READER_POLICY

from test_library_cover_guard import encoded, texture


TITLE = 'L’Île des brumes'
URL = 'https://www.bedetheque.com/BD-Ile-des-brumes-123.html'
COVER_URL = 'https://www.bedetheque.com/media/123.png'
SERIES_URL = 'https://www.bedetheque.com/serie-42-BD-Ile-des-brumes.html'
ROW = {'source': 'bedetheque', 'edition_ref': '123', 'url': URL,
       'title': 'Ile des brumes', 'series': None, 'number': None, 'score': 95,
       'provenance': {'method': 'bdnex-sitemap-1'}}


class Providers:
    discover = MetadataProviders.discover
    resolve_discovery = MetadataProviders.resolve_discovery

    def __init__(self, cover: bytes, *, credit: str, candidates: list[dict[str, Any]],
                 page_title: str, original_candidates: list[dict[str, Any]] | None):
        self.bdnex = SimpleNamespace(match=self.match)
        self.events: list[dict[str, Any]] = []
        self.queries: list[tuple[str, bool]] = []
        self.pages: list[str] = []
        self.cover = cover
        self.credit = credit
        self.candidates = candidates
        self.page_title = page_title
        self.original_candidates = original_candidates

    def match(self, asset: str, inputs: list[dict[str, Any]], *,
              identity: dict[str, Any] | None = None, retry_prefix: bool = True) -> dict[str, Any]:
        self.queries.extend((item['path'], retry_prefix) for item in inputs)
        rows = self.original_candidates if retry_prefix and self.original_candidates is not None else self.candidates
        return {'status': 'ok', 'candidates': deepcopy(rows)}

    def get(self, url: str) -> dict[str, Any]:
        if url.endswith('/robots.txt'):
            return {'status': 'ok', 'body': 'User-agent: *\nAllow: /'}
        if url.startswith('https://openlibrary.org/search.json?'):
            return {'status': 'ok', 'body': '{"docs": []}', 'retrieved_at': '2026-12-01T10:00:00+00:00'}
        self.pages.append(url)
        body = (f'<link rel="canonical" href="{URL}"><h1><a href="{SERIES_URL}">{self.page_title}</a></h1>'
                f'<meta itemprop="name" content="{self.page_title}">'
                '<meta itemprop="alternativeheadline" content="">'
                '<meta itemprop="genre" content="Franco-Belge">'
                f'<div class="liste-auteurs"><span><a>{self.credit}</a><small>Dessin</small></span></div>'
                f'<img itemprop="image" src="{COVER_URL}">')
        return {'status': 'ok', 'body': body, 'retrieved_at': '2026-12-01T10:00:00+00:00'}

    def get_binary(self, url: str) -> dict[str, Any]:
        self.pages.append(url)
        return {'status': 'ok', 'body': self.cover}


class AuthorTitleTests(unittest.TestCase):
    original: bytes
    other_cover: bytes

    @classmethod
    def setUpClass(cls) -> None:
        cls.original = encoded(texture())  # type: ignore[no-untyped-call]
        cls.other_cover = encoded(texture(999))  # type: ignore[no-untyped-call]

    def identify(self, label: str, *, credit: str = 'René Léger', cover: bytes | None = None,
                 candidates: list[dict[str, Any]] | None = None, page_title: str = TITLE,
                 embedded: dict[str, str] | None = None,
                 original_candidates: list[dict[str, Any]] | None = None,
                 printed: dict[str, Any] | None = None,
                 other_printed: dict[str, Any] | None = None,
                 captured_title: str | None = None) -> tuple[dict[str, Any], Providers]:
        with TemporaryDirectory() as directory:
            reception = Path(directory)
            archive = reception / (label + '.cbz')
            with ZipFile(archive, 'w') as bundle:
                bundle.writestr('001.png', self.original)
            key = sha256(archive.read_bytes()).hexdigest()
            member = {'name': '001.png', 'size': len(self.original),
                      'sha256': sha256(self.original).hexdigest()}
            state: dict[str, Any] = {'assets': {key: {'sha256': key, 'origins': ['o'], 'format': 'cbz',
                                     'page_manifest': [member], 'reader_policy': READER_POLICY,
                                     'embedded': embedded or {}}},
                     'origins': {'o': {'sha256': key, 'path': archive.name, 'source': 'fixture',
                                       'availability': 'validated'}}}
            if captured_title:
                state['assets'][key]['captured_hints'] = {'fixture': {'title': captured_title}}
            if printed is not None:
                readings: list[dict[str, Any]] = [{
                    'page': 1, 'fields': {'title': TITLE, 'authors': ['René Léger'], 'series': None,
                                          'publisher': None, 'volume_number': None, 'isbn_visible': [],
                                          'confidence': .95, 'page_role': 'cover', **printed},
                }]
                if other_printed is not None:
                    readings.append({'page': 2, 'fields': {**readings[0]['fields'], 'title': None,
                        'series': None, 'authors': [], 'page_role': 'title_page', **other_printed}})
                state['assets'][key]['printed'] = printed_evidence(key, {}, readings)
            snapshot = SimpleNamespace(result_set=lambda *args, media=True: deepcopy(state))
            providers = Providers(self.original if cover is None else cover, credit=credit,
                                  candidates=[ROW] if candidates is None else candidates,
                                  page_title=page_title, original_candidates=original_candidates)
            with patch.object(decode, 'WORK_ROOT', directory):
                prepared = prepare_enrichment(snapshot, key, providers, [], reception=reception)  # type: ignore[arg-type]
            asset = prepared['assets'][key]
            return asset['work_result'], providers

    def test_exact_title_artist_surname_and_cover_identify_one_shot(self) -> None:
        result, providers = self.identify(f'[Rene Leger] {TITLE} [Digital]')
        self.assertEqual(result['status'], 'identified', result)
        self.assertEqual(result['identification_method'], 'label-author-title-cover-v1')
        self.assertEqual(result['provenance'][0]['method'], 'label-author-title-cover-v1')
        self.assertEqual(result['work']['title'], TITLE)
        self.assertEqual(result['evidence']['cover_confirmation']['result'], 'pass')
        self.assertEqual(providers.queries, [(TITLE + '.cbz', False)])
        self.assertEqual(providers.pages, [URL, COVER_URL])

    def test_printed_title_supplies_missing_label_query_and_still_needs_cover(self) -> None:
        for cover, status in ((self.original, 'identified'), (self.other_cover, 'review')):
            with self.subTest(status=status):
                result, providers = self.identify('Scan label', printed={}, cover=cover,
                                                  original_candidates=[])
                self.assertEqual(result['status'], status, result.get('reason'))
                proof = result['evidence']['author_title']
                self.assertEqual(proof['query_sources'], {TITLE: ['printed']})
                self.assertEqual(proof['printed_authors'], ['René Léger'])
                self.assertEqual(proof['creator'], 'agree')
                self.assertEqual(providers.queries, [('Scan label.cbz', True), (TITLE + '.cbz', False)])

    def test_printed_title_replaces_second_label_guess_and_keeps_label_creator_check(self) -> None:
        for label_creator, status in (('René Léger', 'identified'), ('René Dubois', 'review')):
            with self.subTest(status=status):
                result, providers = self.identify(f'{TITLE} - OS ({label_creator})', printed={})
                self.assertEqual(result['status'], status)
                self.assertEqual(providers.queries, [(TITLE + ' - OS.cbz', False), (TITLE + '.cbz', False)])
                self.assertEqual(result['evidence']['author_title']['query_sources'],
                                 {TITLE + ' - OS': ['label'], TITLE: ['printed']})
                self.assertEqual(result['evidence']['author_title']['label_authors'], [label_creator])

    def test_repeated_title_keeps_both_sources_and_one_query(self) -> None:
        result, providers = self.identify(f'{TITLE} (René Léger)', printed={'title': 'Ile des brumes'})
        self.assertEqual(providers.queries, [(TITLE + '.cbz', False)])
        self.assertEqual(result['evidence']['author_title']['query_sources'], {TITLE: ['label', 'printed']})

    def test_unqualified_printed_query_and_numbered_label_do_not_open_route(self) -> None:
        for label, fields in (
            ('Scan label', {'confidence': .47}),
            ('Scan label', {'page_role': 'advertisement'}),
            ('Scan label', {'title': 'A' * 201}),
            ('Scan label', {'title': TITLE + '\x00'}),
            ('Example Comic 17 - scan.example', {}),
        ):
            with self.subTest(label=label, fields=fields):
                result, providers = self.identify(label, printed=fields, original_candidates=[])
                self.assertNotIn('author_title', result['evidence'])
                self.assertTrue(all(original for _, original in providers.queries))

    def test_supported_label_orders_and_separators(self) -> None:
        for label in (f'René Léger - {TITLE}', f'{TITLE} - René Léger',
                      f'{TITLE} (René Léger)', f'{TITLE}_René Léger'):
            with self.subTest(label=label):
                result, providers = self.identify(label)
                self.assertEqual(result['status'], 'identified', result)
                self.assertIn((TITLE + '.cbz', False), providers.queries)
                self.assertLessEqual(sum(not retry for _, retry in providers.queries), 2)
                self.assertEqual(providers.pages, [URL, COVER_URL])

    def test_collection_issue_suffix_leaves_an_exact_album_title_query(self) -> None:
        label = f'René Léger - {TITLE} - Selen13@BD_fr'
        result, providers = self.identify(label)
        self.assertEqual(result['status'], 'identified', result.get('reason'))
        self.assertIn((TITLE + '.cbz', False), providers.queries)
        self.assertEqual(result['evidence']['author_title']['label_authors'], ['René Léger'])
        self.assertEqual(result['evidence']['cover_confirmation']['threshold'], 40)

    def test_opening_title_and_creator_disambiguate_a_repeated_label(self) -> None:
        label = f'{TITLE} - René Léger'
        cases = ((['René Léger'], None, 'identified'),
                 (['René Dubois'], None, 'no_match'),
                 (['René Léger'], {'title': 'Un autre album'}, 'no_match'),
                 (['René Léger'], {'authors': ['René Dubois']}, 'no_match'),
                 (['René Léger'], {'volume_number': 0}, 'no_match'),
                 (['René Léger'], {'volume_number': '0'}, 'no_match'))
        for authors, other_page, status in cases:
            with self.subTest(authors=authors, other_page=other_page):
                result, providers = self.identify(
                    label, captured_title=label + ' (2026)', original_candidates=[ROW],
                    printed={'title': None, 'series': TITLE, 'authors': authors}, other_printed=other_page)
                self.assertEqual(result['status'], status, result.get('reason'))
                if status == 'identified':
                    self.assertIn((TITLE + '.cbz', False), providers.queries)
                    self.assertEqual(result['evidence']['author_title']['label_authors'], ['René Léger'])
                    self.assertEqual(result['evidence']['cover_confirmation']['threshold'], 40)
                else:
                    self.assertNotIn((TITLE + '.cbz', False), providers.queries)

    def test_a_passing_cover_with_conflicting_creators_stays_in_review(self) -> None:
        result, _ = self.identify(f'{TITLE} (René Léger)', credit='René Dubois')
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_cover_only')
        self.assertEqual(result['evidence']['author_title']['creator'], 'conflict')
        self.assertEqual(result['evidence']['cover_confirmation']['result'], 'pass')
        self.assertEqual(result['work'], {})

    def test_agreeing_creator_with_failed_cover_stays_in_review(self) -> None:
        result, _ = self.identify(f'{TITLE} (René Léger)', cover=self.other_cover)
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_creator_only')
        self.assertEqual(result['evidence']['author_title']['creator'], 'agree')
        receipt = result['evidence']['cover_confirmation']
        self.assertEqual((receipt['result'], receipt['reason'], receipt['threshold']),
                         ('review', 'below_threshold', 40))
        self.assertEqual(result['work'], {})

    def test_conflicting_creators_and_failed_cover_stay_in_review(self) -> None:
        result, _ = self.identify(f'{TITLE} (René Léger)', credit='René Dubois', cover=self.other_cover)
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_creator_conflict')

    def test_matching_album_page_title_must_confirm_the_index_title(self) -> None:
        result, providers = self.identify(f'{TITLE} (René Léger)', page_title='The Oak Bridge')
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_page_title_mismatch')
        self.assertEqual(providers.pages, [URL])

    def test_several_exact_candidates_stay_in_review_without_reading_covers(self) -> None:
        other = {**ROW, 'edition_ref': '456', 'url': URL.replace('123', '456'), 'score': 100}
        result, providers = self.identify(f'{TITLE} - René Léger', candidates=[ROW, other])
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_several_candidates')
        self.assertEqual(providers.pages, [])

    def test_bare_title_uses_the_existing_path(self) -> None:
        result, providers = self.identify(TITLE, candidates=[{**ROW, 'family': 'BD'}])
        self.assertEqual(result['status'], 'identified', result)
        self.assertEqual(result['candidate_concordance']['mode'], 'cov')
        self.assertEqual(providers.queries, [(TITLE + '.cbz', True)])
        self.assertEqual(providers.pages, [URL])
        self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'parsed'}])
        self.assertNotIn('author_title', result['evidence'])

    def test_numbered_label_uses_the_existing_path(self) -> None:
        label = 'Sky Patrol T2 - Île des brumes'
        row = {**ROW, 'series': 'Sky Patrol', 'number': '2'}
        result, providers = self.identify(label, candidates=[row])
        self.assertEqual(result['status'], 'identified', result)
        self.assertEqual(result['candidate_concordance']['mode'], 'cov')
        self.assertEqual(providers.queries, [(label + '.cbz', True)])
        self.assertNotIn('author_title', result['evidence'])

    def test_anchored_title_uses_the_existing_path(self) -> None:
        label = f'{TITLE} (René Léger)'
        result, providers = self.identify(label, embedded={'Title': TITLE})
        self.assertEqual(providers.queries, [(label + '.cbz', True)])
        self.assertNotIn('author_title', result['evidence'])

    def test_title_with_a_separator_can_still_use_its_complete_name(self) -> None:
        for label in ('Sky Patrol - The Silent Island', 'The_Silent_Island'):
            with self.subTest(label=label):
                row = {**ROW, 'title': label.replace('_', ' ')}
                result, providers = self.identify(label, candidates=[], original_candidates=[row])
                self.assertEqual(result['status'], 'identified', result)
                self.assertEqual(result['candidate_concordance']['mode'], 'cov')
                self.assertEqual(providers.queries, [(label + '.cbz', True)])

    def test_bare_issue_number_before_dash_keeps_the_numbered_path(self) -> None:
        label = 'Sky Patrol 2 - Île des brumes'
        row = {**ROW, 'series': 'Sky Patrol', 'number': '2'}
        result, providers = self.identify(label, candidates=[row])
        self.assertEqual(result['status'], 'identified', result)
        self.assertEqual(providers.queries, [(label + '.cbz', True)])
        self.assertNotIn('author_title', result['evidence'])

    def test_label_given_name_does_not_count_as_a_surname(self) -> None:
        result, _ = self.identify(f'{TITLE} (René Dubois)', credit='Paul René')
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['reason_code'], 'author_title_cover_only')

    def test_reversed_full_name_still_supplies_creator_proof(self) -> None:
        result, _ = self.identify(f'{TITLE} (Léger René)')
        self.assertEqual(result['status'], 'identified', result)

    def test_two_letter_surname_can_supply_creator_proof(self) -> None:
        result, _ = self.identify(f'{TITLE} (A. Li)', credit='Hua Li')
        self.assertEqual(result['status'], 'identified', result)

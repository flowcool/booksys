from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock

from library.admission import projection
from library.automatic import evidence_version
from library.business_stages import BusinessStages
from library.metadata import prepare_enrichment, Providers
from library.presentation import reader_publication
from library.stage_model import METHODS


KEY = 'a' * 64


def snapshot(label, *, pages=22, web=None, adult=True):
    path = 'telegram-archive/BD_X18/1_' + label
    origin = {'sha256': KEY, 'path': path, 'source': 'external:' + path, 'availability': 'validated',
              'telegram': {'channel': 1235693416 if adult else 1219883119, 'topic': None, 'original_name': label}}
    asset = {'sha256': KEY, 'status': 'validated', 'pages': pages, 'origins': ['origin'],
             'embedded': {'Web': web} if web else {}}
    return {'assets': {KEY: asset}, 'origins': {'origin': origin}}


class PrivateUnitsTests(unittest.TestCase):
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

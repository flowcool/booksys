from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from library.automatic import evidence_version
from library.business_stages import BusinessStages
from library.metadata import Providers, prepare_enrichment
from library.primitives import telegram_origin_id
from library.stage_model import METHODS, Task
from library.telegram_family import with_telegram_family


KEY = 'a' * 64
NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)


def receipt(scope, channel, message, *, pull=False, topic=None):
    name = 'Example T02.cbz'
    path = (f'booksys/telegram/{channel}_{message}/{name}' if pull
            else f'telegram-archive/{scope}/{message}_{name}')
    return telegram_origin_id(channel, message), {
        'sha256': KEY, 'availability': 'validated', 'path': path, 'source': 'external:' + path,
        'telegram': {'channel': channel, 'message': message, 'topic': topic, 'original_name': name},
    }


def retained(*origins):
    return {
        'assets': {KEY: {'sha256': KEY, 'status': 'validated', 'origins': [oid for oid, _ in origins],
                         'work_result': {'status': 'identified', 'work': {'series': 'Example', 'number': '2'},
                                         'field_conflicts': {}}}},
        'origins': dict(origins),
    }


class TelegramFamilyTests(unittest.TestCase):
    def enrich(self, state, providers=None):
        store = SimpleNamespace(result_set=lambda *args, **kwargs: state, directory=Path('/unused'))
        prepare_enrichment(store, KEY, providers or Mock(spec=Providers), [])
        return state['assets'][KEY]['work_result']

    def test_metadata_stores_the_family_and_each_qualified_receipt(self):
        archive = receipt('BD_FrBe', 1477882596, 10)
        pull = receipt('N_art_BD_FRBE', 1774120183, 11, pull=True)
        state = retained(archive, pull)

        result = self.enrich(state)

        self.assertEqual(result['work'], {'series': 'Example', 'number': '2', 'family': 'BD'})
        provenance = result['classification']['provenance']
        self.assertEqual({(row['field'], row['value'], row['source'], row['origin']) for row in provenance},
                         {('family', 'BD', 'telegram', archive[0]), ('family', 'BD', 'telegram', pull[0])})

    def test_discovery_refreshes_retained_series_and_retracts_a_stale_family(self):
        state = retained(receipt('BD_Mangas', 1257288346, 12))
        asset = state['assets'][KEY]
        asset['work_result']['status'] = 'series_identified'
        asset['work_result']['work']['family'] = 'Unknown family'
        asset['admission'] = {'status': 'classified', 'signature': 'old'}
        asset['stage_metadata'] = {'method': METHODS['metadata'], 'evidence': evidence_version(asset),
                                   'outcome': 'done', 'next_at': (NOW + timedelta(days=7)).isoformat()}
        providers = Mock(spec=Providers)
        providers.events = []
        store = SimpleNamespace(result_set=lambda *args, **kwargs: deepcopy(state), prepare=lambda prepared: prepared)
        worker = BusinessStages(store, Path('/unused'), Path('/unused'), providers)

        def metadata():
            return [item for item in worker.obligations(state, KEY, now=NOW) if item.stage == 'metadata']

        def run_refresh():
            obligation, = metadata()
            self.assertEqual(obligation.due_at, NOW)
            task = Task(obligation.key, 'metadata', KEY, obligation.input_revision, obligation.method,
                        None, NOW.isoformat())
            completed = worker.execute(task, now=NOW)
            self.assertIn('copies', [item.stage for item in completed.successors])
            return completed.prepared

        state = run_refresh()
        self.assertEqual(state['assets'][KEY]['work_result']['status'], 'series_identified')
        self.assertEqual(state['assets'][KEY]['work_result']['work']['family'], 'Manga')
        self.assertEqual(metadata(), [])
        self.assertEqual(providers.mock_calls, [])

        oid, other = receipt('N_art_Comics', 1886294090, 13)
        state['assets'][KEY]['origins'].append(oid)
        state['origins'][oid] = other
        state = run_refresh()
        result = state['assets'][KEY]['work_result']
        self.assertEqual(result['work']['family'], 'Unknown family')
        self.assertEqual(result['classification']['provenance'], [])
        regular, = metadata()
        self.assertFalse(regular.input_revision.startswith('telegram-family-v1:'))
        self.assertEqual(regular.due_at, NOW)
        self.assertEqual(providers.mock_calls, [])

    def test_metadata_keeps_the_family_unknown_when_any_receipt_is_unqualified_or_disagrees(self):
        source = receipt('N_art_Mangas', 2203574051, 21)
        other = receipt('N_art_Comics', 1886294090, 22)
        for condition, changes in (
            ('mixed families', {}),
            ('unbound', {'asset': 'b' * 64}),
            ('unvalidated', {'availability': 'pending'}),
            ('bundle member', {'parent_origin': 'parent'}),
            ('not Telegram', {'telegram': None}),
            ('mismatched source path', {'source': 'external:other.cbz'}),
            ('mismatched receipt path', {'telegram': {**source[1]['telegram'], 'message': 22}}),
        ):
            with self.subTest(condition=condition):
                second = other if not changes else (source[0], {**source[1], **changes})
                state = retained(receipt('BD_Mangas', 1257288346, 20), second)
                self.assertIsNone(self.enrich(state)['work'].get('family'))
        self.assertIsNone(self.enrich(retained(receipt('N_art_BD_FR', 1715660604, 23)))['work'].get('family'))
        self.assertIsNone(self.enrich(retained())['work'].get('family'))
        self.assertEqual(self.enrich(retained(other))['work']['family'], 'Comics')

    def test_comics_channel_requires_album_identification(self):
        for status, expected in (('identified', 'Comics'), ('series_identified', 'Unknown family')):
            with self.subTest(status=status):
                state = retained(receipt('N_art_Comics', 1886294090, 29))
                result = state['assets'][KEY]['work_result']
                result.update(status=status)
                result['work']['family'] = 'Unknown family'

                resolved = with_telegram_family(state['assets'][KEY], state['origins'], KEY)
                self.assertEqual(resolved['work']['family'], expected)

    def test_series_family_stays_unknown_when_catalogue_candidates_disagree(self):
        for field in ('candidates', 'concordant_candidates', 'series_proof'):
            with self.subTest(field=field):
                state = retained(receipt('BD_FrBe', 1477882596, 30))
                result = state['assets'][KEY]['work_result']
                result.update(status='series_identified')
                result['work']['family'] = 'Unknown family'
                records = [{'family': 'BD'}, {'family': 'Manga'}]
                result[field] = {'records': records} if field == 'series_proof' else records

                resolved = with_telegram_family(state['assets'][KEY], state['origins'], KEY)
                self.assertEqual(resolved['work']['family'], 'Unknown family')

    def test_series_family_stays_unknown_when_one_catalogue_family_disagrees_with_channel(self):
        state = retained(receipt('BD_FrBe', 1477882596, 31))
        result = state['assets'][KEY]['work_result']
        result.update(status='series_identified', concordant_candidates=[{'family': 'Manga'}])
        result['work']['family'] = 'Unknown family'

        resolved = with_telegram_family(state['assets'][KEY], state['origins'], KEY)
        self.assertEqual(resolved['work']['family'], 'Unknown family')

    def test_metadata_keeps_the_family_unknown_with_adult_evidence_or_conflict(self):
        source = receipt('N_art_Mangas', 2203574051, 24)
        for field in ('title', 'series', 'number', 'integral', 'family', 'adult'):
            with self.subTest(conflict=field):
                state = retained(source)
                state['assets'][KEY]['work_result']['field_conflicts'][field] = ['conflicting values']
                self.assertIsNone(self.enrich(state)['work'].get('family'))
        for changes in ({'work': {'series': 'Example', 'adult': True}},
                        {'classification': {'provenance': [{'field': 'genres', 'value': ['Érotisme'],
                                                             'source': 'bedetheque'}]}},
                        {'concordant_candidates': [{'genres': ['Hentai']}]}):
            with self.subTest(evidence=changes):
                state = retained(source)
                state['assets'][KEY]['work_result'].update(changes)
                self.assertIsNone(self.enrich(state)['work'].get('family'))
        for changes in ({'adult': True}, {'embedded': {'AgeRating': 'X18+'}},
                        {'captured_hints': {'source': {'adult': True}}},
                        {'bdnex': {'candidates': [{'genres': ['Érotisme']}]}}):
            with self.subTest(asset_evidence=changes):
                state = retained(source)
                state['assets'][KEY].update(changes)
                self.assertIsNone(self.enrich(state)['work'].get('family'))

    def test_catalogue_family_takes_precedence_after_a_telegram_family_was_stored(self):
        source = receipt('BD_FrBe', 1477882596, 25)
        state = retained(source)
        result = self.enrich(state)
        self.assertEqual(result['work']['family'], 'BD')
        album_url = 'https://www.bedetheque.com/BD-Example-2.html'
        series_url = 'https://www.bedetheque.com/serie-42-BD-Example.html'
        result['concordant_candidates'] = [{'source': 'bedetheque', 'url': album_url}]
        replies = {
            'https://www.bedetheque.com/robots.txt': 'User-agent: *\nAllow: /',
            album_url: f'<h1><a href="{series_url}">Example</a></h1>',
            series_url: '<li title="Origine de la série"><i class="bdt-ori"></i> Manga</li>',
        }
        providers = Mock(spec=Providers)
        providers.get.side_effect = lambda url: {'status': 'ok', 'body': replies[url], 'retrieved_at': NOW.isoformat()}

        updated = self.enrich(state, providers)

        self.assertEqual(updated['work']['family'], 'Manga')
        self.assertEqual([(row['source'], row['url']) for row in updated['classification']['provenance']],
                         [('bedetheque', series_url)])
        self.assertEqual(self.enrich(state), updated)

    def test_protective_exclusion_retracts_a_telegram_family(self):
        state = retained(receipt('BD_FrBe', 1477882596, 26))
        self.assertEqual(self.enrich(state)['work']['family'], 'BD')
        asset = state['assets'][KEY]
        oid, adult = receipt('BD_X18', 1235693416, 27)
        adult['telegram']['caption'] = 'Sample marker'
        asset['origins'].append(oid)
        state['origins'][oid] = adult
        with patch('library.content_screen.LATIN', re.compile(r'\bsample marker\b')):
            result = self.enrich(state)
        self.assertEqual(asset['disposition'], 'exclude')
        self.assertIsNone(result['work'].get('family'))
        self.assertEqual(result['classification']['provenance'], [])


if __name__ == '__main__':
    unittest.main()

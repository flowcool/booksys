import unittest
from unittest.mock import Mock

from library.bdnex import match_with_fallbacks
from library.bdnex_protocol import digest
from library.metadata import Providers, prepare_enrichment


KEY = 'a' * 64


class BDneXFallbackTests(unittest.TestCase):
    def test_integer_printed_number_is_used_in_fallback_query(self):
        asset = {'sha256': KEY, 'printed': {'status': 'ok', 'asset': KEY, 'pages': [
            {'page': 1, 'fields': {'series': 'Printed series', 'volume_number': 4, 'confidence': .9}},
        ]}}
        client = Mock()
        client.match.side_effect = [{'status': 'ok', 'candidates': []}, {'status': 'ok', 'candidates': []}]
        inputs = [{'path': 'Original label.cbz', 'embedded': {}}]

        match_with_fallbacks(client, KEY, asset, {'labels': ['Original label']}, inputs, {})

        client.match.assert_called_with(KEY, [{'path': 'Printed series - T4.cbz', 'embedded': {}}], identity={})

    def test_worker_keeps_fallback_provenance_without_accepting_a_conflicting_number(self):
        asset = {'sha256': KEY, 'origins': ['source'], 'printed': {'status': 'ok', 'asset': KEY, 'pages': [
            {'page': 1, 'fields': {'series': 'Printed series', 'volume_number': '4', 'confidence': .9}},
        ]}}
        store, providers = Mock(), Mock(spec=Providers)
        store.result_set.return_value = {'assets': {KEY: asset},
                                        'origins': {'source': {'path': 'Original work - T01.cbz', 'sha256': KEY}}}
        providers.events = []
        providers.get.return_value = {'status': 'unavailable'}
        providers.bdnex = Mock(spec=['match'])
        providers.bdnex.match.side_effect = [
            {'status': 'ok', 'candidates': []},
            {'status': 'ok', 'decision': {'status': 'selected', 'reason': 'strong', 'edition_ref': '7'},
             'candidates': [{'source': 'bedetheque', 'url': 'https://www.bedetheque.com/BD-Printed-series-7.html',
                             'edition_ref': '7', 'series': 'Printed series', 'number': '4', 'score': 95}]},
        ]
        result = prepare_enrichment(store, KEY, providers, [])['assets'][KEY]
        self.assertNotEqual(result['work_result']['status'], 'identified')
        self.assertEqual(result['bdnex']['candidates'][0]['provenance']['query_kind'], 'printed_series_number')

    def test_searches_printed_then_current_hint_with_unchanged_identity(self):
        labels = ['Original label']
        asset = {'sha256': KEY, 'printed': {'status': 'ok', 'asset': KEY, 'pages': [
            {'page': 1, 'fields': {'series': 'Printed series', 'volume_number': '04', 'confidence': .48}},
        ]}, 'label_hint': {'method': 'label-hint-mistral-v1', 'labels_digest': digest(labels),
                            'fields': {'series': 'Hint series', 'number': '5'}}}
        evidence = {'labels': labels}
        embedded = {'Number': '4'}
        inputs = [{'path': 'Original label.cbz', 'embedded': embedded}]
        identity = {'number': ['4']}
        empty = {'status': 'ok', 'candidates': []}
        found = {'status': 'ok', 'candidates': [{'edition_ref': '7', 'provenance': {'index': 'fixed'}}]}

        for responses, paths, source in (
                ([found], ['Original label.cbz'], 'label'),
                ([empty, found], ['Original label.cbz', 'Printed series - T4.cbz'], 'printed_series_number'),
                ([empty, empty, found], ['Original label.cbz', 'Printed series - T4.cbz',
                                         'Hint series - T5.cbz'], 'stored_label_hint')):
            with self.subTest(source=source):
                client = Mock()
                client.match.side_effect = responses
                result = match_with_fallbacks(client, KEY, asset, evidence, inputs, identity)
                self.assertEqual([call.args[1] for call in client.match.call_args_list],
                                 [[{'path': path, 'embedded': embedded}] for path in paths])
                self.assertTrue(all(call.kwargs['identity'] == identity for call in client.match.call_args_list))
                self.assertEqual(result['candidates'][0]['provenance'],
                                 {'index': 'fixed', 'query_kind': source, 'query_paths': paths[-1:]})

    def test_ignores_stale_hint_and_unbound_or_unqualified_printed_fields(self):
        labels = ['Current label']
        asset = {'sha256': KEY, 'printed': {'status': 'ok', 'asset': KEY, 'pages': [
            {'page': 1, 'fields': {'series': 'Advertisement', 'volume_number': '4', 'confidence': .9,
                                   'page_role': 'advertisement'}},
            {'page': 3, 'fields': {'series': 'Later page', 'volume_number': '4', 'confidence': .9}},
         ]}, 'label_hint': {'method': 'label-hint-mistral-v1', 'labels_digest': digest(['Old label']),
                            'fields': {'series': 'Old hint'}}}
        evidence = {'labels': labels, 'provenance': {
            'series': [{'scope': 'asset', 'source': 'printed:' + 'b' * 64, 'value': 'Other file'}],
            'number': [{'scope': 'work', 'source': 'printed:' + KEY, 'value': '5'}],
        }}
        client = Mock()
        client.match.return_value = {'status': 'ok', 'candidates': []}
        inputs = [{'path': 'Current label.cbz', 'embedded': {}}]
        self.assertEqual(match_with_fallbacks(client, KEY, asset, evidence, inputs, {})['candidates'], [])
        client.match.assert_called_once_with(KEY, inputs, identity={})

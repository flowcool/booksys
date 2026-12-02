import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from library.admission import projection, publication_comicinfo
from library.file_evidence import printed_evidence
from library.series_evidence import apply, decide
from library.series_catalogue import parse_sru, parse_google


ASSET = 'd' * 64
ISBN = '9782723499460'
RECORD = {'source': 'bnf', 'ref': 'ark:/12148/cb1234', 'series': 'Asterix',
          'title': 'Le devin', 'number': '19', 'authors': ['René Goscinny'],
          'publisher': 'Dargaud', 'isbns': [ISBN], 'edition_number': '19'}


def asset(*numbers, series='Asterix', code=None):
    rows = []
    for page, number in enumerate(numbers, 1):
        fields = {'series': series, 'title': 'Le devin', 'volume_number': number,
                  'authors': ['René Goscinny'], 'publisher': 'Dargaud', 'confidence': .95,
                  'page_role': 'cover', 'isbn_visible': [code] if code and page == 1 else []}
        rows.append({'page': page, 'source_sha256': str(page), 'fields': fields})
    return {'sha256': ASSET, 'printed': printed_evidence(ASSET, {}, rows)}


class SeriesEvidenceTests(unittest.TestCase):
    def test_series_search_combines_printed_and_label_terms_in_existing_request_budget(self):
        item = asset('19', '19')
        item['origins'] = ['o']
        item['work_result'] = {'status': 'review', 'work': {}}
        state = {'assets': {ASSET: item}, 'origins': {'o': {'path': 'Astérix T19.cbz', 'family': 'BD'}}}
        urls = []

        class NoResults:
            def get(self, url):
                urls.append(urlsplit(url))
                return {'status': 'unavailable'}

        with patch.dict(os.environ, {'BOOKSYS_SERIES_IDENTIFIED': '1'}):
            apply(state, ASSET, NoResults())

        self.assertEqual(len(urls), 2)
        cql, = parse_qs(urls[0].query)['query']
        self.assertEqual(cql.count('bib.title adj'), 3)
        self.assertIn('bib.title adj "asterix tome 19"', cql)
        self.assertEqual(parse_qs(urls[1].query)['q'], ['intitle:"asterix"'])
        self.assertEqual(item['work_result']['evidence']['series_queries'],
                         {'Asterix': ['printed', 'label'], 'Le devin': ['printed'],
                          'Asterix Tome 19': ['printed']})
        self.assertEqual(item['work_result']['status'], 'review')

    def test_series_release_flag_controls_status_and_copy_destination(self):
        for setting, status, destination in (
            (None, 'review', 'holding'),
            ('0', 'review', 'holding'),
            ('1', 'series_identified', 'classified'),
        ):
            with self.subTest(setting=setting), patch.dict(os.environ):
                os.environ.pop('BOOKSYS_SERIES_IDENTIFIED', None)
                if setting is not None:
                    os.environ['BOOKSYS_SERIES_IDENTIFIED'] = setting

                item = asset('19', '19')
                item['work_result'] = {'status': 'review', 'work': {}}
                state = {'assets': {ASSET: item}}
                with patch('library.series_evidence.query', return_value=[RECORD]):
                    apply(state, ASSET, None)

                self.assertEqual(item['work_result']['status'], status)
                self.assertEqual(projection(state, ASSET)['target'].split('/')[0], destination)

    def test_only_a_b_or_c_proves_number(self):
        for label, item, originals, record, rule in (
            ('A', asset('019', 'XIX'), [], RECORD, ['A']),
            ('B', asset('19'), ['Asterix T19.cbz'], RECORD, ['B']),
            ('C', asset(None, code='2-7234-9946-4'), [], RECORD, ['C']),
            ('two title matches do not prove volume', asset('19'), [], RECORD, []),
            ('page and filename disagree', asset('19', '19'), ['Asterix T9.cbz'], RECORD, []),
            ('page and edition disagree', asset('19', '19', code=ISBN), [],
             {**RECORD, 'edition_number': '9'}, []),
            ('unbound edition', asset(None, code=ISBN), [], {**RECORD, 'isbns': []}, []),
        ):
            with self.subTest(label=label):
                result = decide(item, originals, [record], family='BD')
                self.assertEqual(result['status'], 'series_identified' if rule else 'review', result)
                if rule:
                    self.assertEqual(result['series_proof']['checks'], rule)
                    self.assertEqual(result['work']['number'], '19')

    def test_bnf_alone_does_not_qualify_an_adult_series(self):
        item = asset('19', '19')
        self.assertEqual(decide(item, [], [RECORD], family='BD_X18')['status'], 'review')
        independent = {**RECORD, 'source': 'googlebooks', 'ref': 'another'}
        self.assertEqual(decide(item, [], [RECORD, independent], family='BD_X18')['status'],
                         'series_identified')

    def test_collection_number_cannot_hide_a_different_printed_work_title(self):
        item = asset('7', series='Example Collection')
        item['printed']['pages'][0]['fields'].update(title='First Story', authors=[], publisher=None)
        record = {**RECORD, 'series': 'Example Collection', 'title': 'Second Story',
                  'number': '7', 'edition_number': '', 'isbns': []}
        decision = decide(item, ['First Story T07.cbz'], [record], family='BD')
        self.assertEqual(decision['status'], 'review')
        self.assertEqual(decision['reason_code'], 'series_proof_conflict')

    def test_same_series_name_and_number_do_not_override_conflicting_credits(self):
        item = asset('2', series='Example Comic')
        item['printed']['pages'][0]['fields'].update(title=None, authors=['Kelly'], publisher='Marvel')
        record = {**RECORD, 'series': 'Example Comic', 'title': 'Second Run', 'number': '2',
                  'authors': ['Zeb Wells'], 'publisher': 'Panini Comics', 'isbns': []}
        decision = decide(item, ['Example Comic T02.cbz'], [record], family='BD')
        self.assertEqual(decision['status'], 'review')
        self.assertEqual(decision['reason_code'], 'series_proof_conflict')

    def test_us_comics_remain_in_review_even_with_exact_edition_proof(self):
        item = asset('19', '19', code=ISBN)
        proven = decide(item, [], [RECORD], family='BD')
        self.assertEqual(proven['status'], 'series_identified')
        self.assertEqual(decide(item, [], [RECORD], family='Comics')['status'], 'review')

        item['origins'] = ['us', 'bd']
        item['work_result'] = {'status': 'review', 'work': {}}
        state = {'assets': {ASSET: item}, 'origins': {'us': {'family': 'Comics'}, 'bd': {'family': 'BD'}}}
        with patch.dict(os.environ, {'BOOKSYS_SERIES_IDENTIFIED': '1'}):
            apply(state, ASSET, None, previous={**proven, 'work': {**proven['work'], 'family': 'Comics'}})
        self.assertEqual(item['work_result'], {'status': 'review', 'work': {}})

    def test_conflicting_valid_isbns_and_unproven_standalone_stay_in_review(self):
        item = asset(None, None, code=ISBN)
        item['printed']['pages'][1]['fields']['isbn_visible'] = ['9782351801390']
        conflict = {**RECORD, 'isbns': ['9782351801390'], 'edition_number': '9'}
        self.assertEqual(decide(item, [], [RECORD, conflict], family='BD')['reason_code'], 'series_proof_conflict')
        standalone = {**RECORD, 'series': '', 'number': '', 'edition_number': '', 'isbns': []}
        unnumbered = decide(asset(None, series=''), [], [standalone], family='BD')
        self.assertEqual((unnumbered['status'], unnumbered['work']['number']), ('series_identified', ''))
        self.assertEqual(decide(asset('19', series=''), [], [standalone], family='BD')['status'], 'review')

    def test_series_copy_uses_volume_folder_and_only_proven_fields(self):
        item = asset('19', '19')
        item['work_result'] = decide(item, [], [RECORD], family='BD')
        desired = projection({'assets': {ASSET: item}}, ASSET)
        self.assertEqual(desired['target'].split('/')[:4], ['classified', 'BD', 'Asterix', '19'])
        xml = ElementTree.fromstring(publication_comicinfo(item, desired, ASSET))
        self.assertEqual((xml.findtext('Series'), xml.findtext('Number'), xml.findtext('Writer'),
                          xml.findtext('Publisher'), xml.findtext('Web')),
                         ('Asterix', '19', 'René Goscinny', 'Dargaud', None))

    def test_extracts_only_explicit_edition_volume(self):
        sru = '''<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
        <numberOfRecords>1</numberOfRecords><records><record><recordData>
        <record xmlns="info:lc/xmlns/marcxchange-v2" id="ark:/12148/cb123" format="UNIMARC" type="Bibliographic">
        <datafield tag="010"><subfield code="a">2-7234-9946-4</subfield></datafield>
        <datafield tag="200"><subfield code="a">Le devin</subfield><subfield code="b">Texte imprimé</subfield></datafield>
        <datafield tag="225"><subfield code="a">Asterix</subfield><subfield code="v">14</subfield></datafield>
        <datafield tag="461"><subfield code="t">Asterix</subfield><subfield code="v">19</subfield></datafield>
        </record></recordData></record></records></searchRetrieveResponse>'''
        bnf, = parse_sru(sru, 'date', exact=ISBN)
        self.assertEqual((bnf['series'], bnf['edition_number'], bnf['isbns']), ('Asterix', '19', [ISBN]))
        google, = parse_google({'items': [{'id': 'id1', 'volumeInfo': {'title': 'Asterix Tome 19',
            'language': 'fr', 'industryIdentifiers': [{'type': 'ISBN_13', 'identifier': ISBN}]}}]}, 'date', exact=ISBN)
        self.assertEqual((google['series'], google['edition_number'], google['isbns']), ('Asterix', '19', [ISBN]))

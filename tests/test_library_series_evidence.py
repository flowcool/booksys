import os
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from library.admission import projection, publication_comicinfo
from library.bnf import parse_bnf
from library.codec import decode, encode
from library.file_evidence import printed_evidence
from library.series_evidence import apply, decide
from library.series_catalogue import parse_sru, parse_google


ASSET = 'd' * 64
ISBN = '9782723499460'
RECORD = {'source': 'bnf', 'ref': 'ark:/12148/cb1234', 'series': 'Asterix',
          'title': 'Le devin', 'number': '19', 'authors': ['René Goscinny'],
          'publisher': 'Dargaud', 'isbns': [ISBN], 'edition_number': '19'}
SRU = '''<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
<numberOfRecords>1</numberOfRecords><records><record><recordData>
<record xmlns="info:lc/xmlns/marcxchange-v2" id="ark:/12148/cb123" format="UNIMARC" type="Bibliographic">
<datafield tag="010"><subfield code="a">2-7234-9946-4</subfield></datafield>
<datafield tag="200"><subfield code="a">Le devin</subfield><subfield code="b">Texte imprimé</subfield></datafield>
<datafield tag="225"><subfield code="a">Asterix</subfield><subfield code="v">14</subfield></datafield>
<datafield tag="461"><subfield code="t">Asterix</subfield><subfield code="v">19</subfield></datafield>
</record></recordData></record></records></searchRetrieveResponse>'''


def asset(*numbers, series='Asterix', code=None, key=ASSET):
    rows = []
    for page, number in enumerate(numbers, 1):
        fields = {'series': series, 'title': 'Le devin', 'volume_number': number,
                  'authors': ['René Goscinny'], 'publisher': 'Dargaud', 'confidence': .95,
                  'page_role': 'cover', 'isbn_visible': [code] if code and page == 1 else []}
        rows.append({'page': page, 'source_sha256': str(page), 'fields': fields})
    return {'sha256': key, 'printed': printed_evidence(key, {}, rows)}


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

    def test_reviewed_adult_series_family_survives_reconsideration(self):
        item = asset('19', '19', series='Example Series')
        record = {**RECORD, 'series': 'Example Series', 'url': 'https://catalogue.bnf.fr/example'}
        previous = decide(item, [], [record], family='Unknown family')
        previous['work'].update(family='BD_X18', adult=True)
        assertions = [{'field': 'family', 'value': 'Manga', 'source': 'catalogue',
                       'url': 'https://example.org/catalogue'},
                      {'field': 'adult', 'value': True, 'source': 'publisher',
                       'url': 'https://example.org/publisher'}]
        previous['classification'] = {'family': 'Manga', 'adult': True,
                                      'provenance': assertions, 'field_conflicts': {}}
        item['origins'] = ['o']
        state = {'assets': {ASSET: item}, 'origins': {'o': {'path': 'Example Series T19.cbz'}}}
        with patch.dict(os.environ, {'BOOKSYS_SERIES_IDENTIFIED': '1'}):
            for rows in ([record], []):
                with self.subTest(fresh=bool(rows)), patch('library.series_evidence.query', return_value=rows):
                    item['work_result'] = {'status': 'review', 'work': {}}
                    apply(state, ASSET, None, previous=previous)
                    result = item['work_result']
                    self.assertEqual(result['status'], 'series_identified')
                    self.assertEqual(result['work']['family'], 'BD_X18')
                    self.assertIs(result['work']['adult'], True)
                    self.assertEqual(result['classification']['family'], 'Manga')
                    self.assertEqual(result['classification']['provenance'], assertions)

            # The current origin family can conflict even when bibliographic records have no family field.
            state['origins']['o']['family'] = 'BD'
            prior = previous
            for _ in range(2):
                item['work_result'] = {'status': 'review', 'work': {}}
                with patch('library.series_evidence.query', return_value=[record]):
                    apply(state, ASSET, None, previous=prior)
                prior = item['work_result']
                self.assertEqual(set(prior['field_conflicts']), {'family'})
            # Adding a Manga origin leaves the existing contrary BD hint unresolved.
            item['origins'].append('m')
            state['origins']['m'] = {'path': 'Example Series T19.cbz', 'family': 'Manga'}
            item['work_result'] = {'status': 'review', 'work': {}}
            with patch('library.series_evidence.query', return_value=[record]):
                apply(state, ASSET, None, previous=prior)
            prior = item['work_result']
            self.assertEqual(set(prior['field_conflicts']), {'family'})
            state['origins']['o']['family'] = 'Manga'
            item['work_result'] = {'status': 'review', 'work': {}}
            with patch('library.series_evidence.query', return_value=[record]):
                apply(state, ASSET, None, previous=prior)
            self.assertEqual(item['work_result']['field_conflicts'], {})
            self.assertEqual(item['work_result']['work']['family'], 'BD_X18')

            # The next qualified family or adult contradiction must reach the existing hold guards.
            item['origins'].remove('m')
            item['work_result'] = {'status': 'review', 'work': {}}
            state['origins']['o']['family'] = 'BD'
            with patch('library.series_evidence.query', return_value=[{**record, 'family': 'BD', 'adult': False}]):
                apply(state, ASSET, None, previous=previous)
            result = item['work_result']
            self.assertEqual(result['work']['family'], 'BD')
            self.assertNotIn('adult', result['work'])
            self.assertEqual(set(result['field_conflicts']), {'family', 'adult'})

            for rows in ([{**record, 'family': 'BD', 'adult': False}], [], [record]):
                with patch('library.series_evidence.query', return_value=rows):
                    prior = result
                    item['work_result'] = {'status': 'review', 'work': {}}
                    apply(state, ASSET, None, previous=prior)
                    result = item['work_result']
                    self.assertEqual(set(result['field_conflicts']), {'family', 'adult'})

            state['origins']['o']['family'] = 'Manga'
            with patch('library.series_evidence.query', return_value=[{**record, 'family': 'Manga', 'adult': True}]):
                prior = result
                item['work_result'] = {'status': 'review', 'work': {}}
                apply(state, ASSET, None, previous=prior)
            result = item['work_result']
            self.assertEqual(result['field_conflicts'], {})
            self.assertEqual(result['work']['family'], 'BD_X18')
            self.assertIs(result['work']['adult'], True)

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
                    self.assertEqual(decode(encode(result)), result)

    def test_bnf_alone_does_not_qualify_an_adult_series(self):
        item = asset('19', '19')
        self.assertEqual(decide(item, [], [RECORD], family='BD_X18')['status'], 'review')
        independent = {**RECORD, 'source': 'googlebooks', 'ref': 'another'}
        self.assertEqual(decide(item, [], [RECORD, independent], family='BD_X18')['status'],
                         'series_identified')

    def test_short_adult_channel_needs_an_exact_folder_or_signature(self):
        from library.series_evidence import original_context

        with (patch('library.series_evidence.SCOPES', {'BD': (101, None)}),
              patch('library.series_evidence.ADULT_SCOPES', ('BD',))):
            for path, adult in (
                ('telegram-archive/BD/1_Example.cbz', True),
                ('telegram-archive/BDPlus/1_Example.cbz', False),
                ('books/BD/Example.cbz', False),
                ('books/Album BD.cbz', False),
                ('books/Album @BDPlus.cbz', False),
                ('books/Album @BD extra.cbz', False),
                ('books/Folder @BD/Album.cbz', False),
                ('books/Album @BD.cbz', True),
                ('books/Album [@BD].cbz', True),
            ):
                with self.subTest(path=path):
                    origin = {'path': path}
                    state = {'assets': {'a': {'origins': ['o']}}, 'origins': {'o': origin}}
                    self.assertEqual(original_context(state, 'a')[1] == 'BD_X18', adult)
                    origin['telegram'] = {'channel': 101, 'topic': 23}
                    self.assertNotEqual(original_context(state, 'a')[1], 'BD_X18')

    def test_adult_telegram_scopes_require_independent_series_evidence(self):
        for scope, peer in (('BD_X18', 1235693416), ('Hentais_Scans_World', 1645254779),
                            ('BD_Adults', 2379919217)):
            with self.subTest(scope=scope):
                item = asset('19', '19')
                item['origins'] = ['o']
                item['work_result'] = {'status': 'review', 'work': {}}
                path = f'telegram-archive/{scope}/1_Asterix.cbz'
                state = {'assets': {ASSET: item}, 'origins': {'o': {
                    'path': path, 'source': 'external:' + path,
                    'telegram': {'channel': peer, 'topic': None, 'message': 1}}}}
                with patch.dict(os.environ, {'BOOKSYS_SERIES_IDENTIFIED': '1'}), patch(
                        'library.series_evidence.query',
                        side_effect=lambda _, provider, *args, **kwargs: [RECORD] if provider == 'bnf' else []):
                    apply(state, ASSET, None)
                self.assertEqual(item['work_result']['status'], 'review')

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
        bnf, = parse_sru(SRU, 'date', exact=ISBN)
        self.assertEqual((bnf['series'], bnf['edition_number'], bnf['isbns']), ('Asterix', '19', [ISBN]))
        google, = parse_google({'items': [{'id': 'id1', 'volumeInfo': {'title': 'Asterix Tome 19',
            'language': 'fr', 'industryIdentifiers': [{'type': 'ISBN_13', 'identifier': ISBN}]}}]}, 'date', exact=ISBN)
        self.assertEqual((google['series'], google['edition_number'], google['isbns']), ('Asterix', '19', [ISBN]))

    def test_exact_bnf_edition_uses_the_linked_series_over_the_collection(self) -> None:
        response = '''<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
<numberOfRecords>1</numberOfRecords><records><record><recordData>
<record xmlns="info:lc/xmlns/marcxchange-v2" id="ark:/12148/cb000001" format="UNIMARC" type="Bibliographic">
<datafield tag="073"><subfield code="a">9780000000002</subfield></datafield>
<datafield tag="200"><subfield code="a">Les patrouilles du ciel</subfield><subfield code="h">24</subfield>
<subfield code="b">Texte imprimé</subfield></datafield>
<datafield tag="225"><subfield code="a">Collection Illustrés du soir</subfield></datafield>
<datafield tag="461"><subfield code="0">000002</subfield><subfield code="t">Les patrouilles du ciel</subfield>
<subfield code="v">24</subfield></datafield>
</record></recordData></record></records></searchRetrieveResponse>'''
        edition = parse_bnf(response, '9780000000002', 'https://catalogue.bnf.fr/api/SRU', 'date')
        self.assertEqual((edition['series'], edition['number'], edition['work_ref']),
                         ('Les patrouilles du ciel', '24', 'series:000002:volume:24'))


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class SeriesMetadataRecoveryTests(unittest.TestCase):
    def test_rearmed_metadata_task_stores_and_publishes_numbered_series_proof(self):
        from library.business_stages import BusinessStages
        from library.metadata import Providers
        from library.stage_model import METHODS
        from library.work_actor import WorkActor
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        at = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
        retry_at = at + timedelta(minutes=5)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog, reception, original, key = setup_library(root, self)
            original_before = original.read_bytes()
            state = catalog.result_set('identify', {'assets': [key]})
            state['assets'][key].update(asset('19', '19', key=key))
            origin, = state['assets'][key]['origins']
            state['origins'][origin]['family'] = 'BD'
            catalog.save(state, expected=state['revision'])
            store = catalog.backend()
            database = store._database
            WorkItems.upgrade(database)
            queue = WorkItems(database, max_attempts={'metadata': 1})
            self.addCleanup(queue.close)
            queue.add('metadata', key, input_rev='revision', method=METHODS['metadata'], now=at)
            first = queue.claim('metadata', 'metadata', now=at)
            self.assertIsNotNone(first)
            failure = 'invalid_content exception_type=Exception Invalid content'
            queue.retry(first, failure, timedelta(minutes=5), now=at)
            self.assertEqual(queue.counts('metadata')['metadata']['failed'], 1)

            def fetch(url):
                if urlsplit(url).hostname == 'catalogue.bnf.fr':
                    return 200, SRU
                return 404, ''

            with patch('library.bdnex.configured_client', return_value=None), \
                 patch('booksys_core.network_admission.configured_budget', return_value=None):
                providers = Providers(catalog.directory / 'provider-cache', fetch=fetch, interval=0)
            library = root / 'library'
            stages = BusinessStages(catalog, reception, library, providers, isolated=True)

            def execute(task, now):
                return stages.execute(task, now=now)

            metadata = WorkActor(store, queue, 'metadata', execute)
            self.assertEqual(metadata.step(now=retry_at), 'idle')
            with database.connection(write=True) as db:
                # Match the state reset of the operator's guarded requeue.
                updated = db.execute(
                    "UPDATE work_items SET state='ready', state_at=%s, next_at=%s, attempts=0, "
                    "last_error='', wait_reason='', claimed_by=NULL, claimed_at=NULL, completed_at=NULL "
                    "WHERE stage='metadata' AND item=%s AND state='failed' AND last_error=%s RETURNING item",
                    (retry_at, retry_at, key, failure),
                ).fetchone()
            self.assertEqual(updated, (key,))
            with patch.dict(os.environ, {'BOOKSYS_SERIES_IDENTIFIED': '1',
                                         'BOOKSYS_WORK_STAGES': 'metadata,copies,evidence'}):
                self.assertEqual(metadata.step(now=retry_at), 'done')
                self.assertEqual(queue.counts('metadata')['metadata']['done'], 1)
                result = catalog.get('assets', key)['work_result']
                self.assertEqual(result['status'], 'series_identified')
                self.assertEqual(result['series_proof']['checks'], ['A'])
                self.assertEqual(result['series_proof']['page_numbers'], [['19', 1, '1'], ['19', 2, '2']])
                self.assertEqual(queue.counts('copies')['copies']['ready'], 1)

                copies = WorkActor(store, queue, 'copies', execute)
                self.assertEqual(copies.step(now=retry_at), 'done')
            self.assertEqual(queue.counts('copies')['copies']['done'], 1)
            admission = catalog.get('assets', key)['admission']
            self.assertEqual(admission['status'], 'classified')
            self.assertEqual(Path(admission['target']).parts[:4], ('classified', 'BD', 'Asterix', '19'))
            with zipfile.ZipFile(library / admission['target'] / 'book.cbz') as book:
                xml = ElementTree.fromstring(book.read('ComicInfo.xml'))
            self.assertEqual((xml.findtext('Series'), xml.findtext('Number')), ('Asterix', '19'))
            self.assertEqual(original.read_bytes(), original_before)

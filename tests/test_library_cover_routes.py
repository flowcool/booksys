"""Actual automatic entry points must reach the common cover finalizer."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import Mock, patch

from library.metadata import Providers, prepare_enrichment
from library.work_enrichment import apply_bdnex_decision, enrich_work
from library.french_metadata import DiscoveryResult, ReferenceCandidate
import test_library_cover_guard as guard_tests


class CoverRouteTests(unittest.TestCase):
    def setup_route(self):
        state, row, proposal = guard_tests.CoverGuardTests().fixture()
        row['provenance'] = {'method': 'bdnex-sitemap-1'}
        row['score'] = 94
        row.pop('cover_binding')
        url = row['url']
        html = (f'<link rel="canonical" href="{url}"><h1><a>Series</a></h1>'
                '<meta itemprop="name" content="Series - Informative Album">'
                '<meta itemprop="alternativeheadline" content="Tome 2">'
                '<img itemprop="image" src="https://www.bedetheque.com/media/123.jpg">')
        class Public:
            bdnex = None
            def __init__(self):
                self.events = []
            def get(self, requested):
                return {'status': 'ok', 'body': 'User-agent: *\nAllow: /' if requested.endswith('robots.txt') else html,
                        'retrieved_at': '2026-11-22T00:00:00+00:00'}
            def discover(self, *a, **kw):
                return {}
            def resolve_discovery(self, *a):
                return []
        return state, row, Public()

    def test_cover_exempt_identity_survives_an_unavailable_album_cache(self):
        from datetime import datetime, timezone

        from library.metadata import search
        from library.postgres import CommitUnknown, StatementDeadline, StorageUnavailable
        from library.primitives import LibraryError

        state, row, providers = self.setup_route()
        key = 'a' * 64
        state['assets'][key]['origins'] = ['o']
        state['origins']['o'] = {'sha256': key, 'path': 'Series T02 Informative Album.cbz'}
        row['family'] = 'BD'
        providers.bdnex = SimpleNamespace(match=lambda *a, **kw: {'status': 'ok', 'candidates': [row]})
        providers.get = Mock(side_effect=AssertionError('A blocked album cache must not trigger a request'))
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
        at = datetime(2026, 12, 29, tzinfo=timezone.utc)
        for error in (StorageUnavailable('storage_busy'), StatementDeadline('Cache read timed out')):
            with self.subTest(error=type(error).__name__):
                providers.cached_page = Mock(side_effect=error)
                found, outcome = search(snapshot, key, providers, [], now=at)
                result = found['assets'][key]['work_result']
                self.assertEqual(outcome.outcome, 'done')
                self.assertEqual(result['status'], 'identified')
                self.assertEqual(result['work']['number'], '2')
                self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'unavailable'}])
                providers.get.assert_not_called()
            with self.subTest(error=type(error).__name__, after_cache_miss=True):
                providers.cached_page = Mock(return_value={'status': 'no_match'})
                with patch.object(providers, 'get', side_effect=error):
                    found, outcome = search(snapshot, key, providers, [], now=at)
                result = found['assets'][key]['work_result']
                self.assertEqual(outcome.outcome, 'done')
                self.assertEqual(result['status'], 'identified')
                self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'unavailable'}])
        providers.cached_page = Mock(return_value={'status': 'no_match'})
        with patch.object(providers, 'get', side_effect=LibraryError('processing_lock_busy')):
            found, outcome = search(snapshot, key, providers, [], now=at)
        self.assertEqual(outcome.outcome, 'done')
        self.assertEqual(found['assets'][key]['work_result']['status'], 'identified')
        for error in (CommitUnknown('commit_unresolved'), LibraryError('Stale acting attempt'),
                      StorageUnavailable('Storage exhausted', reason='disk_full')):
            with self.subTest(error=str(error)), self.assertRaisesRegex(type(error), str(error)):
                providers.cached_page = Mock(side_effect=error)
                search(snapshot, key, providers, [], now=at)

    def test_cover_exempt_identity_keeps_series_family_recovery(self):
        from datetime import datetime, timezone

        from library.business_stages import BusinessStages
        from library.stage_model import METHODS, Obligation, Task

        state, row, providers = self.setup_route()
        key = 'a' * 64
        state['assets'][key].update(status='validated', origins=['o'])
        state['origins']['o'] = {'sha256': key, 'path': 'Series T02 Informative Album.cbz', 'availability': 'validated'}
        providers.bdnex = SimpleNamespace(match=lambda *a, **kw: {'status': 'ok', 'candidates': [row]})
        at = datetime(2026, 12, 29, tzinfo=timezone.utc)
        series_url = 'https://www.bedetheque.com/serie-42-BD-Series.html'
        original_get = providers.get

        def get(url):
            if url == series_url:
                failure = {'status': 'unavailable', 'http_status': 503, 'dependency': 'www.bedetheque.com',
                           'retrieved_at': at.isoformat()}
                providers.events.append(failure)
                return failure
            response = original_get(url)
            return {**response, 'body': response['body'].replace('<a>Series', f'<a href="{series_url}">Series')}

        providers.get = get
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state), prepare=lambda s: s)
        obligation = Obligation('metadata', key, 'first', METHODS['metadata'])
        task = Task(obligation.key, 'metadata', key, 'first', METHODS['metadata'], None, at.isoformat())
        step = BusinessStages(snapshot, Path('/unused'), Path('/unused'), providers).execute(task, now=at)
        asset = step.prepared['assets'][key]
        self.assertEqual(asset['work_result']['status'], 'identified')
        self.assertIsNone(asset['work_result']['work']['family'])
        self.assertEqual(step.outcome, 'retry')
        self.assertEqual(asset['stage_metadata']['failed_dependencies'], {'www.bedetheque.com': at.timestamp()})
        self.assertIn('metadata', [item.stage for item in step.successors])

    def test_cover_exempt_album_uses_available_metadata_in_the_cbz(self):
        from datetime import datetime, timezone
        from xml.etree import ElementTree

        from library.admission import projection, publication_comicinfo
        from library.metadata import search
        from library.primitives import digest

        state, row, _ = self.setup_route()
        key = 'a' * 64
        state['assets'][key]['embedded']['Title'] = 'Informative Album'
        state['assets'][key]['origins'] = ['o']
        state['origins']['o'] = {'sha256': key, 'path': 'Series.cbz'}
        row.pop('author')
        row.pop('contributors')
        url = row['url']
        policy = 'https://www.bedetheque.com/robots.txt'
        body = (f'<link rel="canonical" href="{url}">'
                '<h1><a href="/serie-42-BD-Series.html">Series</a></h1>'
                '<meta itemprop="name" content="Series - Informative album">'
                '<meta itemprop="alternativeheadline" content="Tome 2">'
                '<meta itemprop="datePublished" content="2022-04-03">'
                '<meta itemprop="genre" content="Franco-Belge - Adventure">'
                '<span itemprop="description">A short summary.</span>'
                '<span itemprop="publisher">Sample Press</span>'
                '<div class="liste-auteurs"><span><a>Sample Writer</a><small>Scénario</small></span>'
                '<span><a>Sample Artist</a><small>Dessin</small></span></div>')
        response = {'status': 'ok', 'candidates': [row], 'decision': {'status': 'selected',
                    'reason': 'strong', 'edition_ref': row['edition_ref']}}
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
        now = datetime(2026, 11, 22, tzinfo=timezone.utc)
        description = {'Summary': 'A short summary.', 'Year': '2022', 'Month': '4', 'Day': '3',
                       'Publisher': 'Sample Press', 'Writer': 'Sample Writer', 'Penciller': 'Sample Artist',
                       'Genre': 'Adventure'}
        for case, page_status, requested in (
            ('cached', 'parsed', []),
            ('cache miss', 'parsed', [policy, url]),
            ('edition conflict', 'parsed', [policy, url]),
            ('unavailable', 'unavailable', [policy, url]),
            ('budget exhausted', 'unavailable', [policy]),
            ('wrong reference', 'album_identity_mismatch', [policy, url]),
            ('wrong title', 'album_identity_mismatch', [policy, url]),
            ('wrong series', 'album_identity_mismatch', [policy, url]),
            ('wrong number', 'album_identity_mismatch', [policy, url]),
        ):
            with self.subTest(case=case):
                page = {'wrong reference': body.replace('123.html', '456.html'),
                        'wrong title': body.replace('Informative album', 'Different album'),
                        'wrong series': body.replace('>Series<', '>Other series<'),
                        'wrong number': body.replace('Tome 2', 'Tome 3'),
                        'edition conflict': body + '<dl class="bdt-sheet--compact">'
                        '<dt>Identifiant</dt><dd>456</dd><dt>Editeur</dt><dd>Other Press</dd></dl>',
                        }.get(case, body)
                fetch = Mock(side_effect={policy: (200, 'User-agent: *\nAllow: /'),
                                          url: (503, '') if case == 'unavailable' else (200, page)}.__getitem__)
                retained = {url: {'status': 'ok', 'body': page, 'expires': 0, 'retrieved_at': now.isoformat()}}
                cache = Mock()
                cache.get.side_effect = (retained if case == 'cached' else {}).get
                budget = {'cached': 0, 'budget exhausted': 1}.get(case, 2)
                with (patch('library.operational_state.ProviderCache', return_value=cache),
                      patch('booksys_core.network_admission.configured_budget', return_value=None),
                      patch('library.bdnex.configured_client', return_value=SimpleNamespace(match=lambda *a, **kw: response)),
                      patch('library.metadata.time.sleep')):
                    providers = Providers(Path('cache'), fetch=fetch, binary_fetch=self.fail, budget=budget)
                    found, outcome = search(snapshot, key, providers, [], now=now)
                self.assertEqual([call.args[0] for call in fetch.call_args_list], requested)
                self.assertEqual(providers.budget, budget - len(requested))
                asset = found['assets'][key]
                result = asset['work_result']
                self.assertEqual(outcome.outcome, 'done')
                self.assertEqual(result['status'], 'identified')
                self.assertEqual(result['evidence']['cover_confirmation']['result'], 'exempt')
                self.assertEqual(result['exact_page_attempts'], [{'edition_ref': row['edition_ref'], 'status': page_status}])
                if page_status == 'album_identity_mismatch':
                    self.assertEqual(result['attempts'][0]['page_digest'], digest(page))
                root = ElementTree.fromstring(publication_comicinfo(asset, projection(found, key), key))
                self.assertEqual([root.findtext(tag) for tag in ('Title', 'Series', 'Number')],
                                 ['Informative Album', 'Series', '2'])
                exported = {tag: root.findtext(tag) for tag in description}
                if case == 'edition conflict':
                    self.assertIn('publisher', result['field_conflicts'])
                    self.assertEqual(exported, {**dict.fromkeys(description),
                                                'Summary': 'A short summary.', 'Genre': 'Adventure'})
                else:
                    self.assertEqual(exported, description if page_status == 'parsed' else dict.fromkeys(description))

    def test_numbered_comicinfo_title_requires_an_agreeing_issue(self):
        from bdnex_service.engine import Engine

        state, row, providers = self.setup_route()
        key = 'a'*64
        state['assets'][key]['embedded']['Title'] = 'Tome 02 - Informative Album'
        state['assets'][key]['origins'] = ['o']
        state['origins']['o'] = {'sha256': key, 'path': 'Series.cbz'}
        row['score'] = 83
        other = {**row, 'edition_ref': '124', 'number': '3', 'score': 85}
        engine = Engine.__new__(Engine)
        engine.numbered = {'2': [('Series', '123')], '3': [('Series', '124')]}
        candidates = [other, row]

        def match(*args, identity=None):
            response = {'status': 'ok', 'candidates': candidates}
            if identity is not None:
                response['decision'] = engine.decide(candidates, identity)
            return response

        providers.bdnex = SimpleNamespace(match=match)
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
        with patch('library.work_enrichment.discover', return_value=DiscoveryResult('no_candidate')):
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'parsed'}])
            self.assertEqual(result['status'], 'identified')
            self.assertEqual(result['work']['title'], 'Informative Album')
            self.assertEqual(result['candidate_concordance']['mode'], 'cov')
            embedded = state['assets'][key]['embedded']
            self.assertEqual(embedded['Title'], 'Tome 02 - Informative Album')
            self.assertEqual(result['evidence']['provenance']['title'][0]['raw_value'], embedded['Title'])

            embedded['Title'] = 'Tome 03 - Informative Album'
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(result['exact_page_attempts'], [])
            self.assertEqual(result['status'], 'no_match')

            embedded['Title'] = 'Tome 02 - T03'
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(result['evidence']['title'], 'Tome 02 - T03')

            embedded['Title'] = 'Tome 02 - Informative Album'
            embedded.pop('Number')
            source = 'https://www7.bookys-ebooks.com/bandes-dessinees/1-series'
            state['origins']['o']['source'] = source
            state['assets'][key]['captured_hints'] = {source: {'title': 'Series T02'}}
            for hints in ({}, state['assets'][key]['captured_hints']):
                with self.subTest(captured_issue=bool(hints)):
                    state['assets'][key]['captured_hints'] = hints
                    result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
                    self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'parsed'}])
                    self.assertEqual(result['status'], 'identified')
                    self.assertEqual(result['candidate_concordance']['mode'], 'cov')

    def test_unique_numbered_proposal_hydrates_one_album_before_confirmation(self):
        from bdnex_service.engine import Engine
        from library.bdnex_protocol import validate_decision

        state, row, providers = self.setup_route()
        key = 'a'*64
        asset = state['assets'][key]
        asset['origins'] = ['o']
        state['origins']['o'] = {'sha256': key, 'path': 'Series T02.cbz'}
        row.update(score=83, url='https://www.bedetheque.com/BD-Series-Number-2-123.html', family='BD')
        engine = Engine.__new__(Engine)
        engine.numbered = {}
        other = {**row, 'edition_ref': '124', 'url': 'https://www.bedetheque.com/BD-Other-124.html',
                 'series': 'Other Series'}
        candidates = [row, other]
        pages = []
        title = 'Informative Album'
        reference_url = row['url']

        def get(url):
            if url.endswith('/robots.txt'):
                return {'status': 'ok', 'body': 'User-agent: *\nAllow: /'}
            pages.append(url)
            return {'status': 'ok', 'retrieved_at': '2026-11-22T00:00:00+00:00', 'body': (
                f'<link rel="canonical" href="{reference_url}"><h1><a>Series</a></h1>'
                f'<meta itemprop="name" content="Series - {title}">'
                '<meta itemprop="alternativeheadline" content="Tome 2">'
                '<img itemprop="image" src="https://www.bedetheque.com/media/123.jpg">')}

        def match(*args, identity=None):
            decision = engine.decide(candidates, identity or {})
            validate_decision(decision, candidates)
            return {'status': 'ok', 'candidates': candidates, 'decision': decision}

        providers.get = get
        providers.bdnex = SimpleNamespace(match=match)
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
        with patch('library.work_enrichment.discover', return_value=DiscoveryResult('no_candidate')):
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(pages, [row['url']])
            self.assertEqual(result['bdnex_decision'], {
                'status': 'proposed', 'reason': 'unique_agreement', 'edition_ref': '123',
            })
            self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'parsed'}])
            self.assertEqual(result['status'], 'review')
            self.assertEqual(result['reason_code'], 'cover_archive_unavailable')

            asset['embedded'] = {'Title': title, 'Number': '2'}
            candidates[:] = [row, {**other, 'title': 'Other Album'}]
            pages.clear()
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(pages, [row['url']])
            self.assertEqual(result['status'], 'identified')
            self.assertEqual(result['candidate_concordance']['mode'], 'cov')

            title = 'Conflicting Album'
            pages.clear()
            result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
            self.assertEqual(pages, [row['url']])
            self.assertEqual(result['status'], 'identified')
            self.assertEqual(result['candidate_concordance']['mode'], 'cov')
            self.assertEqual(result['exact_page_attempts'], [{'edition_ref': '123', 'status': 'album_identity_mismatch'}])

            for label, embedded, row_changes, expected in (
                ('ambiguous', {'Series': 'Series', 'Number': '2'}, {'series': 'Series'}, 'review'),
                ('dated', {'Series': 'Series', 'Number': '2'}, {'series': 'Series 2011'}, 'review'),
                ('wrong number', {'Series': 'Series', 'Number': '3'}, {'series': 'Series'}, 'review'),
                ('title veto', {'Series': 'Series', 'Number': '2', 'Title': 'Other Title'},
                 {'series': 'Series'}, 'no_match'),
            ):
                with self.subTest(label=label):
                    asset['embedded'] = embedded
                    candidates[:] = [{**row, **row_changes}, {**other, **row_changes, 'title': 'Other Album'}] if label == 'ambiguous' else [
                        {**row, **row_changes}, other]
                    pages.clear()
                    result = prepare_enrichment(snapshot, key, providers, [])['assets'][key]['work_result']
                    self.assertEqual(pages, [row['url']] if label == 'dated' else [])
                    self.assertEqual(result['status'], expected)

    def test_dated_unique_needs_a_cover_even_when_title_or_web_agrees(self):
        from bdnex_service.engine import Engine
        from library.bdnex import identity_for
        from library.bdnex_protocol import validate_decision
        from library.cover_confirmation import THRESHOLD
        from library.readers import READER_POLICY
        from tempfile import TemporaryDirectory
        from hashlib import sha256
        from zipfile import ZipFile

        state, row, providers = self.setup_route()
        row.update(series='Series 2011', score=99)
        key = 'a' * 64
        asset = state['assets'][key]
        asset['embedded'].update(Title=row['title'], Web=row['url'])
        original_get = providers.get
        providers.get = lambda url: {**original_get(url), 'body': original_get(url)['body'].replace(
            '<a>Series</a>', '<a>Series 2011</a>').replace('Series - Informative Album', 'Series 2011 - Informative Album')}
        engine = Engine.__new__(Engine)
        engine.numbered = {'2': [('Series-2011', '123')]}
        decision = engine.decide([row], identity_for(state, key))
        self.assertEqual(decision, {'status': 'proposed', 'reason': 'dated_unique', 'edition_ref': '123'})
        validate_decision(decision, [row])
        response = {'candidates': [row], 'decision': decision}

        apply_bdnex_decision(state, key, providers, response)
        self.assertEqual(asset['work_result']['reason_code'], 'cover_archive_unavailable')

        cover = guard_tests.encoded(guard_tests.texture())
        with TemporaryDirectory() as directory, patch('library.decode.WORK_ROOT', directory):
            path = Path(directory) / 'input.cbz'
            with ZipFile(path, 'w') as archive:
                archive.writestr('cover.png', cover)
            archive_hash = sha256(path.read_bytes()).hexdigest()
            state['assets'] = {archive_hash: asset}
            asset.update(sha256=archive_hash, reader_policy=READER_POLICY,
                         page_manifest=[{'name': 'cover.png', 'sha256': sha256(cover).hexdigest(), 'size': len(cover)}])
            providers.get_binary = lambda _: {'status': 'ok', 'body': guard_tests.encoded(guard_tests.texture(99))}
            apply_bdnex_decision(state, archive_hash, providers, response, cover_source=lambda: path)
            receipt = asset['work_result']['evidence']['cover_confirmation']
            self.assertEqual(asset['work_result']['status'], 'review')
            self.assertLess(receipt['score'], THRESHOLD)

            providers.get_binary = lambda _: {'status': 'ok', 'body': cover}
            apply_bdnex_decision(state, archive_hash, providers, response, cover_source=lambda: path)
            self.assertEqual(asset['work_result']['status'], 'identified')
            self.assertEqual(asset['work_result']['evidence']['cover_confirmation']['basis'], 'cover')

        asset['embedded']['Year'] = '1955'
        self.assertEqual(engine.decide([row], identity_for(state, archive_hash))['status'], 'review')
        asset['embedded'].pop('Year')
        asset['embedded']['Title'] = 'Conflicting Album'
        self.assertEqual(engine.decide([row], identity_for(state, archive_hash))['status'], 'review')
        asset['embedded'].pop('Title')
        engine.numbered['2'].append(('Series-1955', '999'))
        self.assertEqual(engine.decide([row], identity_for(state, archive_hash)), {
            'status': 'review', 'reason': 'dated_ambiguous',
        })

    def assert_guarded(self, state):
        result = state['assets']['a'*64]['work_result']
        self.assertEqual(result['status'], 'review', result)
        self.assertEqual(result['work'], {})
        self.assertIn('cover_confirmation', result['evidence'])
        self.assertNotIn('classification', result)
        return result

    def test_fresh_and_retained_strong_and_numbered_decisions(self):
        for reason in ('strong', 'numbered'):
            state, row, providers = self.setup_route()
            response = {'candidates': [row], 'decision': {'status': 'selected', 'reason': reason, 'edition_ref': '123'}}
            with self.subTest(reason=reason):
                self.assertTrue(apply_bdnex_decision(state, 'a'*64, providers, response))
                result = self.assert_guarded(state)
                # An old accepted result has no valid cover receipt.
                result.update(status='identified', work={'title': 'Informative Album'})
                result['evidence'].pop('cover_confirmation')
                apply_bdnex_decision(state, 'a'*64, providers, response)
                self.assert_guarded(state)

    def test_method_bump_makes_unresolved_asset_due_now(self):
        from datetime import datetime, timedelta, timezone
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages
        from library.stage_model import METHODS

        state, _, _ = self.setup_route()
        key = 'a'*64
        asset = state['assets'][key]
        asset.update(status='validated', origins=['o'], work_result={'status': 'review'},
                     printed={'status': 'ok', 'asset': key, 'pages': [
                         {'page': 1, 'fields': {'series': 'Printed series', 'confidence': .9}}]})
        state['origins']['o'] = {'availability': 'validated', 'sha256': key, 'path': 'Book.cbz'}
        at = datetime(2026, 11, 25, tzinfo=timezone.utc)
        asset['stage_metadata'] = {'method': 'metadata-step-v8', 'evidence': evidence_version(asset),
                                   'evaluation': 'prior', 'outcome': 'done',
                                   'next_at': (at + timedelta(days=7)).isoformat()}
        asset['identification_failures'] = {'count': 1}
        obligations = BusinessStages.obligations(state, key, now=at)
        metadata, = [item for item in obligations if item.stage == 'metadata']
        self.assertEqual((metadata.due_at, metadata.method), (at, METHODS['metadata']))
        # Completed work with the same input revision can stay closed in the queue.
        self.assertNotEqual(metadata.input_revision, 'prior')
        later, = [o for o in BusinessStages.obligations(state, key, now=at + timedelta(seconds=1))
                  if o.stage == 'metadata']
        self.assertEqual(later.input_revision, metadata.input_revision)
        asset['stage_metadata']['method'] = METHODS['metadata']
        self.assertNotIn('metadata', [o.stage for o in BusinessStages.obligations(state, key, now=at)])
        asset['stage_metadata']['evidence'] = 'older evidence'
        metadata, = [o for o in BusinessStages.obligations(state, key, now=at) if o.stage == 'metadata']
        self.assertEqual(metadata.due_at, at)
        self.assertNotEqual(metadata.input_revision, 'prior')

    def test_identified_album_uses_series_origin_only_for_missing_family(self) -> None:
        series_url = 'https://www.bedetheque.com/serie-42-BD-Series.html'
        retrieved_at = '2026-12-05T00:00:00+00:00'
        for existing, expected in ((None, 'BD'), ('Manga', 'Manga')):
            with self.subTest(existing=existing):
                state, row, providers = self.setup_route()  # type: ignore[no-untyped-call]
                key = 'a' * 64
                asset = state['assets'][key]
                asset['origins'] = ['o']
                state['origins']['o'] = {'sha256': key, 'path': 'Series T02 Informative Album.cbz'}
                row['family'] = existing
                pages = {
                    'https://www.bedetheque.com/robots.txt': 'User-agent: *\nAllow: /',
                    row['url']: f'<h1><a href="{series_url}">Series</a></h1>',
                    series_url: '<li title="Origine de la série"><i class="bdt-ori"></i> Franco-Belge</li>',
                }
                replies = {url: {'status': 'ok', 'body': page, 'retrieved_at': retrieved_at}
                           for url, page in pages.items()}
                providers.get = Mock(side_effect=replies.__getitem__)
                enrich_work(state, key, providers, [row], discovery=False)
                result = asset['work_result']
                self.assertEqual(result['status'], 'identified')
                self.assertEqual(result['work']['family'], expected)
                self.assertEqual(any(call.args[0] == series_url for call in providers.get.call_args_list),
                                 existing is None)
                if existing is None:
                    self.assertIn({'field': 'family', 'value': 'BD', 'source': 'bedetheque',
                                   'url': series_url, 'retrieved_at': retrieved_at},
                                  result['classification']['provenance'])

    def test_identified_asset_keeps_previous_evidence_after_method_bumps(self):
        from datetime import datetime, timezone
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages
        from library.stage_model import METHODS, Obligation, Task

        state, row, providers = self.setup_route()
        key = 'a'*64
        asset = state['assets'][key]
        asset.update(status='validated', origins=['o'], bdnex={'status': 'ok', 'candidates': [row]})
        state['origins']['o'] = {'availability': 'validated'}
        previous = {'status': 'identified', 'work': {'series': 'Series', 'number': '2'},
                    'evidence': {'asset': key, 'previous_method': 'pre-cover-guard'}}
        asset['work_result'] = deepcopy(previous)
        asset['automation'] = {'method': 'work-metadata-2026-11-22-v5-web-cover', 'evidence': 'old'}
        asset['stage_metadata'] = {'method': 'metadata-step-v5-web-cover', 'evidence': 'old',
                                  'evaluation': 'prior', 'outcome': 'done',
                                  'next_at': '2026-11-01T00:00:00+00:00'}
        at = datetime(2026, 11, 22, tzinfo=timezone.utc)
        # The previous evidence revision differs. A method bump and an expired
        # schedule still must not enqueue an already accepted identity.
        self.assertNotEqual(asset['stage_metadata']['evidence'], evidence_version(asset))
        self.assertNotIn('metadata', [o.stage for o in BusinessStages.obligations(state, key, now=at)])
        # A task queued before the update also reaches the normal worker step.
        # Use a detached catalogue adapter; no DB or provider is allowed.
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state), prepare=lambda s: s)
        providers.get = lambda *a: self.fail('Accepted identity must not fetch a page')
        providers.bdnex = SimpleNamespace(match=lambda *a, **kw: self.fail('Must not query BDneX'))
        obligation = Obligation('metadata', key, 'prior', METHODS['metadata'])
        task = Task(obligation.key, 'metadata', key, 'prior', METHODS['metadata'], None, at.isoformat())
        stages = BusinessStages(snapshot, Path('/unused'), Path('/unused'), providers)
        completed = stages.execute(task, now=at)
        self.assertEqual(completed.prepared['assets'][key]['work_result'], previous)
        self.assertNotIn('metadata', [o.stage for o in completed.successors])

    def test_metadata_refresh_adds_family_to_the_accepted_album(self) -> None:
        from datetime import datetime, timedelta, timezone
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages
        from library.stage_model import StepResult, Task

        state, row, providers = self.setup_route()  # type: ignore[no-untyped-call]
        key = 'a' * 64
        asset = state['assets'][key]
        asset.update(status='validated', origins=['o'], admission={'status': 'classified'})
        state['origins']['o'] = {'availability': 'package_missing'}
        at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        asset['stage_metadata'] = {'method': 'metadata-step-v14-one-shot-proof', 'outcome': 'done',
                                  'evidence': evidence_version(asset), 'evaluation': 'previous',
                                  'next_at': (at + timedelta(days=7)).isoformat()}
        previous: dict[str, Any] = {
            'status': 'identified', 'work': {'series': 'Series', 'number': '2', 'family': None},
            'classification': {'family': None, 'genres': ['Adventure'], 'provenance': []},
            'provenance': [{k: row[k] for k in ('source', 'url', 'edition_ref')}],
            'evidence': {'asset': key, 'cover_confirmation': {'result': 'pass'}},
        }
        asset['work_result'] = deepcopy(previous)
        series_url = 'https://www.bedetheque.com/serie-42-BD-Series.html'
        pages = {
            'https://www.bedetheque.com/robots.txt': 'User-agent: *\nAllow: /',
            row['url']: f'<h1><a href="{series_url}">Series</a></h1>',
            series_url: '<li title="Origine de la série">Franco-Belge</li>',
        }
        providers.get = lambda url: {'status': 'ok', 'body': pages[url], 'retrieved_at': at.isoformat()}
        providers.bdnex = SimpleNamespace(match=lambda *a, **kw: self.fail('Must not query BDneX'))
        snapshot = Mock()
        snapshot.result_set.side_effect = lambda *a, media=True: deepcopy(state)
        snapshot.prepare.side_effect = lambda s: s
        stages = BusinessStages(snapshot, Path('/unused'), Path('/unused'), providers)

        obligation, = [item for item in stages.obligations(state, key, now=at) if item.stage == 'metadata']
        self.assertEqual(obligation.due_at, at)
        self.assertNotEqual(obligation.input_revision, 'previous')
        task = Task(obligation.key, 'metadata', key, obligation.input_revision, obligation.method, None, at.isoformat())
        completed = stages.execute(task, now=at)
        assert isinstance(completed, StepResult)
        prepared: Any = completed.prepared
        previous['work']['family'] = previous['classification']['family'] = 'BD'
        previous['classification']['provenance'].append({'field': 'family', 'value': 'BD',
            'source': 'bedetheque', 'url': series_url, 'retrieved_at': at.isoformat()})
        self.assertEqual(prepared['assets'][key]['work_result'], previous)
        self.assertEqual(completed.successors, [])

    def test_metadata_does_not_requeue_an_unnumbered_album_to_check_the_series(self) -> None:
        from datetime import datetime, timezone
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages

        state, row, _ = self.setup_route()  # type: ignore[no-untyped-call]
        key = 'a' * 64
        asset = state['assets'][key]
        asset.update(status='validated', origins=['o'], work_result={
            'status': 'identified', 'work': {'title': 'Album', 'series': 'Album', 'family': 'BD'},
            'provenance': [{k: row[k] for k in ('source', 'url', 'edition_ref')}],
        })
        state['origins']['o'] = {'availability': 'validated'}
        at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        asset['stage_metadata'] = {'method': 'metadata-step-v14-one-shot-proof', 'outcome': 'done',
                                  'evidence': evidence_version(asset), 'evaluation': 'previous'}
        self.assertNotIn('metadata', [item.stage for item in BusinessStages.obligations(state, key, now=at)])

    def test_candidate_only_hydration_and_plain_series_number(self):
        for hydrate in (True, False):
            with self.subTest(hydrate=hydrate):
                state, row, providers = self.setup_route()
                enrich_work(state, 'a'*64, providers, [row], hydrate=hydrate, discovery=False)
                self.assert_guarded(state)

    def test_alias_and_dated_series_results(self):
        for file_series, reference_series in (('Big Bull', 'Big Bull Imperia'), ('Series', 'Series 2011')):
            state, row, providers = self.setup_route()
            state['assets']['a'*64]['embedded']['Series'] = file_series
            row['series'] = reference_series
            if file_series == 'Big Bull':
                row['field_provenance'] = {'series': {'file_series_alias': 'big bull'}}
            enrich_work(state, 'a'*64, providers, [row], discovery=False)
            with self.subTest(file_series=file_series):
                self.assert_guarded(state)

    def test_public_discovery_and_explicit_reference_fallback(self):
        state, row, providers = self.setup_route()
        found = DiscoveryResult('ok', [ReferenceCandidate('123', row['url'], 'Series', 'Informative Album', '2')])
        with patch('library.work_enrichment.discover', return_value=found):
            enrich_work(state, 'a'*64, providers)
        self.assert_guarded(state)
        # Final explicit-reference enrichment shares the same persistence seam.
        snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
        providers.source = lambda *a: {'status': 'ok', 'candidate': row}
        with patch('library.work_enrichment.discover', return_value=DiscoveryResult('no_candidate')):
            final = prepare_enrichment(snapshot, 'a'*64, providers, [('bedetheque', '123')])
        self.assert_guarded(final)

    def test_canonical_page_conflict_cannot_be_approved_by_a_cover_or_title_exemption(self):
        state, row, providers = self.setup_route()
        state['assets']['a'*64]['embedded']['Title'] = 'Informative Album'
        original_get = providers.get
        providers.get = lambda url: {**original_get(url), 'body': original_get(url)['body'].replace('Informative Album', 'Other Album')}
        response = {'candidates': [row], 'decision': {'status': 'selected', 'reason': 'strong', 'edition_ref': '123'}}
        apply_bdnex_decision(state, 'a'*64, providers, response)
        result = self.assert_guarded(state)
        self.assertEqual(result['reason_code'], 'cover_identity_conflict')

    def test_selected_page_binding_is_required_and_edition_card_cannot_supply_it(self):
        state, row, providers = self.setup_route()
        row['cover_url'] = 'https://www.bedetheque.com/media/123.jpg'
        # Old rows and inherited edition images have no checked canonical binding.
        row['provenance']['canonical_album_ref'] = '999'
        enrich_work(state, 'a'*64, providers, [row], discovery=False)
        self.assertEqual(self.assert_guarded(state)['reason_code'], 'cover_canonical_cover_unavailable')

    def test_heading_fallback_and_retained_candidate_at_prepare_entry_point(self):
        for retained in (False, True):
            state, row, providers = self.setup_route()
            key = 'a'*64
            source = 'https://www7.bookys-ebooks.com/bandes-dessinees/1-series'
            state['assets'][key]['origins'] = ['o']
            state['assets'][key]['captured_hints'] = {source: {'title': 'Series - T02 - Informative Album'}}
            state['origins']['o'] = {'sha256': key, 'source': source, 'path': 'Series T02.cbz'}
            class Local:
                def __init__(self):
                    self.calls = 0
                def match(self, *a, **kw):
                    self.calls += 1
                    return {'status': 'ok', 'candidates': [] if self.calls == 1 else [row]}
            providers.bdnex = Local()
            if retained:
                state['assets'][key]['work_result'] = {'status': 'identified', 'work': {'title': 'Informative Album'}}
                state['assets'][key]['bdnex'] = {'status': 'ok', 'candidates': [row]}
            snapshot = SimpleNamespace(result_set=lambda *a, media=True: deepcopy(state))
            with self.subTest(retained=retained), patch('library.work_enrichment.discover', return_value=DiscoveryResult('no_candidate')):
                result = prepare_enrichment(snapshot, key, providers, [])
                if retained:
                    self.assertEqual(result['assets'][key]['work_result'], state['assets'][key]['work_result'])
                    self.assertEqual(providers.bdnex.calls, 0)
                else:
                    work = result['assets'][key]['work_result']
                    self.assertEqual(work['status'], 'identified')
                    self.assertEqual(work['candidate_concordance']['mode'], 'cov')
                    self.assertEqual(providers.bdnex.calls, 2)

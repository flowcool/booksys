"""Three failed identification searches send a file to manual treatment. Synthetic data only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from library.identification_limit import EARLIER, REASON, manual_reason
from library.primitives import empty
from library.stage_runtime import StageRuntime
from library.work_items import WorkItems
from ops import library_funnel
from tests.postgres_fixture import create_catalog
from tests.test_operator_names import add, approval, reading_publisher, row

SEARCHED = {'outcome': 'done', 'evidence': 'old', 'evaluation': 'old', 'method': 'metadata-step-v1',
            'next_at': '2026-01-01T00:00:00+00:00'}


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class IdentificationLimitTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        environment = patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies',
                                              'BOOKSYS_READING_ROOT': ''})
        environment.start()
        self.addCleanup(environment.stop)
        self.result, self.events, self.searches = {'status': 'review'}, [], []

        def search(store, state, key, providers, references, **options):
            self.searches.append(key)
            providers.events.extend(self.events)
            state['assets'][key]['work_result'] = {'work': {}, **self.result}

        searching = patch('library.metadata._prepare_album', side_effect=lambda state, key, providers, references, **o:
                          search(None, state, key, providers, references))
        searching.start()
        self.addCleanup(searching.stop)
        for target in ('library.series_evidence.apply', 'library.metadata.label_hint_queries'):
            quiet = patch(target, return_value=[], create=True)
            quiet.start()
            self.addCleanup(quiet.stop)

    def start(self, state):
        self.catalog = create_catalog(self, self.folder / 'state', state)
        providers = MagicMock(events=[], admission=None, bdnex=None)
        providers.cached_page.return_value = {'status': 'no_match'}
        self.runtime = StageRuntime(self.folder, self.folder / 'downloads', self.folder / 'collector',
                                    providers=providers, client=None, browser=None, isolated=True)
        self.work = WorkItems(self.catalog.backend()._database)
        self.addCleanup(self.work.close)

    def record(self, key):
        return self.catalog.backend().get('assets', key, media=False)

    def change(self, key, **fields):
        state = self.catalog.read()
        state['assets'][key].update(fields)
        self.catalog.save(state, expected=state['revision'])

    def discover(self):
        self.runtime.discover_business(now=datetime.now(timezone.utc))
        return {stage: sum(states.get(name, 0) for name in ('ready', 'waiting'))
                for stage, states in self.work.counts().items()}

    def search(self):
        """Discover, then run the queued metadata work."""
        self.discover()
        return self.runtime.actor('metadata').step(now=datetime.now(timezone.utc))

    def test_three_failures_stop_every_automatic_search(self):
        state = empty()
        key = add(state, 1)
        self.start(state)
        for count in (1, 2, 3):
            self.assertEqual(manual_reason(self.record(key)), '')
            self.change(key, embedded={'Title': f'Changed {count}'})  # New evidence does not reset the count.
            self.assertEqual(self.search(), 'done')
            self.assertEqual(self.record(key)['identification_failures']['count'], count)
        self.assertEqual(manual_reason(self.record(key)), REASON)
        self.assertEqual(self.searches, [key] * 3)

        self.change(key, embedded={'Title': 'Changed again'})
        with patch.dict('library.stage_model.METHODS', {'metadata': 'metadata-step-new', 'evidence': 'evidence-new'}):
            self.assertEqual(self.search(), 'idle')
        self.assertEqual(self.searches, [key] * 3)
        self.assertEqual(self.discover().get('copies'), 1)  # The holding copy remains ordinary work.

    def test_a_method_change_counts_as_a_search(self):
        state = empty()
        key = add(state, 1, label='Sample Saga Chapitre 3.cbz')
        self.start(state)
        self.assertEqual(self.search(), 'done')
        with patch.dict('library.stage_model.METHODS', {'metadata': 'metadata-step-new'}):
            self.assertEqual(self.search(), 'done')
        self.assertEqual(self.record(key)['identification_failures']['count'], 2)

    def test_a_technical_fault_does_not_count(self):
        faults = ([{'status': 'unavailable', 'http_status': 503, 'dependency': 'example.org'}],
                  [{'status': 'unavailable', 'http_status': 429, 'dependency': 'example.org'}],
                  [{'status': 'unavailable', 'reason': 'Request budget exhausted'}],
                  [{'status': 'unavailable', 'http_status': 403, 'dependency': 'example.org'}])
        state = empty()
        keys = [add(state, index) for index in range(1, len(faults) + 2)]
        self.start(state)
        for key, events in zip(keys, faults):
            self.events = events
            self.assertIn(self.search(), ('done', 'retry', 'defer'))
            self.assertEqual(self.record(key).get('identification_failures', {}).get('count', 0), 0)
            self.assertEqual(manual_reason(self.record(key)), '')
        self.events = []
        for reason in ('extraction_unavailable', 'confirmation_unavailable', 'archive_unavailable'):
            self.result = {'status': 'review', 'evidence': {'cover_confirmation': {'reason': reason}}}
            self.command(keys[-1])
            self.assertEqual(self.record(keys[-1])['identification_failures']['count'], 0)
        self.assertEqual(manual_reason(self.record(keys[-1])), '')
        # A later search can keep the receipt of an earlier fault. That search is complete.
        with patch('library.metadata._prepare_album'):
            self.command(keys[-1])
        self.assertEqual(self.record(keys[-1])['identification_failures']['count'], 1)

    def test_a_failed_reading_of_the_names_does_not_count(self):
        from library.file_evidence import VisionReader, label_hint_queries

        state = empty()
        key = add(state, 1, label='Quiet Saga.cbz')
        self.start(state)
        with (patch('library.metadata.label_hint_queries', label_hint_queries),
              patch('library.file_evidence.configured_key', return_value='fixture'),
              patch('library.file_evidence.configured_provider', return_value='mistral'),
              patch.object(VisionReader, 'read_labels') as reader):
            for status in (503, 403, 429, 0):
                reader.return_value = None, [{'status': status}]
                self.command(key)
                self.assertEqual(self.record(key)['identification_failures']['count'], 0, status)
            self.assertEqual(reader.call_count, 4)
            reader.return_value = None, [{'status': 400}]  # The labels are the cause.
            self.command(key)
            self.assertEqual(self.record(key)['identification_failures']['count'], 1)

    def test_an_accepted_series_is_not_a_failure(self):
        state = empty()
        key = add(state, 1)
        self.start(state)
        self.result = {'status': 'series_identified', 'work': {'family': 'BD_X18', 'series': 'Sample', 'number': '1'}}
        self.search()
        self.assertNotIn('identification_failures', self.record(key))
        self.assertEqual(manual_reason(self.record(key)), '')

    def test_existing_searched_files_are_manual_without_a_pass(self):
        state = empty()
        review = {'status': 'review', 'work': {}}
        searched = add(state, 1, work_result=review, stage_metadata=SEARCHED)
        interrupted = add(state, 2, work_result=review, stage_metadata={**SEARCHED, 'outcome': 'retry'})
        fresh = add(state, 3)
        series = add(state, 4, stage_metadata=SEARCHED, work_result={
            'status': 'series_identified', 'work': {'family': 'BD_X18', 'series': 'Sample', 'number': '1'}})
        screened = add(state, 5, work_result=review, stage_metadata=SEARCHED, disposition='exclude',
                       disposition_reason='minor_sexual_content')
        self.start(state)
        self.assertEqual([manual_reason(self.record(key)) for key in (searched, interrupted, fresh, series, screened)],
                         [EARLIER, '', '', '', ''])
        # A task from the previous version is already queued for each file.
        for key in (searched, interrupted):
            self.work.add('metadata', key, input_rev='identification-replay:old', method='metadata-step-v1')
            self.work.add('evidence', key, input_rev='old', method='evidence-v1')
        actor = self.runtime.actor('metadata')
        self.assertEqual([actor.step(now=datetime.now(timezone.utc)) for _ in range(3)], ['done', 'done', 'idle'])
        self.assertEqual(self.searches, [interrupted])
        self.assertEqual(self.record(searched)['stage_metadata'], SEARCHED)
        with patch('library.evidence_stage.read_asset', side_effect=AssertionError('paid reading')):
            from library.evidence_stage import execute
            from library.stage_model import METHODS, Obligation, Task
            stamp = datetime.now(timezone.utc)
            obligation = Obligation('evidence', searched, 'old', METHODS['evidence'])
            task = Task(obligation.key, 'evidence', searched, 'old', METHODS['evidence'], None, stamp.isoformat())
            self.assertEqual(execute(self.catalog, self.folder, task, stamp).outcome, 'done')
        self.discover()
        with self.catalog.backend()._database.connection() as db:
            rows = {(stage, item): (state, revision) for stage, item, state, revision in db.execute(
                "SELECT stage,item,state,input_rev FROM work_items WHERE stage IN ('metadata','evidence')")}
        self.assertEqual(rows['metadata', searched], ('done', 'identification-replay:old'))
        self.assertEqual(rows['evidence', searched], ('ready', 'old'))  # Discovery added nothing.
        self.assertEqual(rows['metadata', fresh][0], 'ready')

        config = json.loads((self.catalog.directory / 'postgresql.json').read_text())
        report = library_funnel.measure_dsn(Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE']), config['schema'])
        self.assertEqual(report['asset_totals']['manual_treatment'], 1)
        self.assertEqual([(item['source'], item['manual_treatment']) for item in report['assets']], [('BD_X18', 1)])
        self.assertIn(' manual_treatment ', library_funnel.render(report))

    def test_reset_previews_then_gives_three_new_searches(self):
        from library.operator_names import reset_identification

        state = empty()
        review = {'status': 'review', 'work': {}}
        future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        key = add(state, 1, work_result=review, stage_metadata={**SEARCHED, 'next_at': future})
        fresh = add(state, 2, disposition='defer')
        screened = add(state, 3, label='underage.cbz', work_result=review, stage_metadata=SEARCHED)
        self.start(state)
        keys = [key, fresh, screened, 'f' * 64, key]
        expected = {'reset': [key], 'not_manual': [fresh], 'content_screen': [screened], 'unknown_asset': ['f' * 64]}
        before = self.catalog.revision
        self.assertEqual(reset_identification(self.catalog, keys, apply_changes=False)['assets'], expected)
        self.assertEqual(self.catalog.revision, before)
        self.assertEqual(reset_identification(self.catalog, keys, apply_changes=True)['assets'], expected)
        self.assertEqual(manual_reason(self.record(key)), '')
        for count in (1, 2, 3):
            while self.searches.count(key) < count:
                self.assertNotEqual(self.search(), 'idle')
            self.assertEqual(self.record(key)['identification_failures']['count'], count)
            self.change(key, embedded={'Title': f'Changed {count}'})
        self.assertEqual(manual_reason(self.record(key)), REASON)
        # The same input gets new work after a second reset.
        reset_identification(self.catalog, [key], apply_changes=True)
        self.search()
        self.assertEqual(self.searches.count(key), 4)

    def test_only_an_operator_source_searches_a_manual_file(self):
        from library.metadata import prepare_enrichment

        state = empty()
        key = add(state, 1, work_result={'status': 'review', 'work': {}}, stage_metadata=SEARCHED)
        self.start(state)
        prepare_enrichment(self.catalog, key, self.runtime.business.providers, [])
        self.assertEqual(self.searches, [])
        self.result = {'status': 'identified', 'work': {'family': 'BD', 'series': 'Sample', 'number': '1'}}
        state = prepare_enrichment(self.catalog, key, self.runtime.business.providers, [('openlibrary', 'OL1M')])
        self.assertEqual((self.searches, manual_reason(state['assets'][key])), ([key], ''))

    def command(self, key, *sources):
        import io
        from contextlib import redirect_stdout
        from library.cli import main

        arguments = ['cli', '--state', str(self.catalog.directory), 'enrich', '--asset', key]
        with (patch('sys.argv', arguments + [part for source in sources for part in ('--source', source)]),
              patch('library.cli.Providers', return_value=self.runtime.business.providers),
              redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(main(), 0)
        return json.loads(printed.getvalue())['status']

    def test_the_command_and_the_worker_share_one_count(self):
        state = empty()
        key = add(state, 1)
        self.start(state)
        self.assertEqual(self.command(key), 'enriched')
        self.assertEqual(self.record(key)['identification_failures']['count'], 1)
        self.assertEqual(self.search(), 'done')
        self.assertEqual(self.record(key)['identification_failures']['count'], 2)
        self.events = [{'status': 'unavailable', 'http_status': 503, 'dependency': 'example.org'}]
        self.command(key)
        self.events = []
        self.command(key, 'openlibrary:OL1M')
        self.assertEqual(self.record(key)['identification_failures']['count'], 2)
        self.assertEqual(self.command(key), 'manual')
        self.assertEqual(self.record(key)['identification_failures']['count'], 3)
        searches = len(self.searches)
        self.assertEqual(self.command(key), 'manual')
        self.assertEqual((len(self.searches), self.record(key)['identification_failures']['count']), (searches, 3))

    def test_concurrent_saves_count_each_saved_search_once(self):
        from booksys_core.errors import ResultInputsChanged
        from library.metadata import search

        state = empty()
        key = add(state, 1)
        self.start(state)
        stamp = datetime.now(timezone.utc)
        first, second = (search(self.catalog, key, self.runtime.business.providers, [], now=stamp)[0] for _ in range(2))
        self.catalog.save(first, expected=first['revision'])
        with self.assertRaises(ResultInputsChanged):
            self.catalog.save(second, expected=second['revision'])
        self.assertEqual(self.record(key)['identification_failures']['count'], 1)

    def test_a_lost_claim_saves_nothing_and_its_retry_counts_once(self):
        state = empty()
        key = add(state, 1)
        self.start(state)
        self.discover()

        def update(change):
            with self.catalog.backend()._database.connection(write=True) as db:
                db.execute("UPDATE work_items SET " + change + " WHERE stage='metadata' AND item=%s", (key,))

        def lose(state, asset, providers, references, **options):
            state['assets'][asset]['work_result'] = {'status': 'review', 'work': {}}
            update("claimed_by='another worker'")

        actor = self.runtime.actor('metadata')
        with patch('library.metadata._prepare_album', side_effect=lose):
            self.assertNotEqual(actor.step(now=datetime.now(timezone.utc)), 'done')
        self.assertNotIn('identification_failures', self.record(key))
        update("state='ready',claimed_by=NULL,claimed_at=NULL,next_at=now(),ready_at=now()")
        self.assertEqual(actor.step(now=datetime.now(timezone.utc)), 'done')
        self.assertEqual(self.record(key)['identification_failures']['count'], 1)

    def test_tasks_queued_before_the_limit_end_once(self):
        state = empty()
        key = add(state, 1, work_result={'status': 'review', 'work': {}},
                  identification_failures={'count': 2, 'at': '2026-12-01T00:00:00+00:00'})
        self.start(state)
        self.assertEqual(self.search(), 'done')
        self.assertEqual(manual_reason(self.record(key)), REASON)
        for stage in ('metadata', 'evidence'):
            self.work.add(stage, key, input_rev='queued-earlier', method=stage + '-step-v1')
            actor = self.runtime.actor(stage)
            with patch('library.evidence_stage.read_asset', side_effect=AssertionError('reading')):
                self.assertEqual(actor.step(now=datetime.now(timezone.utc)), 'done')
                for _ in range(2):
                    self.discover()
                    self.assertEqual(actor.step(now=datetime.now(timezone.utc)), 'idle')
        self.assertEqual(self.searches, [key])

    def test_an_approved_name_ends_the_manual_state(self):
        from library.operator_names import approve_names

        state = empty()
        key = add(state, 1, work_result={'status': 'no_match', 'work': {}},
                  identification_failures={'count': 3, 'manual': REASON, 'at': '2026-12-01T00:00:00+00:00'})
        self.start(state)
        reading_publisher(self, self.folder)
        self.assertEqual(manual_reason(self.record(key)), REASON)
        report = approve_names(self.catalog, approval(self.folder, row(key, volume='1')), 'review', apply_changes=True)
        self.assertEqual(report['counts'], {'approved': 1})
        self.assertEqual(manual_reason(self.record(key)), '')
        queued = self.discover()
        self.assertEqual((queued.get('copies'), queued.get('metadata')), (1, None))


if __name__ == '__main__':
    unittest.main()

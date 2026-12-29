"""The canonical funnel query runs on the current schema and joins assets to origins."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from library.stage_model import StepResult, Task
from library.work_actor import WorkActor
from library.work_items import WorkItems
from ops import library_funnel
from test_library_publish import setup_library


class LibraryFunnelTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog, _, _, self.asset = setup_library(self.root, self)
        config = json.loads((self.catalog.directory / 'postgresql.json').read_text())
        self.schema = config['schema']
        self.dsn_file = Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE'])

    def test_counts_one_received_asset_through_its_origin(self) -> None:
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        self.assertEqual(report['asset_totals']['assets'], 1)
        self.assertEqual(sum(row['origins'] for row in report['origins']), 1)
        self.assertEqual([row['assets'] for row in report['assets']], [1])
        self.assertEqual(report['assets'][0]['source'], 'www7.bookys-ebooks.com')
        self.assertEqual(report['unresolved'][0]['assets'], 1)
        self.assertIn('## Unresolved assets', library_funnel.render(report))

    def test_unresolved_pivot_partitions_the_same_assets_by_diagnostic_fields(self) -> None:
        state = self.catalog.read()
        asset = state['assets'][self.asset]
        asset['work_result'] = {
            'status': 'review', 'reason_code': 'printed_isbn_label_conflict',
            'reason': 'Printed ISBN album contradicts asset labels',
            'attempts': [{'status': 'no_candidate'}],
        }
        asset['printed'] = {'status': 'ok'}
        self.catalog.save(state, expected=state['revision'])
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        pivot = report['unresolved_pivot']
        self.assertEqual(pivot, [{
            'source': 'www7.bookys-ebooks.com',
            'reason_code': 'printed_isbn_label_conflict',
            'reason': 'Printed ISBN album contradicts asset labels',
            'work_status': 'review', 'last_attempt': 'no_candidate',
            'bdnex_candidates': 'none', 'printed': 'ok', 'has_isbn': False,
            'admission': 'none', 'n': 1,
        }])
        for row in report['unresolved']:
            self.assertEqual(sum(p['n'] for p in pivot if p['source'] == row['source']), row['assets'])

    def test_upstream_counts_come_from_the_producer_file(self) -> None:
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        library_funnel.add_upstream(report, {'at': 'now', 'sources': {
            'www7.bookys-ebooks.com': {'known': 7, 'done': 7, 'feed': {'ignored': True}}}})
        self.assertEqual(report['upstream']['sources']['www7.bookys-ebooks.com'], {'known': 7, 'done': 7})
        self.assertIn('| www7.bookys-ebooks.com | collection | 7 | 1 |', library_funnel.render(report))

    def test_final_private_chapter_is_outside_unresolved_count(self) -> None:
        state = self.catalog.read()
        state['assets'][self.asset]['work_result'] = {'status': 'private', 'reason_code': 'chapter'}
        self.catalog.save(state, expected=state['revision'])
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        self.assertEqual(report['asset_totals']['private_chapter'], 1)
        self.assertEqual(report['assets'][0]['private_chapter'], 1)
        self.assertEqual(report['unresolved'], [])
        self.assertEqual(report['unresolved_pivot'], [])

    def test_counts_the_scheduled_identification_replay_before_execution(self) -> None:
        work = WorkItems(self.catalog.backend()._database)
        self.addCleanup(work.close)
        work.add('metadata', self.asset, input_rev='identification-replay:evidence', method='metadata-test')
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        self.assertEqual(report['asset_totals']['identification_replay_scheduled'], 1)
        self.assertEqual(report['assets'][0]['identification_replay_scheduled'], 1)
        self.assertIn('| identification_replay_scheduled |', library_funnel.render(report))

    def test_counts_reading_outcomes_from_the_current_completion(self) -> None:
        store = self.catalog.backend()
        work = WorkItems(store._database)
        self.addCleanup(work.close)
        columns = ('reading_published', 'reading_already_published', 'reading_out_of_scope',
                   'reading_done_unclassified')
        cases = (
            ('Reading CBZ published', (1, 0, 0, 0)),
            ('Reading copy already published', (0, 1, 0, 0)),
            ('Admission is outside continuous reading scope', (0, 0, 1, 0)),
            ('Admission precedes the continuous reading cutoff', (0, 0, 1, 0)),
            ('Initial reading publication remains unconfirmed', (0, 0, 0, 1)),
            ('', (0, 0, 0, 1)),
        )

        def finish(_task: Task, _now: datetime) -> StepResult:
            return StepResult('done', diagnostic={'detail': detail} if detail else {})

        actor = WorkActor(store, work, 'reading', finish)
        for revision, (detail, expected) in enumerate(cases):
            with self.subTest(detail=detail):
                work.add('reading', self.asset, input_rev=str(revision), method='reading-copy-v1')
                self.assertEqual(actor.step(now=datetime.now(timezone.utc)), 'done')
                report = library_funnel.measure_dsn(self.dsn_file, self.schema)
                for row in (report['assets'][0], report['asset_totals']):
                    self.assertEqual(tuple(row.get(column) for column in columns), expected)
                rendered = library_funnel.render(report)
                self.assertIn('| ' + ' | '.join(columns) + ' |', rendered)
                self.assertIn('| ' + ' | '.join(map(str, expected)) + ' |\n', rendered)


if __name__ == '__main__':
    unittest.main()

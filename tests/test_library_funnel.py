"""The canonical funnel query runs on the current schema and joins assets to origins."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from ops import library_funnel
from test_library_publish import setup_library


class LibraryFunnelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog, _, _, self.asset = setup_library(self.root, self)
        config = json.loads((self.catalog.directory / 'postgresql.json').read_text())
        self.schema = config['schema']
        self.dsn_file = Path(os.environ['BOOKSYS_TEST_PG_DSN_FILE'])

    def test_counts_one_received_asset_through_its_origin(self):
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        self.assertEqual(report['asset_totals']['assets'], 1)
        self.assertEqual(sum(row['origins'] for row in report['origins']), 1)
        self.assertEqual([row['assets'] for row in report['assets']], [1])
        self.assertEqual(report['assets'][0]['source'], 'www7.bookys-ebooks.com')
        self.assertEqual(report['unresolved'][0]['assets'], 1)
        self.assertIn('## Unresolved assets', library_funnel.render(report))

    def test_upstream_counts_come_from_the_producer_file(self):
        report = library_funnel.measure_dsn(self.dsn_file, self.schema)
        library_funnel.add_upstream(report, {'at': 'now', 'sources': {
            'www7.bookys-ebooks.com': {'known': 7, 'done': 7, 'feed': {'ignored': True}}}})
        self.assertEqual(report['upstream']['sources']['www7.bookys-ebooks.com'], {'known': 7, 'done': 7})
        self.assertIn('| www7.bookys-ebooks.com | collection | 7 | 1 |', library_funnel.render(report))


if __name__ == '__main__':
    unittest.main()

from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree
import zipfile

from library.admission import AdmissionPublisher
from library.series_evidence import METHOD, requeue_series
from test_library_publish import setup_library


class SeriesCopyTransitionTests(unittest.TestCase):
    def test_series_copy_requeues_to_holding_and_upgrades_through_tracked_move(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store, reception, original, key = setup_library(root, self)
            original_before = original.read_bytes()
            publisher = AdmissionPublisher(store, reception, root / 'library', isolated=True)

            def record(result):
                state = store.result_set('identify', {'assets': [key]})
                state['assets'][key]['work_result'] = result
                store.save(state, expected=state['revision'])

            series = {'status': 'series_identified', 'identification_method': METHOD,
                      'work': {'series': 'Asterix', 'number': '19', 'family': 'BD'}}
            record(series)
            first = publisher.publish_asset(key)
            first_path = root / 'library' / first['target']
            self.assertTrue(first_path.is_dir())
            with zipfile.ZipFile(first_path / 'book.cbz') as book:
                xml = ElementTree.fromstring(book.read('ComicInfo.xml'))
            self.assertEqual((xml.findtext('Series'), xml.findtext('Number')), ('Asterix', '19'))
            self.assertEqual(requeue_series(store, METHOD, apply_changes=False)['matching_assets'], [key])
            self.assertEqual(requeue_series(store, 'different-method', apply_changes=True)['requeued_assets'], [])
            self.assertEqual(requeue_series(store, METHOD, apply_changes=True)['requeued_assets'], [key])
            holding = publisher.publish_asset(key)
            self.assertTrue((root / 'library' / holding['target']).is_dir())
            self.assertFalse(first_path.exists())
            self.assertTrue((publisher.recovery / holding['id'] / 'book.cbz').is_file())
            record(series)
            publisher.publish_asset(key)
            record({'status': 'identified', 'work': {'series': 'Asterix', 'number': '19',
                    'title': 'Le devin', 'family': 'BD'}})
            album = publisher.publish_asset(key)
            self.assertTrue((root / 'library' / album['target'] / 'book.cbz').is_file())
            self.assertFalse(first_path.exists())
            self.assertTrue((publisher.recovery / album['id'] / 'book.cbz').is_file())
            self.assertEqual(original.read_bytes(), original_before)

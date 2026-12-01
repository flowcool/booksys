import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from library.evidence_stage import obligation, waiting_for_evidence
from library.file_evidence import VisionReader, printed_evidence
from library.file_pages import BARCODE_METHOD


class FileEvidenceTests(unittest.TestCase):
    def test_reader_keeps_valid_fields_and_repairs_only_publisher_lists(self):
        sent = []

        def transport(payload, key):
            sent.append(payload)
            fields = {'series': 'Asterix', 'title': 'Le devin', 'authors': ['René Goscinny'],
                      'publisher': ['  Dargaud ', ''], 'volume_number': '19',
                      'isbn_visible': [], 'confidence': .9, 'page_role': 'cover'}
            return 200, {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(fields)}}],
                         'usage': {'prompt_tokens': 500, 'completion_tokens': 70, 'total_tokens': 570}}

        with tempfile.TemporaryDirectory() as folder:
            reader = VisionReader(Path(folder), key='fixture', transport=transport)
            reading, calls = reader.read(b'fixture image')
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['model'], 'mistral-medium-2604')
        self.assertEqual(sent[0]['temperature'], 0)
        self.assertEqual(sent[0]['response_format'], {'type': 'json_object'})
        self.assertEqual(calls, [{'status': 200, 'prompt_tokens': 500, 'completion_tokens': 70, 'total_tokens': 570}])
        self.assertIsNotNone(reading)
        printed = printed_evidence('asset', {'codes': []}, [{'page': 1, 'fields': reading}])
        self.assertEqual((printed['status'], printed['asset']), ('ok', 'asset'))
        self.assertEqual(printed['pages'][0]['text'], 'Asterix\nLe devin\nRené Goscinny\nDargaud\n19')

    def test_missing_secret_yields_unavailable_without_a_request(self):
        def fail(*args):
            self.fail('transport called without a key')

        with tempfile.TemporaryDirectory() as folder:
            reader = VisionReader(Path(folder), key='', transport=fail)
            self.assertEqual(reader.read(b'fixture image'), (None, []))

    @patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'evidence'})
    def test_metadata_can_start_after_reader_unavailability_or_grace(self):
        now = datetime.now(timezone.utc)
        asset = {'format': 'cbz', 'pages': 3, 'barcode': {'asset_sha256': 'asset',
                 'method': BARCODE_METHOD, 'scanned_at': now.isoformat()}}
        task = obligation(asset, 'asset', now)
        self.assertEqual(task.source, 'new')
        self.assertTrue(waiting_for_evidence(asset, 'asset', now))
        self.assertFalse(waiting_for_evidence(asset, 'asset', now + timedelta(seconds=90)))
        asset['file_evidence'] = {'revision': task.input_revision, 'priority': 'new',
                                  'status': 'provider_unavailable'}
        self.assertFalse(waiting_for_evidence(asset, 'asset', now))
        self.assertIsNotNone(obligation(asset, 'asset', now))

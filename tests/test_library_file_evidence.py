from copy import deepcopy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from library.evidence_stage import collect, execute, obligation, waiting_for_evidence
from library.file_evidence import VisionReader, printed_evidence
from library.file_pages import BARCODE_METHOD
from library.stage_model import Task, instant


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

    def test_accepted_album_and_series_still_decode_barcodes_without_vision(self):
        for status in ('identified', 'series_identified'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                asset = {'format': 'cbz', 'pages': 3, 'work_result': {'status': status}}
                reader = VisionReader(root, key='fixture')
                barcode = {'asset_sha256': 'asset', 'method': BARCODE_METHOD, 'codes': []}
                with (patch('library.evidence_stage.scan_barcodes', return_value=barcode) as scan,
                      patch('library.evidence_stage.run', side_effect=AssertionError('vision prepared'))):
                    scanned, result = collect(root / 'fixture.cbz', 'asset', asset, reader, root)
                scan.assert_called_once()
                self.assertEqual(scanned, barcode)
                self.assertEqual(result['status'], 'ready')

    @patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'evidence'})
    def test_retained_unresolved_asset_uses_batch_and_new_asset_uses_sync(self):
        now = datetime.now(timezone.utc)
        for seconds, expected in ((600, 'backfill'), (0, 'new')):
            with self.subTest(expected=expected):
                asset = {'format': 'cbz', 'pages': 3, 'work_result': {'status': 'review'},
                         'barcode': {'asset_sha256': 'asset', 'method': BARCODE_METHOD,
                                     'scanned_at': (now - timedelta(seconds=seconds)).isoformat()}}
                self.assertEqual(obligation(asset, 'asset', now).source, expected)
                self.assertEqual(waiting_for_evidence(asset, 'asset', now), expected == 'new')


class EvidenceStageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        secret = self.root / 'mistral-key'
        secret.write_text('fixture')
        self.enterContext(patch.dict('os.environ', {
            'BOOKSYS_WORK_STAGES': 'evidence', 'BOOKSYS_MISTRAL_MODEL': '',
            'MISTRAL_API_KEY_FILE': str(secret),
        }))
        self.enterContext(patch('library.decode.WORK_ROOT', str(self.root)))
        self.enterContext(patch('library.evidence_stage.resolve_asset', return_value=self.root / 'comic.cbz'))
        self.enterContext(patch('library.evidence_stage.run', side_effect=self.render))
        self.batch = self.enterContext(patch('library.mistral_batch.api_request', side_effect=self.provider))
        self.sync = self.enterContext(patch('library.file_evidence.api_request',
                                            side_effect=AssertionError('unexpected synchronous request')))
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.assets = {}
        self.catalog = Mock(directory=self.root)
        self.catalog.working_set.side_effect = lambda *args, **kwargs: {
            'assets': deepcopy(self.assets), 'origins': {'origin': {'availability': 'validated'}},
        }
        self.catalog.backend.return_value.get.side_effect = lambda kind, key, **kwargs: deepcopy(self.assets.get(key))
        self.catalog.prepare.side_effect = lambda state: deepcopy(state)
        self.job_status = 'SUCCESS'
        self.requests = []
        self.pending_job = None

    def add_asset(self, key, *, arrival=False):
        self.assets[key] = {
            'sha256': key, 'status': 'validated', 'format': 'cbz', 'pages': 3, 'origins': ['origin'],
            'work_result': {'status': 'review'},
            'barcode': {'asset_sha256': key, 'codes': [], 'method': BARCODE_METHOD,
                        'scanned_at': instant(self.now - timedelta(days=0 if arrival else 1))},
        }

    @staticmethod
    def render(operation, path, payload, dest):
        if operation != 'printed_pages':
            raise AssertionError(operation)
        (dest / '1.jpg').write_bytes(payload['asset_sha256'].encode())
        return {'images': [{'page': 1, 'member': '1.jpg', 'source_sha256': payload['asset_sha256']}],
                'incomplete': False}

    @staticmethod
    def reply(title='Le devin'):
        fields = {'series': 'Asterix', 'title': title, 'authors': None, 'publisher': None,
                  'volume_number': None, 'isbn_visible': None, 'confidence': .9, 'page_role': 'cover'}
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(fields)}}]}

    def provider(self, path, key, *, data=None, content_type=None, limit=None):
        self.assertEqual(key, 'fixture')
        if path == '/v1/files':
            self.assertTrue(content_type.startswith('multipart/form-data; boundary='))
            self.assertIn(b'name="purpose"\r\n\r\nbatch', data)
            self.requests = [json.loads(line) for line in data.splitlines() if line.startswith(b'{')]
            return 200, b'{"id":"fixture-input"}'
        if path == '/v1/batch/jobs':
            self.pending_job = json.loads(data)
            return 200, b'{"id":"fixture-job"}'
        if path == '/v1/batch/jobs/fixture-job':
            return 200, json.dumps({'status': self.job_status, 'output_file': 'fixture-output'}).encode()
        if path == '/v1/files/fixture-output/content':
            return 200, '\n'.join(json.dumps({
                'custom_id': request['custom_id'],
                'response': {'status_code': 200, 'body': self.reply(request['custom_id'].split(':')[0])},
            }) for request in reversed(self.requests)).encode()
        self.fail(f'unexpected Mistral endpoint {path}')

    def run_stage(self, key, seconds=0, *, commit=True):
        now = self.now + timedelta(seconds=seconds)
        due = obligation(self.assets[key], key, now)
        task = Task(due.key, due.stage, key, due.input_revision, due.method, instant(now), instant(now))
        result = execute(self.catalog, self.root, task, now)
        if commit and result.prepared:
            self.assets = result.prepared['assets']
        return result

    def test_retained_assets_share_one_job_and_cache_results_by_asset(self):
        for key in ('asset-a', 'asset-b'):
            self.add_asset(key)
            self.assertEqual(self.run_stage(key).outcome, 'defer')
        self.assertEqual(self.run_stage('asset-a', 30).outcome, 'defer')
        self.assertEqual([row['custom_id'] for row in self.requests], ['asset-a:1', 'asset-b:1'])
        self.assertEqual(self.pending_job['endpoint'], '/v1/chat/completions')
        self.assertEqual(self.pending_job['input_files'], ['fixture-input'])
        self.assertEqual(self.pending_job['model'], 'mistral-medium-2604')
        first_body = self.requests[0]['body']
        self.assertEqual(first_body['response_format'], {'type': 'json_object'})
        self.assertEqual(first_body['messages'][0]['content'][1]['image_url'],
                         'data:image/jpeg;base64,YXNzZXQtYQ==')
        self.job_status = 'RUNNING'
        self.assertEqual(self.run_stage('asset-b', 90).outcome, 'defer')
        self.job_status = 'SUCCESS'
        self.assertEqual(self.run_stage('asset-b', 150, commit=False).outcome, 'done')
        self.assertEqual(self.run_stage('asset-b', 151).outcome, 'done')
        self.assertEqual(self.run_stage('asset-a', 151).outcome, 'done')
        self.assertEqual(self.batch.call_count, 5)
        for key, asset in self.assets.items():
            self.assertEqual(asset['printed']['pages'][0]['source_sha256'], key)
            self.assertEqual(asset['printed']['pages'][0]['text'], f'Asterix\n{key}')
            self.assertIsNone(obligation(asset, key, self.now + timedelta(days=1)))
        self.sync.assert_not_called()

    def test_failed_or_expired_job_leaves_assets_due_and_metadata_eligible(self):
        for seconds, status in ((0, 'FAILED'), (1000, 'TIMEOUT_EXCEEDED')):
            with self.subTest(status=status):
                key = f'asset-{status}'
                self.job_status = status
                self.add_asset(key)
                self.assertEqual(self.run_stage(key, seconds).outcome, 'defer')
                self.assertEqual(self.run_stage(key, seconds + 30).outcome, 'defer')
                failure = self.run_stage(key, seconds + 90)
                self.assertEqual(failure.outcome, 'defer')
                self.assertGreater(failure.due_at, self.now + timedelta(seconds=seconds + 90))
                self.assertEqual(failure.diagnostic['reason'], 'batch_unavailable')
                self.assertEqual([value.stage for value in failure.successors], ['metadata'])
                self.assertIsNotNone(obligation(self.assets[key], key, failure.due_at))
                self.assertFalse(waiting_for_evidence(self.assets[key], key, failure.due_at))
        self.sync.assert_not_called()
        self.assertFalse(any('/content' in call.args[0] for call in self.batch.call_args_list))

    def test_asset_identified_during_batch_collection_is_excluded(self):
        self.add_asset('asset-a')
        self.add_asset('asset-b')
        self.run_stage('asset-a')
        self.run_stage('asset-b')
        self.assets['asset-a']['work_result'] = {'status': 'identified'}
        self.run_stage('asset-b', 30)
        self.assertEqual([row['custom_id'] for row in self.requests], ['asset-b:1'])

    def test_arrival_reads_synchronously(self):
        self.sync.side_effect = None
        self.sync.return_value = (200, json.dumps(self.reply()).encode())
        self.add_asset('arrival', arrival=True)
        self.assertEqual(self.run_stage('arrival').outcome, 'done')
        self.sync.assert_called_once()
        self.assertEqual(self.sync.call_args.args, ('/v1/chat/completions', 'fixture'))
        self.assertEqual(self.assets['arrival']['printed']['pages'][0]['text'], 'Asterix\nLe devin')
        self.batch.assert_not_called()

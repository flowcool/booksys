from copy import deepcopy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from library.evidence_stage import advance_batch, claim, collect, execute, obligation, revision, waiting_for_evidence
from library.file_evidence import VisionReader, image_digest, label_hint_queries, normalize_reply, printed_evidence
from library.file_pages import BARCODE_METHOD
from library.mistral_batch import Batch, FILL_SECONDS, JOB_SECONDS, POLL_SECONDS
from library.primitives import empty
from library.stage_model import Task, instant
from library.stage_tasks import StageTasks
from library.work_actor import WorkActor
from library.work_stages import work_items_for
from postgres_fixture import create_catalog


class FileEvidenceTests(unittest.TestCase):
    @patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'gemini-fixture',
                              'GEMINI_API_KEY_FILE': '', 'BOOKSYS_GEMINI_MODEL': '',
                              'MISTRAL_API_KEY': 'mistral-fixture'})
    def test_selected_gemini_reads_pages_and_label_hints(self):
        image_fields = {'series': 'Taka Takata', 'title': 'Le Caméléoscaphe', 'authors': ['Vicq'],
                        'publisher': None, 'volume_number': None, 'isbn_visible': [],
                        'confidence': .95, 'page_role': 'cover'}
        label_fields = {'series': 'Taka Takata', 'title': None, 'author': None, 'number': '3',
                        'content_type': 'album'}
        reply = Mock(status=200)
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.read.side_effect = [
            json.dumps({'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(fields)}]}}],
                        'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 9, 'totalTokenCount': 29}}).encode()
            for fields in (image_fields, label_fields)
        ]
        with (tempfile.TemporaryDirectory() as folder, patch('library.file_evidence.build_opener') as opener,
              patch('library.file_evidence.time.sleep')):
            opener.return_value.open.return_value = reply
            root = Path(folder)
            asset = {}
            self.assertEqual(VisionReader(root).read(b'fixture'), (image_fields, [
                {'status': 200, 'prompt_tokens': 20, 'completion_tokens': 9, 'total_tokens': 29}]))
            self.assertEqual(label_hint_queries(asset, ['Taka Takata 3'], root), ['Taka Takata', 'Taka Takata 3'])
            self.assertEqual(label_hint_queries(asset, ['Taka Takata 3'], root), ['Taka Takata', 'Taka Takata 3'])
        self.assertEqual(asset['label_hint']['provider'], 'gemini')
        image_request, label_request = [call.args[0] for call in opener.return_value.open.call_args_list]
        for request in (image_request, label_request):
            self.assertEqual(request.full_url,
                             'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent')
            self.assertEqual(request.get_header('X-goog-api-key'), 'gemini-fixture')
            config = json.loads(request.data)['generationConfig']
            self.assertNotIn('temperature', config)
            self.assertEqual(config['maxOutputTokens'], 2048)
        self.assertEqual(json.loads(image_request.data)['contents'][0]['parts'][1]['inlineData'],
                         {'mimeType': 'image/jpeg', 'data': 'Zml4dHVyZQ=='})
        self.assertIn('Taka Takata 3', json.loads(label_request.data)['contents'][0]['parts'][0]['text'])

    @patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'fixture',
                              'GEMINI_API_KEY_FILE': ''})
    def test_gemini_truncation_retries_but_safety_is_terminal(self):
        def reply(reason, fields=None):
            candidate = {'finishReason': reason}
            if fields is not None:
                candidate['content'] = {'parts': [{'text': json.dumps(fields)}]}
            return 200, json.dumps({'candidates': [candidate]}).encode()

        fields = {'series': 'Asterix', 'title': None, 'author': None, 'number': None,
                  'content_type': 'album'}
        with (tempfile.TemporaryDirectory() as folder, patch('library.file_evidence.time.sleep'),
              patch('library.file_evidence.read_response', side_effect=[
                  reply('MAX_TOKENS', fields), reply('STOP', fields), reply('SAFETY', fields),
              ]) as transport):
            root = Path(folder)
            asset = {}
            self.assertEqual(label_hint_queries(asset, ['Album'], root), [])
            self.assertFalse(asset['label_hint'].get('final'))
            self.assertEqual(label_hint_queries(asset, ['Album'], root), ['Asterix'])
            blocked = {}
            self.assertEqual(label_hint_queries(blocked, ['Blocked album'], root), [])
            self.assertTrue(blocked['label_hint']['final'])
            self.assertEqual(label_hint_queries(blocked, ['Blocked album'], root), [])
            self.assertEqual(transport.call_count, 3)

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

    @patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'fixture',
                              'GEMINI_API_KEY_FILE': '', 'MISTRAL_API_KEY': 'mistral-fixture'})
    def test_gemini_quota_wait_is_shared_by_page_and_label_readers(self):
        with (tempfile.TemporaryDirectory() as folder,
              patch('library.file_evidence.time.time', return_value=1000),
              patch('library.file_evidence.request') as mistral,
              patch('library.file_evidence.gemini_request', return_value=(429, {})) as gemini):
            root = Path(folder)
            self.assertEqual(VisionReader(root).read(b'fixture'), (None, [{'status': 429, 'retry_at': 1300}]))
            asset = {}
            self.assertEqual(label_hint_queries(asset, ['Taka Takata 3'], root), [])
            self.assertEqual(asset['label_hint']['calls'], [{'status': 429, 'retry_at': 1300}])
        gemini.assert_called_once()
        mistral.assert_not_called()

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
        self.catalog.backend.return_value.directory = self.root
        self.catalog.working_set.side_effect = lambda *args, **kwargs: {
            'assets': deepcopy(self.assets), 'origins': {'origin': {'availability': 'validated'}},
        }
        self.catalog.backend.return_value.get.side_effect = lambda kind, key, **kwargs: deepcopy(self.assets.get(key))
        self.catalog.backend.return_value.get_many.side_effect = lambda kind, keys, **kwargs: {
            key: deepcopy(self.assets[key]) for key in keys if key in self.assets}
        self.catalog.prepare.side_effect = lambda state: deepcopy(state)
        self.job_status = 'SUCCESS'
        self.member_errors = set()
        self.unusable_results = set()
        self.two_pages = set()
        self.requests = []
        self.pending_job = None

    def add_asset(self, key, *, arrival=False):
        self.assets[key] = {
            'sha256': key, 'size': 1, 'status': 'validated', 'format': 'cbz', 'pages': 3, 'origins': ['origin'],
            'work_result': {'status': 'review'},
            'barcode': {'asset_sha256': key, 'codes': [], 'method': BARCODE_METHOD,
                        'scanned_at': instant(self.now - timedelta(days=0 if arrival else 1))},
        }

    def test_gemini_backfill_reuses_mistral_pages_without_touching_its_batch(self):
        complete_key, partial_key, pending_key = (letter * 64 for letter in 'abc')
        for key in (complete_key, partial_key, pending_key):
            self.add_asset(key)
        mistral_revision = {key: revision(key) for key in (complete_key, partial_key)}
        first_page = {'page': 1, 'member': '1.jpg', 'image_sha256': image_digest(partial_key.encode()),
                      'fields': json.loads(self.reply()['choices'][0]['message']['content'])}
        self.assets[complete_key]['file_evidence'] = {
            'revision': mistral_revision[complete_key], 'model': 'mistral-medium-2604', 'status': 'ready',
        }
        self.assets[partial_key]['file_evidence'] = {
            'revision': mistral_revision[partial_key], 'model': 'mistral-medium-2604',
            'status': 'provider_unavailable', 'readings': [first_page],
        }
        self.two_pages.add(partial_key)
        batch_path = self.root / 'mistral-batch.json'
        batch_path.write_text(json.dumps({'phase': 'submitted', 'members': {pending_key: {}},
                                          'model': 'mistral-medium-2604', 'next_at': 0}))
        saved = batch_path.read_bytes()
        work = Mock()
        with (patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'fixture',
                                        'GEMINI_API_KEY_FILE': '', 'BOOKSYS_GEMINI_MODEL': ''}),
              patch('library.file_evidence.gemini_request', side_effect=[(200, self.reply('Page 2'))]) as gemini):
            self.assertIsNone(obligation(self.assets[complete_key], complete_key, self.now))
            claim(self.catalog.backend(), work, 'worker', self.now)
            self.assertEqual(work.claim.call_args.kwargs['batch_members'], [pending_key])
            due = obligation(self.assets[partial_key], partial_key, self.now)
            task = Task(due.key, due.stage, partial_key, due.input_revision, due.method,
                        instant(self.now), instant(self.now))
            result = execute(self.catalog, self.root, task, self.now)
        gemini.assert_called_once()
        self.batch.assert_not_called()
        self.sync.assert_not_called()
        self.assertEqual(batch_path.read_bytes(), saved)
        evidence = result.prepared['assets'][partial_key]['file_evidence']
        self.assertEqual([(page['page'], page['provider']) for page in evidence['readings']],
                         [(1, 'mistral'), (2, 'gemini')])
        self.assertEqual(evidence['status'], 'ready')

    @patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'fixture',
                              'GEMINI_API_KEY_FILE': ''})
    def test_evidence_defers_without_decoding_during_gemini_quota_wait(self):
        key = 'a' * 64
        self.add_asset(key, arrival=True)
        del self.assets[key]['barcode']
        retry_at = int(self.now.timestamp()) + 300
        (self.root / 'gemini-clock').write_text(f'{self.now.timestamp()}\n{retry_at}')
        due = obligation(self.assets[key], key, self.now)
        task = Task(due.key, due.stage, key, due.input_revision, due.method,
                    instant(self.now), instant(self.now))
        with (patch('library.file_evidence.time.time', return_value=self.now.timestamp()),
              patch('library.evidence_stage.scan_barcodes') as barcode,
              patch('library.evidence_stage.run') as printed_pages,
              patch('library.file_evidence.gemini_request') as transport):
            result = execute(self.catalog, self.root, task, self.now)
        barcode.assert_not_called()
        printed_pages.assert_not_called()
        transport.assert_not_called()
        self.assertEqual(result.outcome, 'defer')
        self.assertEqual(result.due_at, self.now + timedelta(seconds=300))
        self.assertIsNone(result.prepared)

    def test_metadata_defers_until_gemini_quota_reopens(self):
        from library.business_stages import BusinessStages
        from library.metadata import Providers

        key = 'a' * 64
        self.add_asset(key)
        self.use_store()
        providers = Providers(self.root / 'cache', fetch=lambda url: (200, ''), interval=0)
        stages = BusinessStages(self.catalog, self.root, self.root, providers)
        now = datetime.now(timezone.utc)
        retry_at = int(now.timestamp()) + 300
        with (patch.dict('os.environ', {'BOOKSYS_IDENTIFICATION_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'fixture',
                                        'GEMINI_API_KEY_FILE': '', 'BOOKSYS_SERIES_IDENTIFIED': '1'}),
              patch('library.file_evidence.time.time', return_value=retry_at - 300),
              patch('library.file_evidence.gemini_request', return_value=(429, {})) as gemini):
            stages.discover(self.tasks, now=now, keys=[key])
            actor = WorkActor(self.catalog.backend(), self.work, 'metadata',
                              lambda task, stamp: stages.execute(task, now=stamp))
            self.assertEqual(actor.step(now=now), 'defer')
            self.assertEqual(actor.step(now=now + timedelta(seconds=120)), 'idle')
        gemini.assert_called_once()
        self.sync.assert_not_called()
        hint = self.catalog.get('assets', key)['label_hint']
        self.assertEqual(hint['calls'], [{'status': 429, 'retry_at': retry_at}])

    def render(self, operation, path, payload, dest):
        if operation != 'printed_pages':
            raise AssertionError(operation)
        key = payload['asset_sha256']
        images = []
        for page in (1, 2) if key in self.two_pages else (1,):
            member = f'{page}.jpg'
            (dest / member).write_bytes(key.encode())
            images.append({'page': page, 'member': member, 'source_sha256': key})
        return {'images': images, 'incomplete': False}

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
            job = {'status': self.job_status}
            if self.job_status == 'SUCCESS' or self.member_errors:
                job['output_file'] = 'fixture-output'
            if self.member_errors:
                job['error_file'] = 'fixture-errors'
            return 200, json.dumps(job).encode()
        if path in ('/v1/files/fixture-output/content', '/v1/files/fixture-errors/content'):
            errors = path.endswith('fixture-errors/content')
            results = []
            for request in reversed(self.requests):
                custom_id = request['custom_id']
                if (custom_id in self.member_errors) != errors:
                    continue
                if errors:
                    response = {'status_code': 429, 'body': {}}
                else:
                    body = {} if custom_id in self.unusable_results else self.reply(custom_id.split(':')[0])
                    response = {'status_code': 200, 'body': body}
                results.append(json.dumps({'custom_id': custom_id, 'response': response}))
            return 200, '\n'.join(results).encode()
        self.fail(f'unexpected Mistral endpoint {path}')

    def run_stage(self, key, seconds=0, *, commit=True):
        now = self.now + timedelta(seconds=seconds)
        batch = Batch(self.root / 'mistral-batch.json', VisionReader(self.root).model, 'fixture', now.timestamp())
        advance_batch(self.catalog.backend(), batch, now)
        due = obligation(self.assets[key], key, now)
        task = Task(due.key, due.stage, key, due.input_revision, due.method, instant(now), instant(now))
        result = execute(self.catalog, self.root, task, now)
        if commit and result.prepared:
            self.assets = result.prepared['assets']
        return result

    def use_store(self):
        self.enterContext(patch.dict('os.environ', {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies'}))
        state = empty()
        state['assets'] = self.assets
        for index, (key, asset) in enumerate(self.assets.items(), 1):
            origin = f'origin-{index}'
            asset['origins'] = [origin]
            state['origins'][origin] = {'source': 'fixture', 'pid': 1, 'fid': index,
                'path': f'{origin}.cbz', 'sha256': key, 'availability': 'validated'}
        self.catalog = create_catalog(self, self.root, state)
        store = self.catalog.backend()
        self.tasks = StageTasks(store)
        StageTasks.upgrade(store)
        self.work = work_items_for(store._database)
        self.addCleanup(self.work.close)
        return WorkActor(store, self.work, 'evidence',
                         lambda task, now: execute(self.catalog, self.root, task, now))

    def discover(self, key, now):
        pending = obligation(self.catalog.get('assets', key), key, now)
        self.assertIsNotNone(pending)
        self.tasks.discover(pending, now=now)
        return pending.source

    def test_evidence_routes_commit_printed_evidence_and_finish_the_claim(self):
        backfill, new, barcode = (letter * 64 for letter in 'abc')
        self.add_asset(backfill)
        self.add_asset(new, arrival=True)
        self.add_asset(barcode)
        self.assets[barcode]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Asterix', 'number': '19', 'title': 'Le devin',
        }}
        for key in (backfill, barcode):
            self.assets[key]['barcode']['codes'] = [
                {'ean': '9780306406157', 'isbn': '9780306406157', 'page': 1, 'member': '1.jpg'},
            ]
        self.sync.side_effect = None
        self.sync.return_value = (200, json.dumps(self.reply()).encode())
        actor = self.use_store()
        for key, route, printed in ((backfill, 'backfill', 'ISBN 9780306406157'),
                                    (new, 'new', 'Asterix\nLe devin'),
                                    (barcode, 'barcode', 'ISBN 9780306406157')):
            with self.subTest(route=route):
                self.assertEqual(self.discover(key, self.now), route)
                outcome = actor.step(now=self.now)
                events = self.work.events('evidence', key)
                self.assertEqual(outcome, 'done', events[0][3])
                self.assertEqual(events[0][2], 'done')
                record = self.catalog.get('assets', key)
                self.assertEqual(record['file_evidence']['priority'], route)
                self.assertEqual(record['printed']['pages'][0]['text'], printed)
        self.assertEqual(self.work.counts('evidence'), {'evidence': {'done': 3}})
        self.sync.assert_called_once()
        self.batch.assert_not_called()

    def row(self, key):
        with self.catalog.backend()._database.connection() as db:
            return db.execute("SELECT state,source,attempts FROM work_items WHERE stage='evidence' AND item=%s",
                              (key,)).fetchone()

    def test_time_alone_does_not_invalidate_a_running_or_queued_attempt(self):
        running, queued = (letter * 64 for letter in 'ab')
        for key in (running, queued):
            self.add_asset(key, arrival=True)
        actor = self.use_store()
        later = self.now + timedelta(minutes=10)

        def read(*args, **kwargs):
            if self.sync.call_count == 1:
                self.discover(running, later)  # The scan is no longer recent during the step.
            return 200, json.dumps(self.reply()).encode()

        self.sync.side_effect = read
        self.discover(running, self.now)
        self.assertEqual(actor.step(now=self.now), 'done')
        self.assertEqual(self.row(running), ('done', 'new', 1))
        self.sync.assert_called_once()
        # A queued item that no discovery moved keeps its route when the step starts late.
        self.discover(queued, self.now)
        self.assertEqual(actor.step(now=later), 'done')
        self.assertEqual(self.sync.call_count, 2)
        self.assertEqual(self.catalog.get('assets', queued)['file_evidence']['priority'], 'new')
        self.batch.assert_not_called()

    def test_waiting_and_failed_items_keep_their_route_and_unstarted_items_move_to_batch(self):
        waiting, failed, unstarted = (letter * 64 for letter in 'abc')
        for key in (waiting, failed, unstarted):
            self.add_asset(key, arrival=True)
        actor = self.use_store()
        later = self.now + timedelta(minutes=10)
        self.sync.side_effect = None
        self.sync.return_value = (500, b'')
        self.discover(waiting, self.now)
        self.assertEqual(actor.step(now=self.now), 'defer')
        before = self.row(waiting)
        self.assertEqual(before[:2], ('waiting', 'new'))
        self.discover(failed, self.now)
        self.assertTrue(self.work.fail(self.work.claim('evidence', 'worker', now=self.now, item=failed),
                                       'reader_unavailable', now=self.now))
        self.discover(unstarted, self.now)
        for key in (waiting, failed, unstarted):
            self.discover(key, later)
        self.assertEqual(self.row(waiting), before)
        self.assertEqual(self.row(failed)[:2], ('failed', 'new'))
        self.assertEqual(self.row(unstarted), ('ready', 'backfill', 0))
        self.sync.reset_mock()
        self.sync.return_value = (200, json.dumps(self.reply()).encode())
        self.assertEqual(actor.step(now=self.now + timedelta(minutes=16)), 'done')
        self.sync.assert_called_once()
        self.assertEqual(self.catalog.get('assets', waiting)['file_evidence']['priority'], 'new')

    def test_a_real_input_change_still_supersedes_a_running_attempt(self):
        key = 'a' * 64
        self.add_asset(key, arrival=True)
        self.use_store()
        self.discover(key, self.now)
        claimed = self.work.claim('evidence', 'worker', now=self.now)
        state = self.catalog.read()
        state['assets'][key]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Asterix', 'number': '19', 'title': 'Le devin'}}
        self.catalog.save(state, expected=state['revision'])
        self.discover(key, self.now)
        self.assertEqual(self.row(key), ('claimed', 'barcode', 1))
        self.assertTrue(self.work.done(claimed, now=self.now))
        self.assertEqual(self.row(key), ('ready', 'barcode', 0))

    def test_batch_results_commit_three_members_and_allow_the_next_batch(self):
        members = [letter * 64 for letter in 'abc']
        next_member = 'd' * 64
        for key in [*members, next_member]:
            self.add_asset(key)
        actor = self.use_store()
        from booksys_core.diagnostics import event
        waiting = []
        batch_file = self.root / 'mistral-batch.json'
        submitted_at = self.now + timedelta(minutes=30)

        def capture(value):
            if value['code'] == 'waiting':
                waiting.append(event(**value))
            return True

        with patch('booksys_core.diagnostics._default') as sink:
            sink.emit.side_effect = capture
            for key in members:
                self.assertEqual(self.discover(key, self.now), 'backfill')
                self.assertEqual(actor.step(now=self.now), 'defer')
            self.assertEqual(actor.step(now=submitted_at - timedelta(seconds=1)), 'idle')
            self.batch.assert_not_called()
            self.assertEqual(actor.step(now=submitted_at), 'idle')
        receipt = json.loads(batch_file.read_text())['id']
        self.assertEqual(len(waiting), 3)
        for value in waiting:
            self.assertEqual(value['reason'], 'batch_pending')
            self.assertIn(f'batch_id={receipt}', value['message'])
        with self.catalog.backend()._database.connection() as db:
            errors = db.execute("SELECT last_error FROM work_items WHERE stage='evidence' AND state='waiting'").fetchall()
        self.assertEqual(len(errors), 3)
        for (error,) in errors:
            self.assertTrue(error.startswith('batch_pending '))
            self.assertIn(f'batch_id={receipt}', error)
        self.assertEqual([request['custom_id'] for request in self.requests], [f'{key}:1' for key in members])
        poll_at = submitted_at + timedelta(seconds=POLL_SECONDS)
        for _ in members:
            self.assertEqual(actor.step(now=poll_at), 'done')
        self.assertEqual(self.work.counts('evidence'), {'evidence': {'done': 3}})
        for key in members:
            asset = self.catalog.get('assets', key)
            self.assertEqual(asset['file_evidence']['batch_receipt'], receipt)
            self.assertEqual(asset['printed']['pages'][0]['text'], f'Asterix\n{key}')

        self.discover(next_member, poll_at)
        self.assertEqual(actor.step(now=poll_at), 'defer')
        next_batch = json.loads(batch_file.read_text())
        self.assertNotEqual(next_batch['id'], receipt)
        self.assertEqual(next_batch['phase'], 'collecting')
        self.assertEqual(list(next_batch['members']), [next_member])
        self.assertEqual(self.batch.call_count, 4)
        self.sync.assert_not_called()

    def test_an_excluded_or_manual_member_does_not_hold_the_batch(self):
        blocked, screened, manual, next_member = (letter * 64 for letter in 'abcd')
        for key in (blocked, screened, manual, next_member):
            self.add_asset(key)
        actor = self.use_store()
        for key in (blocked, screened, manual):
            self.discover(key, self.now)
            self.assertEqual(actor.step(now=self.now), 'defer')
        submitted_at = self.now + timedelta(minutes=30)
        self.assertEqual(actor.step(now=submitted_at), 'idle')
        state = self.catalog.read()
        # Metadata excluded one file, a rule names another one, and the third reached the limit.
        state['assets'][screened].update(disposition='exclude', disposition_reason='minor_sexual_content')
        state['assets'][manual]['identification_failures'] = {'count': 3, 'manual': 'three_failed_searches'}
        self.catalog.save(state, expected=state['revision'])

        def rule(state, key, rules=None):
            return 'rule-1' if key == blocked and not state['assets'][key].get('disposition') else ''

        poll_at = submitted_at + timedelta(seconds=POLL_SECONDS)
        with patch('library.content_screen.operator_rule', side_effect=rule):
            for _ in range(4):
                actor.step(now=poll_at)
        self.assertEqual(self.catalog.get('assets', blocked)['operator_block']['rule'], 'rule-1')
        self.assertIn('batch_receipt', self.catalog.get('assets', manual)['file_evidence'])
        self.assertEqual(json.loads((self.root / 'mistral-batch.json').read_text()), {})
        self.discover(next_member, poll_at)
        self.assertEqual(actor.step(now=poll_at), 'defer')
        self.assertEqual(list(json.loads((self.root / 'mistral-batch.json').read_text())['members']), [next_member])

    def test_staged_batch_reopens_metadata_only_when_printed_proof_arrives(self):
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages
        from library.stage_model import METHODS

        unread, retained, barcode = (letter * 64 for letter in 'abc')
        for key in (unread, retained, barcode):
            self.add_asset(key)
        self.assets[retained]['printed'] = printed_evidence(retained, {}, [{
            'page': 2, 'fields': normalize_reply(self.reply('Retained proof')),
        }])
        self.assets[barcode]['barcode']['codes'] = [
            {'ean': '9780306406157', 'isbn': '9780306406157', 'page': 1, 'member': '1.jpg'},
        ]
        actor = self.use_store()
        metadata = WorkActor(self.catalog.backend(), self.work, 'metadata', lambda task, now: 'done')
        discovery = BusinessStages(self.catalog, self.root, self.root, Mock())
        for key in (unread, retained, barcode):
            state = self.catalog.working_set('identify', {'assets': [key]})
            record = state['assets'][key]
            record['stage_metadata'] = {
                'method': METHODS['metadata'], 'evidence': evidence_version(record),
                'next_at': instant(self.now + timedelta(days=7)), 'evaluation': 'previous',
            }
            self.catalog.save(state, expected=state['revision'])
            self.work.add('metadata', key, input_rev='previous', method=METHODS['metadata'], now=self.now)
            self.assertEqual(metadata.step(now=self.now), 'done')
        retained_printed = self.catalog.get('assets', retained)['printed']

        for key in (unread, retained):
            self.assertEqual(self.discover(key, self.now), 'backfill')
            self.assertEqual(actor.step(now=self.now), 'defer')
        self.assertNotIn('printed', self.catalog.get('assets', unread))
        self.assertEqual(self.catalog.get('assets', retained)['printed'], retained_printed)
        self.assertEqual(self.work.counts('metadata'), {'metadata': {'done': 3}})
        discovery.discover(self.tasks, now=self.now, keys=[unread, retained])
        self.assertEqual(self.work.counts('metadata'), {'metadata': {'done': 3}})

        self.assertEqual(self.discover(barcode, self.now), 'backfill')
        self.assertEqual(actor.step(now=self.now), 'done')
        self.assertEqual(self.catalog.get('assets', barcode)['printed']['pages'][0]['text'],
                         'ISBN 9780306406157')
        self.assertEqual(self.work.counts('metadata'), {'metadata': {'done': 2, 'ready': 1}})

        submitted_at = self.now + timedelta(seconds=FILL_SECONDS)
        self.assertEqual(actor.step(now=submitted_at), 'idle')
        finished_at = submitted_at + timedelta(seconds=POLL_SECONDS)
        for key in (unread, retained):
            self.assertEqual(actor.step(now=finished_at), 'done')
            self.assertEqual(self.catalog.get('assets', key)['printed']['pages'][0]['text'], f'Asterix\n{key}')
        self.assertEqual(self.work.counts('metadata'), {'metadata': {'ready': 3}})

    def test_metadata_method_reopens_task_without_rereading_pages(self):
        from library.automatic import evidence_version
        from library.business_stages import BusinessStages
        from library.metadata import Providers
        from library.stage_model import METHODS

        key = 'a' * 64
        self.add_asset(key)
        asset = self.assets[key]
        asset['printed'] = printed_evidence(key, {}, [{
            'page': 1, 'fields': normalize_reply(self.reply()),
        }])
        asset['file_evidence'] = {'revision': revision(key), 'status': 'ready'}
        self.use_store()
        state = self.catalog.working_set('identify', {'assets': [key]})
        record = state['assets'][key]
        record['stage_metadata'] = {
            'method': 'metadata-step-v11-file-evidence', 'evidence': evidence_version(record),
            'next_at': instant(self.now + timedelta(days=7)), 'evaluation': 'previous',
        }
        self.catalog.save(state, expected=state['revision'])

        def read_label(path: str, api_key: str, *, data: bytes) -> tuple[int, bytes]:
            self.assertEqual((path, api_key), ('/v1/chat/completions', 'fixture'))
            messages = json.loads(data)['messages']
            self.assertEqual([message['role'] for message in messages], ['system', 'user'])
            self.assertEqual(json.loads(messages[1]['content']), {'labels': ['origin-1']})
            fields = {'series': None, 'number': None, 'title': None, 'author': None, 'content_type': 'unknown'}
            return 200, json.dumps({'choices': [{'finish_reason': 'stop',
                                                'message': {'content': json.dumps(fields)}}]}).encode()

        self.sync.side_effect = read_label
        providers = Providers(self.root / 'cache', fetch=lambda url: (200, ''), interval=0)
        with patch.dict('os.environ', {'BOOKSYS_SERIES_IDENTIFIED': '1'}):
            stages = BusinessStages(self.catalog, self.root, self.root, providers)
            stages.discover(self.tasks, now=self.now, keys=[key])
            actor = WorkActor(self.catalog.backend(), self.work, 'metadata',
                              lambda task, now: stages.execute(task, now=now))
            self.assertEqual(actor.step(now=self.now), 'done', self.work.events('metadata', key))

        record = self.catalog.get('assets', key)
        self.assertEqual(record['stage_metadata']['method'], METHODS['metadata'])
        self.assertEqual(record['printed'], asset['printed'])
        self.assertEqual(record['work_result']['evidence']['series_queries'],
                         {'Asterix': ['printed'], 'Le devin': ['printed']})
        self.assertEqual(record['label_hint']['method'], 'label-hint-mistral-v1')
        self.assertFalse(self.work.counts('evidence').get('evidence'))
        self.sync.assert_called_once()
        self.batch.assert_not_called()

    def test_retained_assets_share_one_job_and_cache_results_by_asset(self):
        for key in ('asset-a', 'asset-b'):
            self.add_asset(key)
            self.assertEqual(self.run_stage(key).outcome, 'defer')
        self.assertEqual(self.run_stage('asset-a', FILL_SECONDS).outcome, 'defer')
        self.assertEqual([row['custom_id'] for row in self.requests], ['asset-a:1', 'asset-b:1'])
        self.assertEqual(self.pending_job['endpoint'], '/v1/chat/completions')
        self.assertEqual(self.pending_job['input_files'], ['fixture-input'])
        self.assertEqual(self.pending_job['model'], 'mistral-medium-2604')
        first_body = self.requests[0]['body']
        self.assertEqual(first_body['response_format'], {'type': 'json_object'})
        self.assertEqual(first_body['messages'][0]['content'][1]['image_url'],
                         'data:image/jpeg;base64,YXNzZXQtYQ==')
        self.job_status = 'RUNNING'
        self.assertEqual(self.run_stage('asset-b', FILL_SECONDS + POLL_SECONDS).outcome, 'defer')
        self.job_status = 'SUCCESS'
        finished_at = FILL_SECONDS + 2 * POLL_SECONDS
        self.assertEqual(self.run_stage('asset-b', finished_at, commit=False).outcome, 'done')
        self.assertEqual(self.run_stage('asset-b', finished_at + 1).outcome, 'done')
        self.assertEqual(self.run_stage('asset-a', finished_at + 1).outcome, 'done')
        self.assertEqual(self.batch.call_count, 5)
        for key, asset in self.assets.items():
            self.assertEqual(asset['printed']['pages'][0]['source_sha256'], key)
            self.assertEqual(asset['printed']['pages'][0]['text'], f'Asterix\n{key}')
            self.assertIsNone(obligation(asset, key, self.now + timedelta(days=1)))
        self.sync.assert_not_called()

    def test_batch_recovers_failed_work_and_persists_per_member_errors(self):
        failed, rejected, healthy, following, unusable = (letter * 64 for letter in 'abcde')
        for key in (failed, rejected, healthy, following, unusable):
            self.add_asset(key)
        self.two_pages.add(rejected)
        actor = self.use_store()
        for key in (failed, rejected, healthy, unusable):
            self.discover(key, self.now)
            self.assertEqual(actor.step(now=self.now), 'defer')
        failed_claim = self.work.claim_item('evidence', failed, 'fixture', now=self.now)
        self.assertIsNotNone(failed_claim)
        self.assertTrue(self.work.fail(failed_claim, 'fixture failure', now=self.now))
        self.job_status = 'TIMEOUT_EXCEEDED'
        self.member_errors.add(f'{rejected}:2')
        self.unusable_results.add(f'{unusable}:1')
        submitted_at = self.now + timedelta(seconds=FILL_SECONDS)
        actor.step(now=submitted_at)
        receipt = json.loads((self.root / 'mistral-batch.json').read_text())['id']

        # A worker that resumes at the local deadline still reads the provider job.
        finished_at = submitted_at + timedelta(seconds=JOB_SECONDS)
        for _ in range(4):
            actor.step(now=finished_at)
        for key in (failed, healthy):
            asset = self.catalog.get('assets', key)
            self.assertEqual(asset['file_evidence']['batch_receipt'], receipt)
            self.assertEqual(asset['printed']['pages'][0]['text'], f'Asterix\n{key}')
        evidence = self.catalog.get('assets', rejected)['file_evidence']
        self.assertEqual(evidence['batch_receipt'], receipt)
        self.assertEqual(evidence['status'], 'batch_unavailable')
        self.assertEqual(evidence['calls'], [{'page': 1, 'status': 200}, {'page': 2, 'status': 429}])
        self.assertEqual([page['page'] for page in evidence['readings']], [1])
        invalid = self.catalog.get('assets', unusable)['file_evidence']
        self.assertEqual((invalid['batch_receipt'], invalid['status']), (receipt, 'batch_unavailable'))
        self.assertEqual(self.work.counts('evidence'), {'evidence': {'done': 2, 'waiting': 2}})

        self.discover(following, finished_at)
        actor.step(now=finished_at)
        next_batch = json.loads((self.root / 'mistral-batch.json').read_text())
        self.assertNotEqual(next_batch['id'], receipt)
        self.assertEqual(list(next_batch['members']), [following])
        self.assertEqual(self.batch.call_count, 5)

        next_submitted_at = finished_at + timedelta(seconds=FILL_SECONDS)
        actor.step(now=next_submitted_at)
        self.job_status = 'SUCCESS'
        self.member_errors.clear()
        retry_at = next_submitted_at + timedelta(seconds=POLL_SECONDS)
        self.assertEqual(actor.step(now=retry_at), 'done')
        self.assertEqual(actor.step(now=retry_at), 'defer')
        self.assertEqual(actor.step(now=retry_at), 'defer')
        actor.step(now=retry_at + timedelta(seconds=FILL_SECONDS))
        self.assertEqual([request['custom_id'] for request in self.requests], [f'{rejected}:2', f'{unusable}:1'])
        self.sync.assert_not_called()

    def test_backfill_accumulates_to_64_members_before_the_deadline(self):
        keys = [f'{index:064x}' for index in range(65)]
        for key in keys:
            self.add_asset(key)
        actor = self.use_store()
        for key in keys:
            self.discover(key, self.now)

        for index in range(64):
            now = self.now + timedelta(seconds=index * 25)
            self.assertEqual(actor.step(now=now), 'defer')
            self.batch.assert_not_called()

        self.assertEqual(actor.step(now=now + timedelta(seconds=1)), 'idle')
        self.assertEqual([row['custom_id'] for row in self.requests], [f'{key}:1' for key in keys[:64]])
        self.assertEqual(self.batch.call_count, 2)  # Upload and submit.
        self.assertEqual(self.work.counts('evidence'), {'evidence': {'ready': 1, 'waiting': 64}})
        self.sync.assert_not_called()

    def test_waiting_job_polls_once_per_interval_without_claiming_backfill(self):
        members = [f'{index:064x}' for index in range(17)]
        backlog, barcode, arrival = (letter * 64 for letter in 'abc')
        submitted_at = self.now + timedelta(seconds=FILL_SECONDS)
        for key in [*members, backlog, barcode, arrival]:
            self.add_asset(key, arrival=key == arrival)
        self.assets[arrival]['barcode']['scanned_at'] = instant(submitted_at)
        self.assets[barcode]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Asterix', 'number': '19', 'title': 'Le devin',
        }}
        self.sync.side_effect = None
        self.sync.return_value = (200, json.dumps(self.reply()).encode())
        actor = self.use_store()
        for index, key in enumerate(members):
            now = self.now + timedelta(seconds=index * 3)
            self.discover(key, now)
            self.assertEqual(actor.step(now=now), 'defer')

        for key in (backlog, barcode, arrival):
            self.discover(key, submitted_at)
        self.job_status = 'RUNNING'
        self.assertEqual(actor.step(now=submitted_at), 'done')
        self.assertEqual(actor.step(now=submitted_at), 'done')
        before = {key: self.work.events('evidence', key) for key in [*members, backlog]}

        for elapsed in (1, 15, 59, 60, 61, 119):
            self.assertEqual(actor.step(now=submitted_at + timedelta(seconds=elapsed)), 'idle')
        self.assertEqual({key: self.work.events('evidence', key) for key in before}, before)
        self.assertEqual(self.batch.call_count, 3)  # Upload, submit, one scheduled poll.
        self.assertEqual([row['custom_id'] for row in self.requests], [f'{key}:1' for key in members])
        self.sync.assert_called_once()

        self.job_status = 'SUCCESS'
        finished_at = submitted_at + timedelta(seconds=120)
        for _ in members:
            self.assertEqual(actor.step(now=finished_at), 'done')
        self.assertEqual(actor.step(now=finished_at), 'defer')
        self.assertEqual(self.work.counts('evidence'), {'evidence': {'done': 19, 'waiting': 1}})

    def test_failed_or_expired_job_leaves_assets_due_and_metadata_eligible(self):
        for seconds, status in ((0, 'FAILED'), (3600, 'TIMEOUT_EXCEEDED')):
            with self.subTest(status=status):
                key = f'asset-{status}'
                self.job_status = status
                self.add_asset(key)
                self.assertEqual(self.run_stage(key, seconds).outcome, 'defer')
                self.assertEqual(self.run_stage(key, seconds + FILL_SECONDS).outcome, 'defer')
                finished_at = seconds + FILL_SECONDS + POLL_SECONDS
                failure = self.run_stage(key, finished_at)
                self.assertEqual(failure.outcome, 'defer')
                self.assertGreater(failure.due_at, self.now + timedelta(seconds=finished_at))
                self.assertEqual(failure.diagnostic['reason'], 'batch_unavailable')
                self.assertIn('batch_id=', failure.diagnostic['message'])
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
        self.run_stage('asset-b', FILL_SECONDS)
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

    def test_unavailable_reader_reports_the_filtered_open_failure(self):
        key = 'a' * 64
        self.add_asset(key)
        actor = self.use_store()
        self.discover(key, self.now)
        with patch('library.evidence_stage.resolve_asset', side_effect=OSError('Archive mount missing https://private.invalid/archive')), \
             patch('booksys_core.diagnostics._default') as sink:
            self.assertEqual(actor.step(now=self.now), 'retry')
        waiting = [args[0] for args, _ in sink.emit.call_args_list if args[0]['code'] == 'waiting']
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]['reason'], 'reader_unavailable')
        self.assertEqual(waiting[0]['exception_type'], 'OSError')
        self.assertIn('Archive mount missing', waiting[0]['message'])
        self.assertNotIn('private.invalid', waiting[0]['message'])
        with self.catalog.backend()._database.connection() as db:
            error = db.execute("SELECT last_error FROM work_items WHERE stage='evidence'").fetchone()[0]
        self.assertIn('reader_unavailable exception_type=OSError', error)
        self.assertIn('Evidence asset could not be opened: Archive mount missing', error)
        self.assertNotIn('private.invalid', error)

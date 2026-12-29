import unittest

class SchedulingTests(unittest.TestCase):


    def test_saved_queue_candidate_scan_needs_no_live_package_reads(self):
        from library.scheduling import routing_candidates
        source = 'https://bookys-ebooks.com/comics/fixture'
        entry = {'status': 'queued', 'package_id': 7, 'primary_links': ['https://host/one']}
        queue = [{'pid': 7, 'links': [{'fid': 4, 'url': 'https://host/one', 'status': 0}]}]
        state = {'origins': {'o': {'source': source, 'pid': 7, 'fid': 4, 'availability': 'validated'}}}
        self.assertEqual(routing_candidates(queue, {source: entry}, state, {}), [source])
        queue[0]['links'][0]['status'] = 12
        self.assertEqual(routing_candidates(queue, {source: entry}, state, {}), [])
        journal = {'packages': {'7': {'phase': 'stopped', 'kind': 'park'}}}
        self.assertEqual(routing_candidates(queue, {source: entry}, state, journal), [])

    def test_native_routing_uses_only_terminal_download_failure(self):
        from unittest.mock import patch
        from library.scheduling import routing_candidates

        source = 'https://source.example/comics/fixture'
        url = 'https://primary.example/part'
        entry = {'status': 'queued', 'package_id': 7, 'primary_links': [url]}
        queue = [{'pid': 7, 'links': [{'fid': 4, 'url': url, 'status': 8}]}]
        state = {'origins': {}}
        with patch.dict('os.environ', BOOKSYS_NATIVE_DOWNLOAD_HOSTS='primary.example,fallback.example'):
            self.assertEqual(routing_candidates(queue, {source: entry}, state, {}), [source])
            queue[0]['links'][0]['status'] = 6  # temporary offline
            self.assertEqual(routing_candidates(queue, {source: entry}, state, {}), [])

    def test_completed_truncated_image_can_route_but_partial_or_changed_input_waits(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from library.scheduling import routing_candidates
        from mirror_routing import route_package

        source = 'https://fixture.bookys-ebooks.com/comics/example'
        url = 'https://primary.example/one'
        entry = {'status': 'queued', 'package_id': 7, 'name': 'Booksys-fixture',
                 'primary_host': 'primary', 'primary_links': [url]}
        package = {'pid': 7, 'name': entry['name'], 'folder': 'original', 'dest': 1,
                   'links': [{'fid': 4, 'url': url, 'status': 0}]}
        origin = {'source': source, 'pid': 7, 'fid': 4, 'availability': 'rejected'}
        state = {'origins': {'o': origin}}
        client = Mock(admission=None, mutation=None)
        client.call.return_value = package
        with TemporaryDirectory() as temp, patch('mirror_routing.NativeHistory') as history, \
                patch.dict('os.environ', BOOKSYS_NATIVE_DOWNLOAD_HOSTS='primary.example'):
            history.return_value.retirements.return_value = {'schema': 1, 'acquisitions': {}}
            history.return_value.routing.return_value = {'schema': 1, 'packages': {}}
            root = Path(temp)
            for status, reason, eligible in (
                (0, 'OSError: image file is truncated (2 bytes not processed)', True),
                (12, 'OSError: image file is truncated (2 bytes not processed)', False),
                (0, 'Bundle source changed since extraction intent', False),
                (0, 'image decoding timed out', False),
            ):
                with self.subTest(status=status, reason=reason):
                    package['links'][0]['status'] = status
                    origin['reason'] = reason
                    self.assertEqual(routing_candidates([package], {source: entry}, state, {}),
                                     [source] if eligible else [])
                    result = route_package(client, source, entry, {}, state, root / 'in',
                                           root / 'routing.yaml')
                    self.assertEqual(result['outcome'], 'exhausted' if eligible else 'pending')

    def test_native_fallback_uses_qualified_complete_set_or_leaves_failure_in_pyload(self):
        from copy import deepcopy
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from mirror_routing import route_package

        source = 'https://fixture.bookys-ebooks.com/comics/example'
        primary = ['https://primary.example/one', 'https://primary.example/two']
        alternative = ['https://fallback.example/one', 'https://fallback.example/two']
        entry = {'status': 'queued', 'package_id': 7, 'name': 'Booksys-fixture',
                 'primary_host': 'primary', 'primary_links': primary}
        record = {'complete_hosters': ['*'], 'downloads': {
            'a': {'hoster': 'short', 'urls': ['https://short.example/one']},
            'b': {'hoster': 'unqualified', 'urls': ['https://unqualified.example/one',
                                                   'https://unqualified.example/two']},
            'c': {'hoster': 'primary', 'urls': primary},
            'd': {'hoster': 'fallback', 'urls': alternative},
        }}
        package = {'pid': 7, 'name': entry['name'], 'folder': 'original', 'dest': 1,
                   'links': [{'fid': fid, 'url': url, 'status': 8} for fid, url in enumerate(primary, 11)]}
        fallback = {'pid': 8, 'folder': 'alternate', 'dest': 0,
                    'links': [{'fid': fid, 'url': url, 'status': 3} for fid, url in enumerate(alternative, 21)]}
        client = Mock(admission=None, mutation=None)

        def call(method, **parameters):
            if method == 'get_package_data':
                return package if parameters['package_id'] == 7 else fallback
            if method == 'move_package':
                target = package if parameters['package_id'] == 7 else fallback
                target['dest'] = parameters['destination']
            if method == 'add_package':
                self.assertEqual(parameters['links'], alternative)
                fallback['name'] = parameters['name']
                return 8
            if method in ('get_queue', 'get_collector', 'status_downloads'):
                return []
            self.assertEqual(method, 'move_package')

        client.call.side_effect = call
        with TemporaryDirectory() as temp, patch('mirror_routing.NativeHistory') as history:
            journal = Path(temp) / 'routing.yaml'
            saved = {'schema': 1, 'packages': {}}
            history.return_value.retirements.return_value = {'schema': 1, 'acquisitions': {}}
            history.return_value.routing.side_effect = lambda: deepcopy(saved)
            history.return_value.route.side_effect = lambda pid, value: saved['packages'].update({pid: deepcopy(value)})
            with patch.dict('os.environ', BOOKSYS_NATIVE_DOWNLOAD_HOSTS='short.example,primary.example'):
                result = route_package(client, source, entry, record, {'origins': {}}, Path(temp) / 'in',
                                       journal, apply=True)
                self.assertEqual(result['outcome'], 'exhausted')
                self.assertEqual([call.args[0] for call in client.call.call_args_list], ['get_package_data'])
            with patch.dict('os.environ',
                            BOOKSYS_NATIVE_DOWNLOAD_HOSTS='short.example,primary.example,fallback.example'), \
                    patch('mirror_routing.time.time', return_value=1000) as clock:
                reception = Path(temp) / 'in'
                result = route_package(client, source, entry, record, {'origins': {}}, reception, journal, apply=True)
                self.assertEqual(result, {'outcome': 'fallback_wait', 'pid': 7, 'due_at': 1060})
                self.assertEqual(package['dest'], 0)
                self.assertNotIn('add_package', [call.args[0] for call in client.call.call_args_list])

                clock.return_value = 1059
                result = route_package(client, source, entry, record, {'origins': {}}, reception, journal, apply=True)
                self.assertEqual(result['outcome'], 'fallback_wait')
                self.assertNotIn('add_package', [call.args[0] for call in client.call.call_args_list])

                clock.return_value = 1060
                result = route_package(client, source, entry, record, {'origins': {}}, reception, journal, apply=True)
                self.assertEqual(result, {'outcome': 'fallback_active', 'pid': 7, 'attempt_pid': 8})
                self.assertEqual(fallback['dest'], 1)

                fallback['links'][0]['status'] = 8
                result = route_package(client, source, entry, record, {'origins': {}}, reception, journal, apply=True)
                self.assertEqual(result['outcome'], 'unchanged')
                self.assertEqual([call.args[0] for call in client.call.call_args_list].count('add_package'), 1)

    def test_routing_reuses_the_initial_hash_and_checks_for_drift_after_parking(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from booksys_core.errors import CollectionError
        from library.readers import sha256
        from mirror_routing import route_package

        source = 'https://fixture.bookys-ebooks.com/comics/example'
        url = 'https://primary.example/one'
        entry = {'package_id': 7, 'name': 'Booksys-fixture', 'primary_links': [url]}
        package = {'pid': 7, 'name': entry['name'], 'folder': 'original', 'dest': 1,
                   'links': [{'fid': 11, 'url': url, 'name': 'book.cbz', 'status': 0}]}
        hashed = []

        def observe_hash(path):
            if package['dest'] == 1:
                hashed.append(path)
            return sha256(path)

        with TemporaryDirectory() as temp, patch('mirror_routing.NativeHistory') as history, \
                patch('mirror_routing.sha256', side_effect=observe_hash):
            root = Path(temp)
            reception = root / 'in'
            file = reception / 'original/book.cbz'
            file.parent.mkdir(parents=True)
            file.write_bytes(b'old')
            history.return_value.retirements.return_value = {'schema': 1, 'acquisitions': {}}
            history.return_value.routing.return_value = {'schema': 1, 'packages': {}}
            state = {'origins': {'o': {'source': source, 'pid': 7, 'fid': 11,
                                       'availability': 'validated', 'sha256': sha256(file)}}}

            def call(method, **params):
                if method == 'get_package_data':
                    return package
                if method == 'move_package':
                    package['dest'] = params['destination']
                    file.write_bytes(b'different size')
                    return None
                if method == 'status_downloads':
                    return []
                self.fail(method)

            client = Mock(admission=None, mutation=None)
            client.call.side_effect = call
            with self.assertRaisesRegex(CollectionError, 'Completed source changed during routing'):
                route_package(client, source, entry, {}, state, reception, root / 'routing.yaml', apply=True)
            self.assertEqual(hashed, [file])
            self.assertEqual(history.return_value.route.call_args.args[1]['phase'], 'parked')

    def test_native_fallback_delay_recovers_a_stopped_package_without_writes(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from library.native_stages import NativeStages
        from library.stage_model import Obligation, Task

        source = 'https://source.example/comics/fixture'
        url = 'https://primary.example/part'
        entry = {'name': 'Booksys-fixture', 'package_id': 7}
        operation = {'phase': 'stopped', 'kind': 'fallback', 'source': source,
                     'fallback_not_before': 1060, 'original_files': [[4, url]]}
        package = {'pid': 7, 'name': entry['name'], 'dest': 0, 'links': [{'fid': 4, 'url': url}]}
        work = Obligation('routing', 'source-test', 'revision', 'method')
        task = Task(work.key, work.stage, work.entity, work.input_revision, work.method, None,
                    '2026-01-01T00:00:00+00:00')
        with TemporaryDirectory() as temp, patch('library.native_stages.NativeHistory') as history, \
                patch('booksys_core.network_admission.NativeMutation') as mutation:
            directory = Path(temp)
            client = Mock()
            client.admission.path = directory / 'budget.yaml'
            client.call.side_effect = [package, []]
            stage = NativeStages(Mock(), directory / 'in', directory, directory, browser=None, client=client)
            stage.binding = Mock(return_value=(source, entry, {}))
            history.return_value.routing.return_value = {'packages': {'7': operation}}
            mutation.return_value.read.return_value = {'state': 'resolved'}
            from contextlib import nullcontext
            mutation.return_value.hold.return_value = nullcontext()

            outcome, proof = stage.receipt(task)
            self.assertEqual(outcome, 'absent')
            self.assertTrue(proof.startswith('routing-readback:'))
            self.assertEqual([call.args[0] for call in client.call.call_args_list],
                             ['get_package_data', 'status_downloads'])

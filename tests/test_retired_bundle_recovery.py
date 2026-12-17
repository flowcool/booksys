"""Recover a released bundle through offline discovery and its normal workers."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from library.intake import receive
from postgres_fixture import create_catalog
from test_library_bundles import SOURCE, comic, inputs


class RetiredBundleRecoveryTests(unittest.TestCase):
    def test_old_retirement_cannot_supply_a_reacquired_submission(self) -> None:
        from typing import Any
        from retirement_history import intake_packages

        old: dict[str, Any] = {'pid': 1, 'name': 'Booksys-old', 'retirement_source': SOURCE}
        live: dict[str, Any] = {'pid': 1, 'name': 'Booksys-new'}
        submission: dict[str, Any] = {'package_id': 1, 'name': 'Booksys-new'}
        retirement: dict[str, Any] = {'phase': 'retired', 'source': SOURCE,
            'submission': {'package_id': 1, 'name': 'Booksys-old'}, 'packages': {'1': old}}
        self.assertEqual(intake_packages({1: old}, SOURCE, submission, retirement), {})
        self.assertEqual(intake_packages({1: live}, SOURCE, submission, retirement), {1: live})

    def test_discovery_recovers_retired_bundle_when_pyload_reuses_its_pid(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from library.admission import projection
        from library.intake import intake_revision
        from library.operational_state import CollectorState, NativeHistory, RuntimeObservation
        from library.primitives import digest
        from library.stage_model import METHODS
        from library.stage_runtime import StageRuntime
        from library.work_items import WorkItems
        from retirement_history import evidence_digest

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, source_file, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            catalog = create_catalog(self, root / 'state')
            database = catalog.backend()._database
            WorkItems.upgrade(database)
            work = WorkItems(database)
            self.addCleanup(work.close)
            workdir = root / 'decoder-work'
            workdir.mkdir()
            package = queue[0]
            submission = journal['submissions'][SOURCE]
            package['name'] = submission['name'] = 'Booksys-old'
            package['links'][0]['url'] = 'https://files.invalid/old'
            submission['links'] = [package['links'][0]['url']]
            retired = {'source': SOURCE, 'submission': submission, 'packages': {'1': package},
                       'phase': 'retired', 'created_at': '2026-11-30T00:00:00+00:00',
                       'origins': {}, 'files': {}, 'routing': {}, 'unrelated': {}, 'release': True}
            retired['evidence_digest'] = evidence_digest(retired)
            collector = CollectorState(root, database=database)
            collector.capture(SOURCE, {**captured['items'][SOURCE], 'downloads': {}})
            collector.submission(SOURCE, submission)
            at = datetime(2026, 12, 2, tzinfo=timezone.utc)
            with patch('library.decode.WORK_ROOT', str(workdir)), \
                    patch('library.intake.EXTERNAL_ROOT', root / 'absent'), \
                    patch('library.stage_runtime.require_nas'), \
                    patch.dict('os.environ', BOOKSYS_WORK_STAGES='intake,copies,evidence'):
                state = receive(catalog, reception, captured, journal, queue, stable_seconds=0)
                key, = state['assets']
                child_id, = state['assets'][key]['origins']
                parent_id = state['origins'][child_id]['parent_origin']
                state['assets'][key]['work_result'] = {'status': 'identified', 'work': {
                    'family': 'BD', 'series': 'Synthetic', 'number': 1, 'title': 'A Retained Album'}}
                for oid in (parent_id, child_id):
                    state['origins'][oid]['availability'] = 'package_missing'
                catalog.save(state, expected=state['revision'])

                NativeHistory(root, database=database).retire(SOURCE, retired)
                RuntimeObservation(database).publish([
                    {'pid': 1, 'name': 'Booksys-new', 'folder': 'new', 'links': [
                        {'fid': 1, 'url': 'https://files.invalid/new', 'name': 'other.cbz', 'status': 0}]}],
                    at=at.timestamp(), remaining=None, overshoot=None)
                source_key = 'source-' + digest(SOURCE)
                previous, _ = intake_revision(reception, [{**package, 'retirement': 'retired'}], SOURCE)
                work.add('intake', source_key, input_rev=previous, method=METHODS['intake'], now=at)
                prior = work.claim('intake', 'old-release', now=at)
                self.assertIsNotNone(prior)
                work.done(prior, now=at)

                runtime = StageRuntime(root, reception, root, providers=None, client=None,
                                       browser=None, isolated=True)
                runtime.discover_business(now=at)
                self.assertIsNone(work.claim('copies', 'before-repair', now=at))
                runtime.native.discover_intake(runtime.tasks, now=at)
                intake = runtime.actor('intake')
                self.addCleanup(intake.work.close)
                self.assertEqual(intake.step(now=at), 'done')
                self.assertEqual(catalog.get('origins', parent_id)['availability'], 'bundle')
                child = catalog.get('origins', child_id)
                self.assertEqual((child['availability'], child['sha256']), ('validated', key))
                runtime.native.discover_intake(runtime.tasks, now=at)
                self.assertIsNone(work.claim('intake', 'unchanged-snapshot', now=at))

                from library.reader_inputs import fingerprint, sha256
                from library.relocation import matches_retained

                original = list(fingerprint(source_file))
                relocated = [original[0] + 1, original[1] + 1, *original[2:4], original[4] + 1]
                remounted = [relocated[0] + 1, *relocated[1:]]
                receipt = root / 'relocation.json'
                receipt.write_text(json.dumps({'schema': 1, 'files': {str(source_file): {
                    'original': original, 'relocated': relocated, 'sha256': sha256(source_file)}}}))
                receipt.chmod(0o400)

                def after_remount(path):
                    return tuple(remounted) if path == source_file else fingerprint(path)

                state = catalog.working_set('admit', {'assets': [key]})
                from library.bundle_worker import POLICY as BUNDLE_POLICY
                from library.intake import GENERIC_ARCHIVE_POLICY, decoder_readiness
                from library.readers import READER_POLICY

                parent = state['origins'][parent_id]
                parent.pop('bundle')
                parent.update(availability='rejected', fingerprint=relocated,
                              reason='Bundle source changed since extraction intent',
                              bundle_engine_policy=digest({'bundle': BUNDLE_POLICY, 'reader': READER_POLICY,
                                  'decoder_readiness': decoder_readiness(), 'generic_archive': GENERIC_ARCHIVE_POLICY}))
                state['origins'][child_id]['availability'] = 'package_missing'
                catalog.save(state, expected=state['revision'])

                with patch('library.intake.fingerprint', after_remount), \
                        patch('library.bundles.fingerprint', after_remount), \
                        patch('library.relocation.fingerprint', after_remount), \
                        patch.dict('os.environ', BOOKSYS_RELOCATION_RECEIPT=str(receipt),
                                   BOOKSYS_REPLAY_RETIRED_INTAKE=''):
                    self.assertFalse(matches_retained(source_file, original, sha256(source_file)))
                    self.assertFalse(matches_retained(source_file, original, '0' * 64, allow_remount=True))
                    # The prior worker finished this exact revision without restoring the child.
                    revision, _ = intake_revision(reception, [{**package, 'retirement': 'retired'}],
                                                  SOURCE, retired_recovery=True)
                    work.add('intake', source_key, input_rev=revision, method=METHODS['intake'], now=at)
                    prior = work.claim('intake', 'pre-remount-fix', now=at)
                    self.assertIsNotNone(prior)
                    work.done(prior, now=at)
                    with patch.dict('os.environ', BOOKSYS_REPLAY_RETIRED_INTAKE='source-' + '0' * 64):
                        runtime.native.discover_intake(runtime.tasks, now=at)
                        self.assertIsNone(work.claim('intake', 'unrelated-replay', now=at))
                    with patch.dict('os.environ', BOOKSYS_REPLAY_RETIRED_INTAKE=source_key):
                        runtime.native.discover_intake(runtime.tasks, now=at)
                        self.assertEqual(intake.step(now=at), 'done')
                        self.assertEqual(catalog.get('origins', parent_id)['availability'], 'bundle')
                        self.assertEqual(catalog.get('origins', child_id)['availability'], 'validated')
                        runtime.native.discover_intake(runtime.tasks, now=at)
                        self.assertIsNone(work.claim('intake', 'replay-already-completed', now=at))
                    runtime.native.discover_intake(runtime.tasks, now=at)
                    self.assertIsNone(work.claim('intake', 'replay-option-removed', now=at))

                    with patch('library.stage_runtime.time',
                               SimpleNamespace(monotonic=lambda: runtime._done_at + 301)):
                        runtime.discover_business(now=at)
                    copies = runtime.actor('copies')
                    self.addCleanup(copies.work.close)
                    desired = projection(catalog.working_set('admit', {'assets': [key]}), key)
                    self.assertEqual(copies.step(now=at), 'done')
                    admission = catalog.get('assets', key)['admission']
                    self.assertEqual((admission['status'], admission['signature']), ('classified', desired['signature']))
                    self.assertTrue((root / 'library' / desired['target'] / 'book.cbz').is_file())

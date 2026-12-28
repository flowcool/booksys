from postgres_fixture import create_catalog
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from library.catalog import Catalog, LibraryError
from library.intake import receive
from test_library_intake import SOURCE
from test_library_readers import image_bytes


def comic():
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr(zipfile.ZipInfo('001.png', date_time=(2020, 1, 1, 0, 0, 0)), image_bytes())
    return data.getvalue()


def inputs(root, members):
    reception = root / 'reception'
    reception.mkdir()
    path = reception / 'bundle.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members:
            archive.writestr(name, data)
    captured = {'items': {SOURCE: {'title': 'Bundle title is not child identity'}}}
    journal = {'submissions': {SOURCE: {'status': 'queued', 'package_id': 1, 'name': 'tracked'}}}
    queue = [{'pid': 1, 'name': 'tracked', 'folder': '.', 'links': [
        {'fid': 1, 'name': path.name, 'status': 0, 'size': path.stat().st_size}]}]
    return reception, path, captured, journal, queue


class BundleTests(unittest.TestCase):

    def test_finished_generic_image_archive_becomes_one_asset(self):
        from library.bundle_worker import POLICY
        from library.intake import decoder_readiness
        from library.primitives import digest
        from library.readers import READER_POLICY, fingerprint

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, parent, captured, journal, queue = inputs(root, [('01.png', image_bytes())])
            store = create_catalog(self, root / 'state')
            work = root / 'work'
            work.mkdir()
            link = queue[0]['links'][0]
            with patch('library.decode.WORK_ROOT', str(work)):
                link['status'] = 7
                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                self.assertFalse(state['assets'])
                origin, = state['origins'].values()
                origin.update(availability='rejected', fingerprint=list(fingerprint(parent)),
                              bundle_engine_policy=digest({'bundle': POLICY, 'reader': READER_POLICY,
                                                           'decoder_readiness': decoder_readiness()}),
                              reason='Bundle contains unknown, recursive or mixed loose content')
                store.save(state, expected=state['revision'])
                link['status'] = 0
                state = receive(store, reception, captured, journal, queue, stable_seconds=0, incremental=True)
                key, = state['assets']
                origin, = state['origins'].values()
                self.assertEqual((origin['availability'], origin['sha256']), ('validated', key))
                self.assertNotIn('bundle', origin)
                self.assertEqual(state['assets'][key]['page_manifest'][0]['name'], '01.png')
                self.assertEqual(state['assets'][key]['format'], 'cbz')
                with patch('library.intake.inspect_file', side_effect=AssertionError('Repeated validation')):
                    state = receive(store, reception, captured, journal, queue, stable_seconds=0, incremental=True)
                self.assertEqual(list(state['assets']), [key])

    def test_multi_volume_image_archive_waits_for_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, _, captured, journal, queue = inputs(root,
                [(f'Series T{volume:02}/01.png', image_bytes()) for volume in (1, 2)])
            work = root / 'work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(create_catalog(self, root / 'state'), reception, captured, journal, queue,
                                stable_seconds=0)
            origin, = state['origins'].values()
            self.assertEqual(origin['availability'], 'pending')
            self.assertIn('possible multi-work archive', origin['reason'])
            self.assertFalse(state['assets'])

    def test_retained_bundle_survives_native_package_absence_without_weakening_source_proof(self):
        from library.evidence_stage import read_asset
        from library.file_evidence import VisionReader
        from library.origins import resolve_asset
        from library.stage_model import METHODS, Obligation

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, parent, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            store = create_catalog(self, root / 'state')
            work = root / 'decoder-work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=.01)
            asset = next(iter(state['assets']))
            child = state['origins'][state['assets'][asset]['origins'][0]]
            parent_id = child['parent_origin']
            for missing_queue in ([], [{'pid': 1, 'name': 'reused'}]):
                state = receive(store, reception, captured, journal, missing_queue)
                self.assertEqual(state['origins'][parent_id]['availability'], 'bundle')
                self.assertEqual(resolve_asset(store, reception, state, asset).read_bytes(), comic())
            # Historical intake may already have demoted this exact parent.
            state['origins'][parent_id]['availability'] = 'package_missing'
            self.assertEqual(resolve_asset(store, reception, state, asset).read_bytes(), comic())
            state['origins'][parent_id]['availability'] = 'multipart_member'
            store.save(state, expected=state['revision'])
            for missing_queue in ([], [{'pid': 1, 'name': 'reused'}]):
                received = receive(store, reception, captured, journal, missing_queue)
                self.assertEqual(received['origins'][parent_id]['availability'], 'multipart_member')
            state = received
            state['origins'][parent_id]['availability'] = 'package_missing'
            original = parent.read_bytes()
            parent.write_bytes(original + b'changed')
            with self.assertRaisesRegex(LibraryError, 'Bundle parent changed or unavailable'):
                resolve_asset(store, reception, state, asset)
            parent.unlink()
            store.save(state, expected=state['revision'])
            state = store.working_set('admit', {'assets': [asset]})
            path = resolve_asset(store, reception, state, asset)
            self.assertEqual(path.read_bytes(), comic())
            state['assets'][asset]['work_result'] = {'status': 'identified'}
            pending = Obligation('evidence', asset, 'fixture', METHODS['evidence'])
            with patch('library.decode.WORK_ROOT', str(work)):
                _, evidence = read_asset(store, reception, state, pending, VisionReader(work, key=''),
                                         work, diagnostic={})
            self.assertEqual(evidence['status'], 'ready')

            # A same-size edit with an older mtime still fails the byte hash.
            stamp = path.stat()
            path.write_bytes(b'\0' * stamp.st_size)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            with self.assertRaisesRegex(LibraryError, 'Origin bytes changed'):
                resolve_asset(store, reception, state, asset)


    def test_intake_keeps_bundle_provenance_after_rejection_and_package_loss(self):
        from library.origins import resolve_asset

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, source, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            store = create_catalog(self, root / 'state')
            work = root / 'decoder-work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                asset, = state['assets']
                child = state['origins'][state['assets'][asset]['origins'][0]]
                parent_id = child['parent_origin']
                parent = state['origins'][parent_id]

                source.write_bytes(b'replaced archive')
                receive(store, reception, captured, journal, queue, stable_seconds=0)
                rejected = store.get('origins', parent_id)
                self.assertEqual(rejected['availability'], 'rejected')
                self.assertEqual(rejected['reason'], 'Bundle parent changed after retention')
                self.assertEqual(rejected['bundle'], parent['bundle'])
                self.assertEqual(rejected['fingerprint'], parent['fingerprint'])
                self.assertEqual(rejected['sha256'], child['parent_sha256'])
                with self.assertRaisesRegex(LibraryError, 'Bundle parent changed or unavailable'):
                    resolve_asset(store, reception, store.working_set('admit', {'assets': [asset]}), asset)

                source.unlink()
                receive(store, reception, captured, journal, queue, stable_seconds=0)
                missing = store.get('origins', parent_id)
                self.assertEqual(missing['availability'], 'missing')
                self.assertEqual(missing['bundle'], parent['bundle'])

                receive(store, reception, captured, journal, [], stable_seconds=0)
                retired = store.get('origins', parent_id)
                self.assertEqual(retired['availability'], 'package_missing')
                self.assertEqual(retired['bundle'], parent['bundle'])
                self.assertEqual(retired['sha256'], child['parent_sha256'])

    def test_legacy_parent_without_bundle_recovers_only_a_verified_member(self):
        import yaml
        from library.evidence_stage import read_asset
        from library.file_evidence import VisionReader
        from library.origins import resolve_asset
        from library.primitives import atomic_yaml
        from library.stage_model import METHODS, Obligation

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, source, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            store = create_catalog(self, root / 'state')
            work = root / 'decoder-work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                asset, = state['assets']
                child_id, = state['assets'][asset]['origins']
                child = state['origins'][child_id]
                parent_id = child['parent_origin']
                parent = state['origins'][parent_id]
                del parent['bundle'], parent['fingerprint']
                source.unlink()

                path = store.directory / child['path']
                manifest_path = path.with_name('manifest.yaml')
                manifest = yaml.safe_load(manifest_path.read_text())
                manifest['policy'] = 'comic-bundle-2'
                atomic_yaml(manifest_path, manifest)
                for availability in ('package_missing', 'rejected'):
                    with self.subTest(availability=availability):
                        parent['availability'] = availability
                        store.save(state, expected=state['revision'])
                        state = store.working_set('admit', {'assets': [asset]})
                        parent = state['origins'][parent_id]
                        self.assertEqual(resolve_asset(store, reception, state, asset).read_bytes(), comic())
                        pending = Obligation('evidence', asset, 'fixture', METHODS['evidence'])
                        with patch.dict(state['assets'][asset], work_result={'status': 'identified'}):
                            _, evidence = read_asset(store, reception, state, pending, VisionReader(work, key=''),
                                                     work, diagnostic={})
                        self.assertEqual(evidence['status'], 'ready')
                        self.assertNotIn('bundle', store.get('origins', parent_id))

                state['origins'][child_id]['size'] += 1
                with self.assertRaisesRegex(LibraryError, 'Derived bundle provenance changed'):
                    resolve_asset(store, reception, state, asset)
                state['origins'][child_id]['size'] -= 1

                member, = manifest['members']
                atomic_yaml(manifest_path, {**manifest, 'members': [{**member, 'sha256': '0' * 64}]})
                with self.assertRaisesRegex(LibraryError, 'Derived bundle provenance changed'):
                    resolve_asset(store, reception, state, asset)
                atomic_yaml(manifest_path, {**manifest, 'parent_sha256': '0' * 64})
                with self.assertRaisesRegex(LibraryError, 'Invalid retained bundle manifest'):
                    resolve_asset(store, reception, state, asset)
                atomic_yaml(manifest_path, {**manifest, 'status': 'pending'})
                with self.assertRaisesRegex(LibraryError, 'Invalid retained bundle manifest'):
                    resolve_asset(store, reception, state, asset)
                atomic_yaml(manifest_path, manifest)

                stamp = path.stat()
                path.write_bytes(b'\0' * stamp.st_size)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                with self.assertRaisesRegex(LibraryError, 'Origin bytes changed'):
                    resolve_asset(store, reception, state, asset)

    def test_retained_bundle_accepts_member_order_only(self):
        from library.origins import resolve_asset

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, _, captured, journal, queue = inputs(
                root, [('valid.cbz', comic()), ('ComicInfo.xml', b'<ComicInfo/>')])
            store = create_catalog(self, root / 'state')
            work = root / 'decoder-work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                asset, = state['assets']
                child = state['origins'][state['assets'][asset]['origins'][0]]
                parent = state['origins'][child['parent_origin']]
                parent['bundle']['members'].reverse()
                store.save(state, expected=state['revision'])
                reloaded = store.working_set('admit', {'assets': [asset]})
                self.assertEqual(resolve_asset(store, reception, reloaded, asset).read_bytes(), comic())

                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                self.assertEqual(state['origins'][child['parent_origin']]['availability'], 'bundle')
                state['origins'][child['parent_origin']]['bundle']['members'][0]['sha256'] = '0' * 64
                with self.assertRaisesRegex(LibraryError, 'Retained bundle manifest changed from canonical parent'):
                    resolve_asset(store, reception, state, asset)


    def test_retained_multipart_bundle_needs_the_complete_set_proof_after_sources_disappear(self):
        import yaml
        from library.origins import resolve_asset
        from library.primitives import atomic_yaml, digest
        from library.readers import fingerprint, sha256

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, source, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            store = create_catalog(self, root / 'state')
            work = root / 'decoder-work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                state = receive(store, reception, captured, journal, queue, stable_seconds=0)
            asset, = state['assets']
            child = state['origins'][state['assets'][asset]['origins'][0]]
            parent = state['origins'][child['parent_origin']]
            path = store.directory / child['path']

            first = source.rename(reception / 'fixture.part1.rar')
            second = reception / 'fixture.part2.rar'
            second.write_bytes(b'fixture volume 2')
            # Use synthetic volumes with the multipart proof normally recorded by intake.
            parts = [{'fid': fid, 'path': part.name, 'sha256': sha256(part),
                      'fingerprint': list(fingerprint(part))} for fid, part in enumerate((first, second), 1)]
            expected = [{'name': part['path'], 'sha256': part['sha256'],
                         'size': part['fingerprint'][2]} for part in parts]
            parent.update(path=first.name, fingerprint=parts[0]['fingerprint'], source_parts=parts,
                          source_set_sha256=digest(expected), availability='package_missing')
            manifest_path = path.with_name('manifest.yaml')
            manifest = yaml.safe_load(manifest_path.read_text())
            manifest.update(source_parts=expected, volume_end_verified=True)
            atomic_yaml(manifest_path, manifest)
            store.save(state, expected=state['revision'])
            state = store.working_set('admit', {'assets': [asset]})

            first.unlink()
            self.assertEqual(resolve_asset(store, reception, state, asset), path)
            second.write_bytes(b'replaced volume')
            with self.assertRaisesRegex(LibraryError, 'Multipart source part changed'):
                resolve_asset(store, reception, state, asset)
            second.unlink()
            self.assertEqual(resolve_asset(store, reception, state, asset), path)
            manifest['volume_end_verified'] = False
            atomic_yaml(manifest_path, manifest)
            with self.assertRaisesRegex(LibraryError, 'Multipart container-end proof is missing'):
                resolve_asset(store, reception, state, asset)


    def test_unsafe_and_recursive_bundles_leave_no_admitted_child(self):
        cases = [('../escape.cbz', comic()), ('other.zip', comic()), ('image.png', image_bytes()),
                 ('fake.pdf', b'not a PDF')]
        for name, data in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                reception, parent, captured, journal, queue = inputs(root, [('valid.cbz', comic()), (name, data)])
                original = parent.read_bytes()
                state = receive(create_catalog(self,root / 'state'), reception, captured, journal, queue, stable_seconds=.01)
                self.assertFalse(state['assets'])
                self.assertEqual(next(iter(state['origins'].values()))['availability'], 'rejected')
                self.assertEqual(parent.read_bytes(), original)










    def test_source_size_limit_is_checked_before_reading_or_extracting(self):
        from library.bundles import retain
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root / 'reception').mkdir()
            parent = root / 'reception/oversized.rar'
            with parent.open('wb') as handle:
                handle.truncate(20_000_000_000 + 1)
            with self.assertRaisesRegex(LibraryError, 'source limit'):
                retain(parent, root / 'state', stable_seconds=.01)
            self.assertFalse((root / 'state').exists())

    def test_incremental_intake_revisits_a_prior_bundle_size_rejection(self):
        from library import bundles

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reception, source, captured, journal, queue = inputs(root, [('valid.cbz', comic())])
            store = create_catalog(self, root / 'state')
            work = root / 'work'
            work.mkdir()
            with patch('library.decode.WORK_ROOT', str(work)):
                # Put a small real archive just beyond the simulated previous ceiling.
                with patch.object(bundles, 'MAX_SOURCE', source.stat().st_size - 1), \
                        patch('library.bundle_worker.POLICY', 'comic-bundle-3'):
                    state = receive(store, reception, captured, journal, queue, stable_seconds=0)
                    parent, = state['origins'].values()
                    self.assertEqual(parent['availability'], 'rejected')
                    self.assertIn('source limit', parent['reason'])
                state = receive(store, reception, captured, journal, queue,
                                stable_seconds=0, incremental=True)
                asset, = state['assets'].values()
                child, = asset['origins']
                self.assertEqual(state['origins'][child]['availability'], 'validated')

    def test_decimal_twenty_gb_source_and_expansion_boundaries(self):
        from unittest.mock import MagicMock, patch
        from library import bundle_worker, bundles, multipart

        class ReachedContent(Exception):
            pass

        self.assertEqual(bundle_worker.POLICY, 'comic-bundle-4')
        self.assertEqual((bundle_worker.MAX_SOURCE, bundle_worker.MAX_TOTAL),
                         (20_000_000_000, 20_000_000_000))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'bundle.zip'
            # Sparse input: exercise the real pre-read bound without allocating
            # or hashing twenty gigabytes, or invoking a decoder.
            with source.open('wb') as handle:
                handle.truncate(20_000_000_000)
            with patch('library.bundles.sha256', side_effect=ReachedContent):
                with self.assertRaises(ReachedContent):
                    bundles.retain(source, root / 'state', stable_seconds=0)
            parts = [root / f'A.part{i}.rar' for i in (1, 2)]
            links = []
            for i, part in enumerate(parts, 1):
                with part.open('wb') as handle:
                    handle.truncate(10_000_000_000)
                links.append(dict(fid=i, name=part.name, status=0, url=f'https://h.test/{i}'))
            with patch('library.readers.sha256', side_effect=ReachedContent):
                with self.assertRaises(ReachedContent):
                    multipart.receive_parts({'origins': {}}, root / 'state', root,
                        SOURCE, dict(pid=1, folder='.', links=links), {}, 0, save=lambda: None)
            with parts[-1].open('ab') as handle:
                handle.write(b'x')
            state = {'origins': {}}
            with patch('library.readers.sha256', side_effect=AssertionError('Read oversized set')):
                multipart.receive_parts(state, root / 'state', root, SOURCE,
                    dict(pid=1, folder='.', links=links), {}, 0, save=lambda: None)
            self.assertIn('20 GB', next(iter(state['origins'].values()))['reason'])

            with zipfile.ZipFile(source, 'w') as archive:
                archive.writestr('small.cbz', comic())
            for total in (20_000_000_000, 20_000_000_001):
                members = []
                remaining = total
                while remaining:
                    member = zipfile.ZipInfo(f'{len(members)}.cbz')
                    member.file_size = min(remaining, 1024**3)
                    remaining -= member.file_size
                    members.append(member)
                archive = MagicMock()
                archive.infolist.return_value = members
                archive.open.side_effect = ReachedContent
                with patch('library.bundle_worker.zipfile.ZipFile') as opened:
                    opened.return_value.__enter__.return_value = archive
                    error = ReachedContent if total == 20_000_000_000 else LibraryError
                    with self.assertRaises(error) as caught:
                        bundle_worker.extract(source, root)
                    if total > 20_000_000_000:
                        self.assertIn('expansion limit', str(caught.exception))
                        archive.open.assert_not_called()

    def test_current_and_retained_manifests_preserve_child_limits(self):
        import yaml
        from library import bundle_worker, bundles
        from library.readers import sha256

        with tempfile.TemporaryDirectory() as folder:
            retained = Path(folder)
            child = retained / (bundles.digest_name('A.cbz') + '.cbz')
            child.write_bytes(comic())
            manifest = dict(schema=1, parent_sha256='a'*64,
                expanded_size=child.stat().st_size, members=[dict(member='A.cbz',
                file=child.name, size=child.stat().st_size, kind='comic', sha256=sha256(child))])
            for policy in ('comic-bundle-2', 'comic-bundle-3', 'comic-bundle-4'):
                with self.subTest(policy=policy):
                    manifest['policy'] = policy
                    (retained / 'manifest.yaml').write_text(yaml.safe_dump(manifest))
                    self.assertEqual(bundles.verify_directory(retained, 'a'*64), manifest)
            self.assertEqual((bundle_worker.MAX_CHILD, bundle_worker.MAX_COMICS,
                              bundle_worker.MAX_ENTRIES), (1024**3, 64, 256))

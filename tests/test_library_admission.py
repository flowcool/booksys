"""Safe work/holding CBZ publication and recoverable promotion."""
import tempfile
import unittest
import zipfile
from pathlib import Path

from library.admission import AdmissionPublisher, projection
from library.publication import Capacity
from library.readers import sha256
from test_library_publish import setup_library


def make_printed_pdf(path, pages, *, width=72, height=72):
    import io
    import pikepdf
    from PIL import Image

    image = io.BytesIO()
    Image.new('RGB', (width, height * pages), 'steelblue').save(image, 'JPEG')
    with pikepdf.new() as document:
        picture = document.make_stream(
            image.getvalue(), Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image,
            Width=width, Height=height * pages, ColorSpace=pikepdf.Name.DeviceRGB, BitsPerComponent=8,
            Filter=pikepdf.Name.DCTDecode)
        for index in range(pages):
            page = document.add_blank_page(page_size=(width, height))
            page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=picture))
            page.obj.Contents = document.make_stream(
                f'q {width} 0 0 {height * pages} 0 {-height * index} cm /Im0 Do Q'.encode())
        document.save(path)


class AdmissionTests(unittest.TestCase):

    def held_pdf(self, root, *, make_pdf=make_printed_pdf, pages=2):
        catalog, reception, original, key = setup_library(root, self, pages=pages, make_pdf=make_pdf)
        publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True)
        held = publisher.publish_asset(key)
        self.assertEqual(held['status'], 'holding')
        state = catalog.read()
        state['assets'][key]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Fixture', 'number': 1, 'title': 'First'}}
        catalog.save(state, expected=state['revision'])
        return publisher, original, key, held

    def test_promoted_pdf_reuses_verified_pages_and_reconstructs_for_retirement(self):
        from unittest.mock import patch
        from library.reading import ReadingPublisher, candidate
        from library.reading_retirement import ReadingRetirement

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            publisher, _, key, held = self.held_pdf(root)
            with patch('library.admission.build_archive', side_effect=AssertionError('PDF converted again')):
                current = publisher.publish_asset(key)
            self.assertEqual(current['status'], 'classified')
            self.assertEqual(current['phase'], 'committed')
            cbz = publisher.root / current['target'] / 'book.cbz'
            with zipfile.ZipFile(cbz) as archive:
                xml = archive.read('ComicInfo.xml')
            self.assertIn(b'<Title>First</Title>', xml)
            for field in ('page_manifest', 'pages', 'format', 'input_sha256', 'source_asset_sha256', 'tool_versions'):
                self.assertEqual(current['transformation'][field], held['transformation'][field])
            admitted_bytes = cbz.read_bytes()
            self.assertEqual(sha256(publisher.recovery / current['id'] / 'book.cbz'), held['manifest']['book.cbz'])

            reading_root = root / 'reading'
            reading_root.mkdir(mode=0o755)
            reading = ReadingPublisher(reading_root, publisher.store.directory, check_mount=lambda: None)
            book = candidate(publisher.store, publisher.root, key)
            reading.publish(book, reading.target(book))
            retirement = ReadingRetirement(publisher.store, publisher.reception, publisher.root, reading)
            result = retirement.run(key, current['id'], current['manifest']['book.cbz'], action='retire-and-reclaim')
            self.assertEqual(result['status'], 'reclaimed')
            self.assertFalse(cbz.exists())
            result = retirement.run(key, current['id'], current['manifest']['book.cbz'], action='restore')
            self.assertEqual(result['status'], 'restored')
            self.assertEqual(cbz.read_bytes(), admitted_bytes)

    def test_pdf_conversion_fallback_when_held_cbz_becomes_unavailable(self):
        from unittest.mock import patch
        from library.transform import build_archive

        for damaged in (False, True):
            with self.subTest(damaged=damaged), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                publisher, _, key, held = self.held_pdf(root)
                cbz = publisher.root / held['target'] / 'book.cbz'
                saved = root / 'saved.cbz'

                def change_held_copy(phase, _op):
                    if phase == 'transforming':
                        cbz.rename(saved)
                        if damaged:
                            cbz.write_bytes(b'damaged')
                    if phase == 'prepared':
                        saved.replace(cbz)

                publisher.fault = change_held_copy
                with patch('library.admission.build_archive', wraps=build_archive) as conversion:
                    classified = publisher.publish_asset(key)
                conversion.assert_called_once()
                self.assertEqual(classified['phase'], 'committed')
                self.assertEqual(classified['transformation']['page_manifest'], held['transformation']['page_manifest'])

    def test_classified_volume_uses_series_as_display_title_only_when_untitled(self):
        key = 'a' * 64
        for title in (None, 'La première course'):
            with self.subTest(title=title):
                work = {'series': 'Joe Bar Team', 'number': 4}
                if title:
                    work['title'] = title
                state = {'assets': {key: {'work_result': {'status': 'identified', 'work': work}}}}
                desired = projection(state, key)
                expected_display = title or 'Joe Bar Team'
                self.assertEqual(desired['status'], 'classified')
                expected_label = 'Joe Bar Team - T04' + (f' - {title}' if title else '')
                self.assertTrue(Path(desired['target']).name.startswith(f'{expected_label}--'))
                self.assertEqual(desired['fiche_title'], expected_display)
                self.assertEqual(desired['fields'].get('title'), title)
        holding = projection({'assets': {key: {}}}, key)
        self.assertTrue(holding['target'].startswith('holding/À identifier--'))
        self.assertEqual(holding['fiche_title'], 'À identifier')

    def test_legacy_classified_copy_keeps_its_journal_and_original_path(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            catalog, reception, original, key = setup_library(root, self)
            original_sha = sha256(original)
            state = catalog.read()
            state['assets'][key]['work_result'] = {'status': 'identified', 'work': {
                'family': 'BD', 'series': 'Joe Bar Team', 'number': 4, 'title': 'La première course'}}
            catalog.save(state, expected=state['revision'])
            desired = projection(state, key)
            legacy_target = f"classified/BD/Joe Bar Team/0004 - La première course--{key}--{desired['signature'][:12]}"
            publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True)
            with patch('library.admission.projection', return_value={**desired, 'target': legacy_target}):
                first = publisher.publish_asset(key)

            self.assertEqual(publisher.publish_asset(key), first)
            self.assertTrue((publisher.root / legacy_target / 'book.cbz').is_file())
            self.assertFalse((publisher.root / desired['target']).exists())
            self.assertEqual(sha256(original), original_sha)

    def test_publication_hashes_source_once_and_reads_back_one_output(self):
        from contextlib import ExitStack
        from unittest.mock import patch

        for reuse in (False, True):
            with self.subTest(reuse_intake_digest=reuse), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                catalog, reception, original, key = setup_library(root, self)
                if not reuse:
                    replacement = original.with_suffix('.part')
                    replacement.write_bytes(original.read_bytes())
                    replacement.replace(original)
                hashed = []

                def record_hash(path):
                    if path.suffix == '.cbz':
                        hashed.append(path)
                    return sha256(path)

                publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True)
                with ExitStack() as stack:
                    for module in ('reader_inputs', 'origins', 'admission', 'transform', 'readers', 'publication'):
                        stack.enter_context(patch(f'library.{module}.sha256', side_effect=record_hash, create=True))
                    result = publisher.publish_asset(key)
                self.assertEqual(len(hashed), 1 if reuse else 2, hashed)
                self.assertEqual(hashed.count(original), 0 if reuse else 1)
                published = publisher.root / result['target'] / 'book.cbz'
                self.assertEqual(result['manifest']['book.cbz'], sha256(published))

    def test_publication_rejects_output_drift_during_independent_zip_readback(self):
        import struct
        from unittest.mock import patch

        from library.primitives import LibraryError
        from library.transform import readback_archive
        from test_library_readers import image_bytes

        failures = {
            'order': 'CBZ readback mismatch: archive member order',
            'crc': 'CBZ readback could not validate the output: BadZipFile: Bad CRC-32',
            'metadata': 'CBZ readback mismatch: ComicInfo content',
            'page': 'CBZ readback mismatch: page names or content',
        }
        for mutation, expected_error in failures.items():
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                catalog, reception, _, key = setup_library(root, self, pages=2)
                publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True)

                def alter_then_read(path, outcome, **kwargs):
                    with zipfile.ZipFile(path) as archive:
                        entries = [(member, archive.read(member)) for member in archive.infolist()]
                    if mutation == 'crc':
                        entry, _ = entries[0]
                        damaged = bytearray(path.read_bytes())
                        name_size, extra_size = struct.unpack_from('<HH', damaged, entry.header_offset + 26)
                        damaged[entry.header_offset + 30 + name_size + extra_size] ^= 1
                        path.write_bytes(damaged)
                    else:
                        if mutation == 'order':
                            entries[0], entries[1] = entries[1], entries[0]
                        with zipfile.ZipFile(path, 'w') as archive:
                            for entry, payload in entries:
                                if mutation == 'metadata' and entry.filename == 'ComicInfo.xml':
                                    payload = b'<ComicInfo><Title>Unrelated title</Title></ComicInfo>'
                                if mutation == 'page' and entry.filename.endswith('.png'):
                                    payload = image_bytes()[:-1]
                                archive.writestr(entry, payload)
                    return readback_archive(path, outcome, **kwargs)

                with patch('library.admission.readback_archive', side_effect=alter_then_read):
                    with self.assertRaisesRegex(LibraryError, expected_error):
                        publisher.publish_asset(key)
                self.assertIsNone(catalog.get('assets', key).get('admission'))

    def test_publication_rejects_same_size_original_replacement_and_symlink(self):
        from library.primitives import LibraryError

        for symlink in (False, True):
            with self.subTest(symlink=symlink), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                catalog, reception, original, key = setup_library(root, self)

                def change_original(phase, _op):
                    if phase != 'transforming':
                        return
                    replacement = original.with_suffix('.part')
                    replacement.write_bytes(original.read_bytes())
                    if symlink:
                        original.unlink()
                        original.symlink_to(replacement)
                    else:
                        replacement.replace(original)

                publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True, fault=change_original)
                with self.assertRaisesRegex(LibraryError, 'Transform source changed|Symlink in transformation paths'):
                    publisher.publish_asset(key)
                self.assertIsNone(catalog.get('assets', key).get('admission'))

    def test_recovery_recomputes_the_readback_after_an_interruption(self):
        from unittest.mock import patch

        for phase in ('prepared', 'verified', 'after_substitution', 'published'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                catalog, reception, _, key = setup_library(root, self)

                def stop(at, _op):
                    if at == phase:
                        raise RuntimeError('interrupted')

                publisher = AdmissionPublisher(catalog, reception, root/'library', isolated=True, fault=stop)
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    publisher.publish_asset(key)
                publisher.fault = lambda *_args: None
                initial, = publisher.operations.for_asset(key, publisher.operation_applies)
                with patch('library.publication.sha256', wraps=sha256) as hashes:
                    publisher.reconcile(asset=key)
                cbz_reads = [call.args[0] for call in hashes.call_args_list if call.args[0].suffix == '.cbz']
                self.assertEqual(len(cbz_reads), 1)
                result = publisher.operations.get(initial['id'])
                self.assertEqual(result['phase'], 'committed')
                self.assertEqual(result['manifest'], initial['manifest'])
                self.assertFalse((publisher.journals/'evidence'/initial['id']).exists())

    def test_copy_scope_is_checked_on_insert_and_recovery_only_reads_selected_asset(self):
        from unittest.mock import Mock
        from library.operational_state import CopyOperations
        from library.primitives import empty, LibraryError
        from postgres_fixture import create_store
        from tests.copy_fixture import copy_operation

        with tempfile.TemporaryDirectory() as folder:
            store = create_store(self, Path(folder), empty())
            operations = CopyOperations(store._database, 'admission')
            selected = copy_operation('a' * 64, 'selected')
            operations.phase(selected)
            other = copy_operation('b' * 64, 'other')
            operations.phase(other)
            for record in ({**other, 'asset': 'unknown'}, {**other, 'asset': int('1' * 64)},
                           {**other, 'asset': 'b' * 64 + '\n'}, {**other, 'target': 'bad'},
                           {**other, 'target': None}, {**other, 'target': '/'+other['target']},
                           {**other, 'kind': 'unknown'}):
                with self.subTest(record=record), self.assertRaises(LibraryError):
                    operations.phase({**record, 'id': 'invalid'})
            applies = Mock(wraps=AdmissionPublisher.operation_applies.__get__(object.__new__(AdmissionPublisher)))
            self.assertEqual(operations.for_asset('a' * 64, applies), [selected])
            applies.assert_called_once()
            self.assertEqual(operations.get('other'), other)
            self.assertIsNone(operations.get('invalid'))

    def test_unsupported_flags_preserve_existing_publication_and_refuse_exchange(self):
        import ctypes
        import errno
        from unittest.mock import patch
        from library.primitives import LibraryError
        from library.publication import publication_lock, rename_atomic
        class UnsupportedRename:
            def renameat2(self, *args):
                ctypes.set_errno(errno.EINVAL)
                return -1
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            root = directory/'library'; root.mkdir(mode=0o700)
            source = root/'prepared'; source.mkdir(mode=0o700)
            (source/'book.cbz').write_bytes(b'prepared')
            target = root/'published'; target.mkdir(mode=0o700)
            (target/'book.cbz').write_bytes(b'published')
            for path in (source/'book.cbz', target/'book.cbz'):
                path.chmod(0o600)
            with patch('library.publication.ctypes.CDLL', return_value=UnsupportedRename()):
                with self.assertRaisesRegex(LibraryError, 'held library-copy lock'):
                    rename_atomic(source, target, private_root=root)
                with publication_lock(directory/'state', root):
                    with self.assertRaisesRegex(LibraryError, 'already exists'):
                        rename_atomic(source, target, private_root=root)
                with self.assertRaisesRegex(LibraryError, 'Invalid argument'):
                    rename_atomic(source, target, exchange=True, private_root=root)
            self.assertEqual((source/'book.cbz').read_bytes(), b'prepared')
            self.assertEqual((target/'book.cbz').read_bytes(), b'published')

    def test_private_directory_fallback_rejects_traversal_for_both_paths(self):
        import ctypes
        import errno
        from unittest.mock import patch
        from library.primitives import LibraryError
        from library.publication import publication_lock, rename_atomic
        class UnsupportedRename:
            def renameat2(self, *args):
                ctypes.set_errno(errno.EINVAL)
                return -1
        for outside_source in (True, False):
            with self.subTest(outside_source=outside_source), tempfile.TemporaryDirectory() as folder:
                directory = Path(folder)
                root = directory/'library'; root.mkdir(mode=0o700)
                source = (directory if outside_source else root)/'prepared'
                source.mkdir(mode=0o700)
                (source/'book.cbz').write_bytes(b'retained'); (source/'book.cbz').chmod(0o600)
                actual_target = (root if outside_source else directory)/'published'
                source_arg = root/'..'/'prepared' if outside_source else source
                target_arg = actual_target if outside_source else root/'..'/'published'
                with patch('library.publication.ctypes.CDLL', return_value=UnsupportedRename()):
                    with publication_lock(directory/'state', root):
                        with self.assertRaisesRegex(LibraryError, 'outside the private library'):
                            rename_atomic(source_arg, target_arg, private_root=root)
                self.assertEqual((source/'book.cbz').read_bytes(), b'retained')
                self.assertFalse(actual_target.exists())

    def test_competing_private_directory_publications_expose_one_complete_winner(self):
        import ctypes
        import errno
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest.mock import patch
        from library.primitives import LibraryError
        from library.publication import publication_lock, rename_atomic
        class UnsupportedRename:
            def renameat2(self, *args):
                ctypes.set_errno(errno.EINVAL)
                return -1
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            root = directory/'library'; root.mkdir(mode=0o700)
            for name in ('one', 'two'):
                stage = root/name; stage.mkdir(mode=0o700)
                for leaf in ('book.cbz', 'fiche.md'):
                    path = stage/leaf; path.write_text(name); path.chmod(0o600)
            barrier = threading.Barrier(2)
            def publish(name):
                barrier.wait()
                try:
                    with publication_lock(directory/'state', root):
                        rename_atomic(root/name, root/'published', private_root=root)
                    return name
                except LibraryError:
                    return None
            with patch('library.publication.ctypes.CDLL', return_value=UnsupportedRename()), ThreadPoolExecutor(2) as pool:
                winners = [name for name in pool.map(publish, ('one', 'two')) if name]
            self.assertEqual(len(winners), 1)
            self.assertEqual({p.read_text() for p in (root/'published').iterdir()}, {winners[0]})
            loser = 'two' if winners[0] == 'one' else 'one'
            self.assertEqual((root/loser/'book.cbz').read_text(), loser)









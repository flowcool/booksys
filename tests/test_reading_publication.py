from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from library.primitives import LibraryError
from library.reading import Candidate, ReadingPublisher, Record


class ReadingPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.root = base / 'reading'
        self.root.mkdir(mode=0o755)
        self.source = base / 'book.cbz'
        self.publisher = ReadingPublisher(self.root, base, check_mount=lambda: None)

    def candidate(self, data: bytes = b'first', *, title: str = 'The first', asset: str = 'a',
                  family: str = 'BD', series: str = 'Old series', issue: str = '1') -> Candidate:
        self.source.write_bytes(data)
        return Candidate(asset * 64, hashlib.sha256(data).hexdigest(), self.source,
                         family, series, issue, title)

    def test_publication_reuses_only_exact_journal_bytes_across_tasks(self) -> None:
        from unittest.mock import patch
        from library.reading_journal import load_yaml

        cache = {}
        first = self.candidate()
        self.publisher.publish(first, None)
        original = self.publisher.journal.read_bytes()
        before = self.publisher.records(cache=cache)
        second = self.candidate(asset='b', issue='2')
        with patch('library.reading_journal.load_yaml', wraps=load_yaml) as parse:
            self.assertEqual(self.publisher.publish(second, None, cache=cache), 'published')
            after = self.publisher.records(cache=cache)
            self.assertFalse(after[second.issue_key]['pending'])
            parse.assert_not_called()
        self.assertNotIn(second.issue_key, before)
        self.assertEqual(after, self.publisher.records())
        self.publisher.journal.write_bytes(original)
        self.assertEqual(self.publisher.records(cache=cache), before)
        self.publisher.journal.write_bytes(b'issues: [')
        with self.assertRaises(LibraryError):
            self.publisher.publish(second, None, cache=cache)

    def test_exact_manifest_uses_existing_publication_journal_and_stops_on_drift(self) -> None:
        import json
        from dataclasses import replace
        from unittest.mock import MagicMock, patch
        from library.reading_exact import exact_manifest, publish_exact
        from library.reading_names import ReadingName

        book = replace(self.candidate(), issue='', series='', title='Standalone',
                       name=ReadingName('BD', title='Standalone', kind='one-shot'))
        operation = 'b' * 32
        target = 'bd/_oneshots/Standalone.cbz'
        entry = {'asset': book.asset, 'operation': operation, 'sha256': book.sha256, 'target': target}
        manifest = self.root.parent / 'manifest.json'
        manifest.write_text(json.dumps({'schema': 1, 'entries': [entry]}))
        proof = hashlib.sha256(manifest.read_bytes()).hexdigest()
        catalog = MagicMock(directory=self.publisher.state)
        store = catalog.backend.return_value
        asset = {'admission': {'operation': operation, 'status': 'classified',
                               'manifest': {'book.cbz': book.sha256}}}
        store.get.return_value = asset
        store.classified_works.return_value = []
        connection = store._database.connection.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.return_value = []
        connection.execute.return_value.fetchone.return_value = None

        with patch('library.reading_exact.select_candidate', return_value=book) as select, \
                patch('library.reading_exact.CopyOperations') as operations, \
                patch('library.reading_exact.verify_admission'):
            operations.return_value.has_nonterminal.return_value = False
            with self.assertRaises(LibraryError):
                exact_manifest(manifest, 'f' * 64)
            entries = exact_manifest(manifest, proof)
            self.assertEqual(next(publish_exact(catalog, self.root.parent, self.publisher, entries,
                                                apply=False))['disposition'], 'candidate')
            self.assertFalse((self.root / target).exists())
            wrong_target = [{**entries[0], 'target': 'bd/_oneshots/Wrong.cbz'}]
            with self.assertRaises(LibraryError):
                list(publish_exact(catalog, self.root.parent, self.publisher, wrong_target, apply=True))
            store.classified_works.return_value = [('c' * 64, {'work_result': {
                'work': {'title': 'Standalone'}}})]
            with self.assertRaisesRegex(LibraryError, 'Another classified copy'):
                list(publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True))
            store.classified_works.return_value = []
            connection.execute.return_value.fetchall.return_value = [
                ('c' * 64, {'title': 'Different'}, {'title': 'Standalone'})]
            with self.assertRaisesRegex(LibraryError, 'Another classified copy'):
                list(publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True))
            connection.execute.return_value.fetchall.return_value = []
            connection.execute.return_value.fetchone.return_value = ('ready',)
            with self.assertRaisesRegex(LibraryError, 'waits for metadata'):
                list(publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True))
            connection.execute.return_value.fetchone.return_value = None
            asset['admission']['operation'] = 'c' * 32
            with self.assertRaises(LibraryError):
                list(publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True))
            self.assertFalse((self.root / target).exists())
            asset['admission']['operation'] = operation
            self.assertEqual(list(publish_exact(catalog, self.root.parent, self.publisher, entries,
                                                apply=True))[0]['disposition'], 'published')
            self.assertEqual((self.root / target).read_bytes(), self.source.read_bytes())
            selected = self.publisher.records()[book.issue_key]
            self.assertFalse(selected['pending'])
            self.assertEqual(selected['asset'], book.asset)
            self.assertEqual(list(publish_exact(catalog, self.root.parent, self.publisher, entries,
                                                apply=True))[0]['disposition'], 'already_published')
            self.assertTrue(select.call_args.kwargs['require_selection'])

    def test_exact_target_cannot_bypass_existing_integral_receipt(self) -> None:
        from dataclasses import replace
        from unittest.mock import Mock, patch
        from library.reading_exact import publish_exact

        first = replace(self.candidate(asset='a', series='Club', issue='4', title=''), integral=True)
        first_target = 'bd/Club/Club Intégrale 04.cbz'
        second = replace(self.candidate(asset='b', series='?Le Club', issue='5', title=''), integral=True)
        target = self.publisher.target(second)
        entries = [{'asset': book.asset, 'operation': 'c' * 32, 'sha256': book.sha256, 'target': path}
                   for book, path in ((first, first_target), (second, target))]
        catalog = Mock(directory=self.publisher.state)
        with patch('library.reading_exact.checked_candidate', side_effect=[first, second]):
            with self.assertRaisesRegex(LibraryError, 'multiple integrals for a series'):
                list(publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True))
        self.assertFalse(self.publisher.records())
        self.assertEqual(self.publisher.publish(first, first_target), 'published')
        with self.assertRaisesRegex(LibraryError, 'multiple integrals for a series'):
            self.publisher.publish(second, target)
        self.assertFalse((self.root / target).exists())
        self.assertTrue((self.root / first_target).is_file())

    def test_exact_manifest_emits_a_completed_receipt_before_a_later_failure(self) -> None:
        from dataclasses import replace
        from unittest.mock import Mock, patch
        from library.reading_exact import publish_exact
        from library.reading_names import ReadingName

        books = [replace(self.candidate(asset=key), name=ReadingName('BD', title=name, kind='one-shot'))
                 for key, name in (('a', 'First'), ('b', 'Second'))]
        entries = [{'asset': book.asset, 'operation': 'c' * 32, 'sha256': book.sha256,
                    'target': book.naming().target()} for book in books]
        catalog = Mock(directory=self.publisher.state)
        first, second = books
        second_checks = 0

        def checked(catalog, library, publisher, entry, records, locations, legacy_keys):
            nonlocal second_checks
            if entry['asset'] == first.asset:
                return records.get(first.issue_key, first)
            second_checks += 1
            if second_checks > 1:
                raise LibraryError('Current admission changed')
            return second

        with patch('library.reading_exact.checked_candidate', side_effect=checked):
            output = publish_exact(catalog, self.root.parent, self.publisher, entries, apply=True)
            self.assertEqual(next(output)['published_sha256'], first.sha256)
            self.assertTrue((self.root / entries[0]['target']).exists())
            with self.assertRaisesRegex(LibraryError, second.asset):
                next(output)
        self.assertFalse((self.root / entries[1]['target']).exists())

    def test_publishes_adult_copy_with_rating_and_keeps_genre_and_receipt(self) -> None:
        from dataclasses import replace
        from unittest.mock import Mock, patch
        from xml.etree import ElementTree
        from zipfile import ZipFile

        from library.reading import describe_asset
        from library.readers import sha256

        with ZipFile(self.source, 'w') as archive:
            archive.writestr('001.png', b'page')
            archive.writestr('ComicInfo.xml', '<ComicInfo><Genre>Fantasy, Historic</Genre>'
                             '<AgeRating>Teen</AgeRating></ComicInfo>')
        original_hash = sha256(self.source)
        catalogue = Mock()
        catalogue.backend.return_value.get_many.return_value = {}
        asset = {'work_result': {'status': 'identified', 'work': {
            'family': 'BD_X18', 'series': 'Series', 'number': '1'}}}
        book = describe_asset(catalogue, 'a' * 64, asset, allow_integrals=False, proofs={})
        book = replace(book, source=self.source, sha256=original_hash)
        with (patch('library.reader_inputs.sha256', wraps=sha256) as source_hash,
              patch('library.reading.sha256', wraps=sha256) as installed_hash):
            self.assertEqual(self.publisher.publish(book, 'adult/Series/Series v01.cbz'), 'published')
        source_hash.assert_called_once_with(self.source)
        installed_hash.assert_called_once_with(self.publisher.temporary(book))
        target = self.root / 'adult/Series/Series v01.cbz'
        with ZipFile(target) as archive:
            xml = ElementTree.fromstring(archive.read('ComicInfo.xml'))
            self.assertEqual(xml.findtext('AgeRating'), 'Adults Only 18+')
            self.assertEqual(xml.findtext('Genre'), 'Fantasy, Historic')
            self.assertEqual(archive.read('001.png'), b'page')
        self.assertEqual(sha256(self.source), original_hash)
        self.assertEqual(self.publisher.records()[book.issue_key]['sha256'], sha256(target))
        self.assertEqual(self.publisher.publish(book, None), 'already_published')

    def test_completed_adult_relocation_uses_the_prior_naming_map(self) -> None:
        from dataclasses import replace
        from reading_relocation_fixture import record_move

        book = self.candidate(family='BD', series='Series')
        self.assertEqual(self.publisher.publish(book, None), 'published')
        original_receipts = self.publisher.journal.read_bytes()
        original = self.publisher.records()[book.issue_key]['target']
        named = 'bd/Series/Series v01 - New title.cbz'
        (self.root / original).rename(self.root / named)
        record_move(self.publisher, book.issue_key, original, named)
        adult = 'adult/Series/Series v01 - New title.cbz'
        (self.root / adult).parent.mkdir(parents=True, mode=0o755)
        (self.root / named).rename(self.root / adult)
        record_move(self.publisher, book.issue_key, named, adult, adult=True)
        self.assertEqual(self.publisher.locations()[book.issue_key][0], adult)
        self.assertEqual(self.publisher.publish(book, None), 'already_published')
        self.assertEqual(self.publisher.journal.read_bytes(), original_receipts)
        next_book = replace(book, asset='b' * 64, issue='2')
        self.assertEqual(self.publisher.target(next_book), 'bd/Series/Series v02 - The first.cbz')

    def test_repair_adult_hash_keeps_both_relocation_maps(self) -> None:
        from dataclasses import replace
        from reading_relocation_fixture import record_move, tag_move
        from library.reading_hash_repair import repair_hash
        from library.reading_relocation import ReadingRelocation
        from library.reader_inputs import sha256

        book = self.candidate(family='BD', series='Series')
        self.publisher.publish(book, None)
        old = self.publisher.records()[book.issue_key]
        named = 'bd/Series/Series v01 - New title.cbz'
        (self.root / old['target']).rename(self.root / named)
        record_move(self.publisher, book.issue_key, old['target'], named)
        adult = 'adult/Series/Series v01 - New title.cbz'
        tag_move(self.publisher, book.issue_key, named, adult, b'tagged')
        maps = [ReadingRelocation(self.publisher, adult=flag).journal for flag in (False, True)]
        historical = [path.read_bytes() for path in maps]
        expected = sha256(self.root / adult)
        before = self.publisher.journal.read_bytes()
        self.assertEqual(repair_hash(self.publisher, book.asset, apply=False)['status'], 'would_repair')
        self.assertEqual(self.publisher.journal.read_bytes(), before)
        self.assertEqual(repair_hash(self.publisher, book.asset, apply=True)['status'], 'repaired')
        self.assertEqual(self.publisher.records()[book.issue_key], {**old, 'sha256': expected})
        self.assertEqual(self.publisher.locations()[book.issue_key][0], adult)
        self.assertEqual(self.publisher.publish(book, None), 'already_published')
        self.assertEqual(self.publisher.publish(replace(book, asset='b' * 64, issue='2'), None), 'published')
        self.assertEqual([path.read_bytes() for path in maps], historical)
        self.assertEqual(repair_hash(self.publisher, book.asset, apply=True)['status'], 'already_repaired')
        (self.root / adult).write_bytes(b'edited')
        with self.assertRaisesRegex(LibraryError, 'differs from adult rating proof'):
            repair_hash(self.publisher, book.asset, apply=True)
        self.assertEqual(self.publisher.records()[book.issue_key]['sha256'], expected)

    def test_repair_refuses_wrong_proof_and_resumes_after_interruption(self) -> None:
        from unittest.mock import patch
        import yaml
        from reading_relocation_fixture import tag_move
        from library.primitives import LibraryLockBusy, atomic_yaml, lock
        from library.reading_hash_repair import repair_hash

        book = self.candidate(family='BD', series='Series')
        self.publisher.publish(book, None)
        row = self.publisher.records()[book.issue_key]
        target = 'adult/' + row['target'].partition('/')[2]
        tag_move(self.publisher, book.issue_key, row['target'], target, b'tagged')
        proof = self.publisher.private / 'reading-adult-files' / (book.asset + '.yaml')
        original = yaml.safe_load(proof.read_bytes())
        journal = self.publisher.journal.read_bytes()
        for field, value in (('asset', 'b' * 64), ('issue', 'b' * 64 + ':' + 'c' * 64),
                             ('target', 'adult/Series/Series v02.cbz')):
            with self.subTest(field=field):
                atomic_yaml(proof, {**original, 'tagged': {**original['tagged'], field: value}})
                with self.assertRaises(LibraryError):
                    repair_hash(self.publisher, book.asset, apply=True)
                self.assertEqual(self.publisher.journal.read_bytes(), journal)
        atomic_yaml(proof, original)
        with lock(self.publisher.state / 'reading-copy.lock'):
            with self.assertRaises(LibraryLockBusy):
                repair_hash(self.publisher, book.asset, apply=True)
        with patch.object(self.publisher, 'save', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                repair_hash(self.publisher, book.asset, apply=True)
        self.assertEqual(self.publisher.journal.read_bytes(), journal)
        with patch('library.primitives.sync_dir', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                repair_hash(self.publisher, book.asset, apply=True)
        self.assertEqual(repair_hash(self.publisher, book.asset, apply=True)['status'], 'already_repaired')
        self.assertEqual(self.publisher.locations()[book.issue_key][0], target)

    def test_repair_refuses_a_tagged_proof_with_the_wrong_size(self) -> None:
        import yaml
        from reading_relocation_fixture import tag_move
        from library.primitives import atomic_yaml
        from library.reading_hash_repair import repair_hash

        book = self.candidate(family='BD', series='Series')
        self.publisher.publish(book, None)
        row = self.publisher.records()[book.issue_key]
        target = 'adult/' + row['target'].partition('/')[2]
        tag_move(self.publisher, book.issue_key, row['target'], target, b'tagged')
        proof = self.publisher.private / 'reading-adult-files' / (book.asset + '.yaml')
        stored = yaml.safe_load(proof.read_bytes())
        stored['tagged']['bytes'] += 1
        atomic_yaml(proof, stored)
        before = self.publisher.journal.read_bytes()
        with self.assertRaisesRegex(LibraryError, 'differs from adult rating proof'):
            repair_hash(self.publisher, book.asset, apply=True)
        self.assertEqual(self.publisher.journal.read_bytes(), before)

    def test_repair_accepts_in_place_adult_periodical(self) -> None:
        from reading_relocation_fixture import tag_move
        from library.reading_hash_repair import repair_hash
        from library.reader_inputs import sha256

        book = self.candidate(family='Periodical', series='Journal')
        self.publisher.publish(book, None)
        row = self.publisher.records()[book.issue_key]
        target = row['target']
        tag_move(self.publisher, book.issue_key, target, target, b'tagged')
        self.assertEqual(repair_hash(self.publisher, book.asset, apply=True)['status'], 'repaired')
        self.assertEqual(self.publisher.records()[book.issue_key]['sha256'], sha256(self.root / target))
        self.assertEqual(self.publisher.locations(), {})
        self.assertEqual(self.publisher.publish(book, None), 'already_published')

    def test_reading_adult_evidence_uses_receipts_and_sourced_genres(self) -> None:
        from unittest.mock import Mock

        from library.reading import describe_asset

        catalogue = Mock()
        path = 'telegram-archive/BD_X18/1_Book.cbz'
        telegram: dict[str, object] = {'source': 'external:' + path, 'path': path,
                                      'telegram': {'channel': 1235693416, 'topic': None}}
        hentai_path = 'telegram-archive/Hentais_Scans_World/1_Book.cbz'
        hentai_receipt = {'channel': 1645254779, 'topic': None, 'message': 1}
        legacy_path = 'booksys/telegram/1645254779_1/Book.cbz'
        genre = {'source': 'bedetheque', 'url': 'reference', 'field': 'genres', 'value': ['Érotique']}
        cases: tuple[tuple[dict[str, object], dict[str, object], str], ...] = (
            (telegram, {}, 'adult/Series/Series v01.cbz'),
            ({'source': 'external:' + hentai_path, 'path': hentai_path,
              'telegram': hentai_receipt}, {}, 'adult/Series/Series v01.cbz'),
            ({'source': 'external:' + legacy_path, 'path': legacy_path,
              'telegram': hentai_receipt}, {}, 'adult/Series/Series v01.cbz'),
            ({**telegram, 'telegram': hentai_receipt}, {}, 'comics/Series/Series #001.cbz'),
            ({**telegram, 'telegram': {'channel': 1219883119, 'topic': 96714}}, {},
             'comics/Series/Series #001.cbz'),
            ({}, {'provenance': [genre]}, 'adult/Series/Series v01.cbz'),
            ({}, {'provenance': [{**genre, 'source': 'other'}]}, 'comics/Series/Series #001.cbz'),
        )
        for origin, classification, target in cases:
            with self.subTest(origin=origin, classification=classification):
                catalogue.backend.return_value.get_many.return_value = {'origin': origin}
                asset = {'origins': ['origin'], 'work_result': {'status': 'identified',
                         'work': {'family': 'Comics', 'series': 'Series', 'number': '1'},
                         'classification': classification}}
                book = describe_asset(catalogue, 'a' * 64, asset, allow_integrals=False, proofs={})
                self.assertEqual(book.naming().target(), target)

    def test_adult_conflict_is_held_unless_family_or_receipt_proves_adult(self) -> None:
        from unittest.mock import Mock

        from library.reading import describe_asset

        catalogue = Mock()
        path = 'telegram-archive/BD_X18/1_Book.cbz'
        telegram = {'source': 'external:' + path, 'path': path,
                    'telegram': {'channel': 1235693416, 'topic': None}}
        conflict = {'adult': [True, False]}
        catalogue.backend.return_value.get_many.return_value = {}
        asset = {'work_result': {'status': 'identified', 'field_conflicts': conflict,
                                 'work': {'family': 'Comics', 'series': 'Series', 'number': '1'}}}
        with self.assertRaisesRegex(LibraryError, 'Adult classification conflict'):
            describe_asset(catalogue, 'a' * 64, asset, allow_integrals=False, proofs={})
        catalogue.backend.return_value.get_many.return_value = {'origin': telegram}
        book = describe_asset(catalogue, 'a' * 64, {**asset, 'origins': ['origin']},
                              allow_integrals=False, proofs={})
        self.assertEqual(book.naming().target(), 'adult/Series/Series v01.cbz')

    def test_retained_relocation_blocks_writes_until_complete_and_reserves_aliases(self) -> None:
        from dataclasses import replace

        from library.primitives import LibraryLockBusy
        from library.reading_names import ReadingName
        from reading_relocation_fixture import record_move

        book = self.candidate(family='Comics', series='Batman')
        qualified = replace(book, name=ReadingName('Comics', 'Batman', 'The first', year=2003, issue='1'))
        old = 'comics/Batman/T01 - The first.cbz'
        new = 'comics/Batman (2003)/Batman (2003) #001 - The first.cbz'
        source, target = self.root / old, self.root / new
        for directory in (source.parent.parent, source.parent, target.parent):
            directory.mkdir(mode=0o755)
        edited = b'operator-edited bytes'
        source.write_bytes(edited)
        self.publisher.private.mkdir(mode=0o700)
        immutable = {'asset': book.asset, 'sha256': book.sha256, 'target': old, 'previous': '', 'pending': False}
        self.publisher.save({book.issue_key: immutable})
        original_journal = self.publisher.journal.read_bytes()
        record_move(self.publisher, book.issue_key, old, new, alias=qualified.issue_key, phase='moving')
        with self.assertRaises(LibraryLockBusy):
            self.publisher.publish(qualified, None)
        source.rename(target)
        record_move(self.publisher, book.issue_key, old, new, alias=qualified.issue_key)
        self.assertEqual(self.publisher.locations()[book.issue_key], (new, qualified.issue_key))
        self.assertEqual(target.read_bytes(), edited)
        self.assertEqual(self.publisher.journal.read_bytes(), original_journal)
        self.assertEqual(self.publisher.publish(replace(qualified, asset='b' * 64), None), 'already_published')
        self.assertEqual(self.publisher.publish(replace(book, asset='b' * 64), None), 'already_published')
        new_issue = self.candidate(b'new issue', title='New', asset='c', family='Comics', series='Batman', issue='2')
        new_issue = replace(new_issue, name=ReadingName('Comics', 'Batman', 'New', year=2003, issue='2'))
        self.assertEqual(self.publisher.publish(new_issue, None), 'published')
        self.assertTrue((self.root / 'comics/Batman (2003)/Batman (2003) #002 - New.cbz').is_file())
        another_run = self.candidate(b'different run', asset='d', family='Comics', series='Batman')
        another_run = replace(another_run, name=ReadingName('Comics', 'Batman', year=2011, issue='1'))
        self.assertEqual(self.publisher.publish(another_run, None), 'published')

    def test_oversized_name_intent_does_not_block_ordinary_publication(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        from library.reading_names import ReadingName

        first = self.candidate(family='Comics', series='Batman')
        qualified = replace(first, name=ReadingName('Comics', 'Batman', year=2003, issue='1'))
        with patch('library.reading.MAX_NAME_KEYS_BYTES', 32):
            with self.assertRaisesRegex(LibraryError, 'YAML exceeds its journal size limit'):
                self.publisher.publish(qualified, None)
            self.assertEqual(self.publisher.records(), {})
            self.assertEqual(self.publisher.name_keys(), {})
            self.assertFalse((self.root / qualified.naming().target()).exists())
            fallback = self.candidate(asset='b', family='Comics', series='Other')
            self.assertEqual(self.publisher.publish(fallback, None), 'published')

    def test_existing_tome_keeps_its_path_and_new_tome_joins_the_series(self) -> None:
        first = self.candidate()
        target = 'bd/Old series/Old series v01 - The first.cbz'
        self.publisher.publish(first, target)
        self.publisher.publish(first, target)

        updated = self.candidate(b'edited CBZ', title='Corrected title')
        self.assertEqual(self.publisher.target(updated), target)
        self.assertEqual(self.publisher.publish(updated, target), 'already_published')
        self.assertEqual((self.root / target).read_bytes(), b'first')

        second = self.candidate(b'new arrival', title='The second', asset='b', issue='2')
        next_target = 'bd/Old series/Old series v02 - The second.cbz'
        self.publisher.publish(second, next_target)
        self.assertEqual(len(list((self.root / 'bd/Old series').glob('*.cbz'))), 2)
        self.assertEqual((self.root / next_target).read_bytes(), b'new arrival')

    def test_finalized_asset_does_not_read_edited_or_deleted_public_file(self) -> None:
        from unittest.mock import patch

        first = self.candidate()
        target = 'bd/Old series/Old series v01 - The first.cbz'
        destination = self.root / target
        self.assertEqual(self.publisher.publish(first, target), 'published')
        recorded = self.publisher.journal.read_bytes()
        destination.write_bytes(b'Komga edit')
        revised = self.candidate(b'edited CBZ', family='Manga', series='Corrected series', issue='17')
        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        stat, lstat = Path.stat, Path.lstat

        def no_public_stat(path: Path, **kwargs):
            self.assertNotIn(path, (destination, destination.parent))
            return stat(path, **kwargs)

        def no_public_lstat(path: Path):
            self.assertNotIn(path, (destination, destination.parent))
            return lstat(path)

        with (patch.object(Path, 'stat', no_public_stat),
              patch.object(Path, 'lstat', no_public_lstat),
              patch('library.reading.sha256', side_effect=AssertionError('unexpected hash'))):
            self.assertEqual(restarted.publish(revised, 'manga/Corrected series/Corrected series v17 - The first.cbz'),
                             'already_published')
        self.assertEqual(destination.read_bytes(), b'Komga edit')
        destination.unlink()
        destination.parent.rmdir()
        with (patch.object(Path, 'stat', no_public_stat), patch.object(Path, 'lstat', no_public_lstat)):
            self.assertEqual(restarted.publish(revised, None), 'already_published')
        self.assertFalse(destination.parent.exists())
        self.assertFalse((self.root / 'manga').exists())
        self.assertEqual(self.source.read_bytes(), b'edited CBZ')
        self.assertEqual(self.publisher.journal.read_bytes(), recorded)

    def test_screened_publication_clears_the_temporary_copy(self) -> None:
        from contextlib import contextmanager
        from dataclasses import replace
        from collections.abc import Iterator

        from library.content_screen import ScreenedPublication

        book = self.candidate()
        temporary = self.publisher.temporary(book)
        relative = 'bd/Old series/Old series v01 - The first.cbz'

        @contextmanager
        def screened() -> Iterator[None]:
            self.assertTrue(temporary.is_file())
            raise ScreenedPublication()
            yield

        with self.assertRaises(ScreenedPublication):
            self.publisher.publish(replace(book, exposure=screened), relative)

        self.assertFalse(temporary.exists())
        self.assertFalse((self.root / relative).exists())
        self.assertEqual(self.publisher.records(), {})

    def test_uncertain_initial_link_does_not_retry_or_hold_other_issues(self) -> None:
        from unittest.mock import patch

        book = self.candidate()
        relative = 'bd/Old series/Old series v01 - The first.cbz'
        with patch('library.reading.os.link', side_effect=OSError('unstable storage')) as link:
            with self.assertRaisesRegex(OSError, 'unstable storage'):
                self.publisher.publish(book, relative)
            self.assertEqual(self.publisher.publish(book, relative), 'uncertain')
            self.assertEqual(link.call_count, 1)
        self.assertFalse((self.root / relative).exists())
        self.assertTrue(self.publisher.records()[book.issue_key]['pending'])
        self.assertFalse(self.publisher.temporary(book).exists())

        other = self.candidate(b'next issue', asset='b', issue='2')
        next_target = 'bd/Old series/Old series v02 - The first.cbz'
        self.assertEqual(self.publisher.publish(other, next_target), 'published')
        self.assertEqual((self.root / next_target).read_bytes(), b'next issue')

    def test_an_unmanaged_arrival_at_the_link_boundary_is_preserved(self) -> None:
        from unittest.mock import patch

        book = self.candidate()
        target = 'bd/Old series/Old series v01 - The first.cbz'
        destination = self.root / target
        exclusive_link = os.link

        def concurrent_link(source: Path, path: Path) -> None:
            self.assertEqual(path, destination)
            destination.write_bytes(b'unmanaged')
            exclusive_link(source, path)

        with patch('library.reading.os.link', side_effect=concurrent_link):
            with self.assertRaisesRegex(LibraryError, 'Unmanaged reading target already exists'):
                self.publisher.publish(book, target)
        self.assertEqual(self.publisher.publish(book, target), 'uncertain')
        self.assertEqual(destination.read_bytes(), b'unmanaged')

    def test_same_issue_alternative_and_unmanaged_destination_are_preserved(self) -> None:
        first = self.candidate()
        target = self.root / 'bd/Old series/Old series v01 - The first.cbz'
        target.parent.mkdir(parents=True, mode=0o755)
        target.parent.parent.chmod(0o755)
        target.write_bytes(b'local collection')
        with self.assertRaisesRegex(LibraryError, 'Unmanaged reading'):
            self.publisher.publish(first, target.relative_to(self.root).as_posix())
        self.assertEqual(target.read_bytes(), b'local collection')

        target.unlink()
        self.publisher.publish(first, target.relative_to(self.root).as_posix())
        conflict = self.candidate(b'alternate version', title='Another label', asset='b')
        self.assertEqual(self.publisher.publish(conflict, 'bd/Old series/Old series v01 - Another label.cbz'),
                         'already_published')
        self.assertEqual(target.read_bytes(), b'first')

    def test_recognized_alternative_finishes_without_committed_copy_checks(self) -> None:
        from unittest.mock import Mock, patch

        from library.reading import select_candidate

        first = self.candidate()
        self.publisher.publish(first, 'bd/Old series/Old series v01 - The first.cbz')
        records = self.publisher.records()
        catalog = Mock()
        asset = {'work_result': {
            'status': 'identified',
            'work': {'family': 'BD', 'series': 'Old series', 'number': '01',
                     'title': 'A different edition'},
        }, 'reader_selection': {'review': True}}
        catalog.backend.return_value.working_set.return_value = {
            'assets': {'b' * 64: asset}, 'origins': {},
        }
        with patch('library.reading.verify_admission', side_effect=AssertionError('unexpected admission')):
            selected = select_candidate(catalog, self.root.parent, 'b' * 64, records,
                                        require_selection=True)
        self.assertEqual(selected, records[first.issue_key])

    def test_interrupted_first_link_does_not_resurrect_a_dropped_file(self) -> None:
        from unittest.mock import patch

        book = self.candidate(family='Manga')
        target = 'manga/Old series/Old series v01 - The first.cbz'
        original_save = self.publisher.save
        from library.reading_journal import JournalCache

        def fail_final_readback(records: dict[str, object], *, cache: JournalCache | None = None) -> None:
            from typing import cast
            from library.reading import Record
            typed = cast(dict[str, Record], records)
            if all(not record['pending'] for record in typed.values()):
                raise OSError('interrupted after link')
            original_save(typed, cache=cache)

        with patch.object(self.publisher, 'save', side_effect=fail_final_readback):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.publisher.publish(book, target)
        destination = self.root / target
        self.assertEqual(destination.read_bytes(), b'first')
        destination.unlink()
        self.assertFalse(self.publisher.temporary(book).exists())
        self.assertEqual(self.publisher.publish(book, target), 'uncertain')
        self.assertFalse(destination.exists())
        self.assertTrue(self.publisher.records()[book.issue_key]['pending'])

    def test_reading_mount_failure_does_not_change_the_committed_copy(self) -> None:
        book = self.candidate(family='Comics')
        def unavailable() -> None:
            raise OSError('reading NFS unavailable')

        publisher = ReadingPublisher(self.root, self.root.parent, check_mount=unavailable)
        with self.assertRaisesRegex(OSError, 'reading NFS unavailable'):
            publisher.publish(book, 'comics/Old series/Old series #001 - The first.cbz')
        self.assertEqual(self.source.read_bytes(), b'first')
        self.assertEqual(list(self.root.iterdir()), [])
        self.publisher.publish(book, 'comics/Old series/Old series #001 - The first.cbz')
        self.assertEqual((self.root / 'comics/Old series/Old series #001 - The first.cbz').read_bytes(), b'first')

    def test_refuses_a_directory_that_allows_a_second_writer(self) -> None:
        self.root.chmod(0o775)
        with self.assertRaisesRegex(LibraryError, 'exclusive ownership'):
            self.publisher.publish(self.candidate(), 'bd/Old series/Old series v01 - The first.cbz')

    def test_damaged_journal_blocks_reading_without_replacing_files(self) -> None:
        book = self.candidate()
        target = 'bd/Old series/Old series v01 - The first.cbz'
        self.publisher.publish(book, target)
        (self.root / '.booksys/reading.yaml').write_text('issues: [')
        update = self.candidate(b'edited CBZ')
        with self.assertRaisesRegex(LibraryError, 'Invalid reading publication journal'):
            self.publisher.publish(update, target)
        self.assertEqual((self.root / target).read_bytes(), b'first')

    def test_locked_publication_rechecks_atomically_replaced_name_intent(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        from library.primitives import atomic_yaml
        from library.reading_names import ReadingName

        book = replace(self.candidate(family='Comics', series='Batman'),
                       name=ReadingName('Comics', 'Batman', 'The first', year=2003, issue='1'))
        names = self.publisher.names
        self.publisher.private.mkdir(mode=0o700)
        atomic_yaml(names, {'schema': 1, 'keys': {book.issue_key: book.legacy_issue_key}})
        before = names.stat()
        target = self.publisher.target(book)

        def replace_intent(*args: object) -> str:
            atomic_yaml(names, {'schema': 1, 'keys': {book.issue_key: 'f' * 64 + ':' + 'e' * 64}})
            os.utime(names, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(names.stat().st_size, before.st_size)
            return target

        with patch.object(self.publisher, 'choose_target', side_effect=replace_intent):
            with self.assertRaisesRegex(LibraryError, 'differs from the recorded intent'):
                self.publisher.publish(book, None)
        self.assertEqual(self.publisher.records(), {})
        self.assertFalse((self.root / target).exists())

    def test_reading_yaml_keeps_safe_loader_semantics(self) -> None:
        from unittest.mock import patch

        import yaml

        self.publisher.private.mkdir(mode=0o700)
        self.publisher.journal.touch(mode=0o600)
        for raw in ('schema: 0\nschema: !!int 1\nissues: {}\n',
                    'schema: 1\nissues: !!map {}\n'):
            with self.subTest(raw=raw):
                self.publisher.journal.write_text(raw)
                self.assertEqual(self.publisher.records(), {})
                with patch.object(yaml, 'CSafeLoader', None, create=True):
                    self.assertEqual(self.publisher.records(), {})
        for raw in ('schema: 1\nissues: !unknown {}\n',
                    'schema: 1\nissues: !!python/object:builtins.object {}\n',
                    'schema: &a 1\nissues: &a {}\n',
                    'schema:\t1\nissues: {}\n',
                    'schema: 1\nissues: {}\n---\nissues: {}\n'):
            with self.subTest(raw=raw):
                self.publisher.journal.write_text(raw)
                with self.assertRaisesRegex(LibraryError, 'Invalid reading publication journal'):
                    self.publisher.records()

    def test_legacy_pending_replacement_proves_a_prior_publication(self) -> None:
        book = self.candidate()
        target = 'bd/Old series/Old series v01 - The first.cbz'
        self.publisher.publish(book, target)
        revised = self.candidate(b'staged revision')
        records = self.publisher.records()
        records[book.issue_key].update(previous=book.sha256, sha256=revised.sha256, pending=True)
        self.publisher.save(records)
        (self.root / target).unlink()

        restarted = ReadingPublisher(self.root, self.root.parent, check_mount=lambda: None)
        self.assertEqual(restarted.publish(revised, target), 'already_published')
        alternative = self.candidate(b'other source', asset='c')
        self.assertEqual(restarted.publish(alternative, None), 'already_published')
        self.assertFalse((self.root / target).exists())

        another = self.candidate(b'independent first write', asset='b', issue='2')
        self.assertEqual(restarted.publish(another, 'bd/Old series/Old series v02 - The first.cbz'), 'published')
        self.assertEqual(restarted.records()[book.issue_key], records[book.issue_key])

    def test_mount_guard_pins_the_exact_writable_nfs_bind(self) -> None:
        from unittest.mock import patch

        from library.reading import require_reading_mount

        mount = Path('/data/booksys/reading')
        source = '192.168.2.117:/volume2/storage/reading'
        mountinfo = f'42 21 0:80 / {mount} rw,relatime - nfs {source} rw,vers=3\n'
        with patch.object(Path, 'read_text', return_value=mountinfo):
            require_reading_mount(mount, source)
            with self.assertRaisesRegex(LibraryError, 'expected writable NFS'):
                require_reading_mount(mount, '192.168.2.117:/volume2/storage')
        with patch.object(Path, 'read_text', return_value=mountinfo.replace('rw,relatime', 'ro,relatime')):
            with self.assertRaisesRegex(LibraryError, 'expected writable NFS'):
                require_reading_mount(mount, source)


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'),
                     'Requires an isolated PostgreSQL fixture')
class ContinuousReadingTests(unittest.TestCase):
    def test_idle_round_reuses_validated_journal_and_skips_discovery_sql(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import patch

        from library.postgres import DeadlineConnection
        from library.reading_continuous import ReadingContinuous
        from library.reading_journal import load_yaml
        from postgres_fixture import create_catalog

        with TemporaryDirectory() as directory:
            base = Path(directory)
            catalog = create_catalog(self, base / 'state')
            root = base / 'reading'
            root.mkdir(mode=0o755)
            publisher = ReadingPublisher(root, catalog.directory, check_mount=lambda: None)
            publisher.private.mkdir(mode=0o700)
            publisher.save({'a' * 64 + ':' + 'b' * 64: {
                'asset': 'c' * 64, 'sha256': 'd' * 64, 'target': 'bd/Sample/Sample v01.cbz',
                'previous': '', 'pending': False}})
            service = ReadingContinuous(catalog, base / 'library', publisher, datetime.now(timezone.utc),
                                        reception=base / 'reception')
            self.addCleanup(service.close)
            execute = DeadlineConnection.execute
            statements = []

            def record(db, query, *args, **kwargs):
                statements.append(str(query))
                return execute(db, query, *args, **kwargs)

            with patch('library.reading_journal.load_yaml', wraps=load_yaml) as parse:
                self.assertEqual(service.step(), 'idle')
                service.retire_step()
                self.assertEqual(parse.call_count, 1)
                parse.reset_mock()
                with patch.object(DeadlineConnection, 'execute', record):
                    self.assertEqual(service.step(), 'idle')
                    service.retire_step()
                parse.assert_not_called()
                self.assertFalse(any('::json' in query or 'LEFT JOIN work_items w' in query
                                     for query in statements))

    def test_startup_checks_later_pages_at_the_normal_poll_interval(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        from library.reading_continuous import PAGE, POLL_SECONDS, ReadingContinuous
        from library.stage_model import StepResult
        from postgres_fixture import create_catalog

        with TemporaryDirectory() as directory:
            base = Path(directory)
            catalog = create_catalog(self, base / 'state')
            root = base / 'reading'
            root.mkdir(mode=0o755)
            publisher = ReadingPublisher(root, catalog.directory, check_mount=lambda: None)
            now = datetime.now(timezone.utc)
            service = ReadingContinuous(catalog, base / 'library', publisher, now - timedelta(minutes=1))
            self.addCleanup(service.close)
            asset = 'f' * 64
            with catalog.backend()._database.connection(write=True) as db:
                db.execute("""
                    INSERT INTO assets (id,revision,format,size,explicit_nulls,reader_identity)
                    SELECT lpad(n::text,64,'0'),0,'cbz',1,'{}','{}' FROM generate_series(1,%s) n
                    UNION ALL SELECT %s,0,'cbz',1,'{}'::text[],'{}'::jsonb
                    """, (PAGE, asset))
                db.execute("""
                    INSERT INTO copy_operations
                        (namespace,id,asset,kind,phase,target,signature,status,schema,created_at,committed_at,proof_digest,residual)
                    SELECT 'admission', CASE WHEN id=%s THEN 'fixture-op' ELSE id END, id, 'admission','committed',
                           'book--'||id||'--000000000000','signature',CASE WHEN id=%s THEN 'classified' ELSE 'holding' END,
                           1,%s,%s,'synthetic','{}'
                    FROM assets
                    """, (asset, asset, now, now))
                db.execute('INSERT INTO asset_admission(asset,operation) SELECT asset,id FROM copy_operations')

            with (patch('library.reading_continuous.monotonic') as clock,
                  patch.object(service.actor, 'execute', return_value=StepResult('done')) as publish):
                clock.return_value = 10
                self.assertEqual(service.step(), 'idle')
                clock.return_value += POLL_SECONDS
                self.assertEqual(service.step(), 'done')
                self.assertEqual(publish.call_args.args[0].entity, asset)
                self.assertEqual(publish.call_args.args[0].input_revision, 'fixture-op')

    def test_waits_for_pending_metadata_without_a_reading_claim(self) -> None:
        from datetime import datetime, timedelta, timezone
        from typing import Callable, cast

        from library.admission import AdmissionPublisher
        from library.catalog import Catalog
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        setup = cast(Callable[[Path, unittest.TestCase], tuple[Catalog, Path, Path, str]], setup_library)
        catalog, reception, _, asset_id = setup(base, self)
        library, reading = base / 'library', base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Waiting series', 'number': 4, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        cutoff = datetime.now(timezone.utc)
        AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        reading_service = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(reading_service.close)
        work = reading_service.work
        reading_service.discover(cutoff)
        self.assertEqual(work.counts('reading'), {'reading': {'ready': 1}})

        work.add('metadata', asset_id, input_rev='metadata-input', method='metadata-v14', now=cutoff)
        # Metadata became ready after discovery. Claim must still skip the asset.
        self.assertIsNone(reading_service.claim(cutoff))
        self.assertEqual(reading_service.step(), 'idle')
        self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1}})
        metadata = work.claim('metadata', 'metadata', now=cutoff)
        assert metadata is not None
        self.assertEqual(reading_service.step(), 'idle')
        self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1}})
        self.assertTrue(work.wait(metadata, 'provider_wait', cutoff + timedelta(seconds=1), now=cutoff))
        self.assertEqual(reading_service.step(), 'idle')
        self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1}})
        self.assertFalse(publisher.records())
        self.assertEqual([event[2] for event in work.events('reading', asset_id)], ['blocked', 'ready'])

        metadata = work.claim('metadata', 'metadata', now=cutoff + timedelta(seconds=1))
        assert metadata is not None
        self.assertTrue(work.done(metadata, now=cutoff + timedelta(seconds=1)))
        self.assertEqual(reading_service.step(), 'done')
        self.assertEqual(work.counts('reading'), {'reading': {'done': 1}})
        with catalog.backend()._database.connection() as db:
            self.assertEqual(db.execute("SELECT attempts FROM work_items WHERE stage='reading'").fetchone(), (1,))
        self.assertTrue((reading / 'bd/Waiting series/Waiting series v04 - First title.cbz').is_file())

    def test_waits_for_family_and_publishes_after_updated_admission(self) -> None:
        from collections.abc import Callable
        from datetime import datetime, timedelta, timezone
        from typing import cast

        from library.admission import AdmissionPublisher
        from library.catalog import Catalog
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        setup = cast(Callable[[Path, unittest.TestCase], tuple[Catalog, Path, Path, str]], setup_library)
        for previous in ('new', 'ready', 'waiting', 'failed', 'resolved-failure', 'other-failure'):
            with self.subTest(previous=previous):
                directory = TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                base = Path(directory.name)
                catalog, reception, _, asset_id = setup(base, self)
                library = base / 'library'
                reading = base / 'reading'
                reading.mkdir(mode=0o755)
                publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
                state = catalog.working_set('admit', {'assets': [asset_id]})
                state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
                    'family': 'BD' if previous in ('resolved-failure', 'other-failure') else None,
                    'series': 'Waiting series', 'number': 4, 'title': 'First title'}}
                catalog.save(state, expected=state['revision'])
                admission = AdmissionPublisher(catalog, reception, library, isolated=True)
                operation = admission.publish_asset(asset_id)['id']
                cutoff = datetime.now(timezone.utc) + timedelta(seconds=1)
                now = cutoff + timedelta(minutes=10)
                continuous = ReadingContinuous(catalog, library, publisher, cutoff, backfill=True)
                self.addCleanup(continuous.close)
                work = continuous.work
                if previous != 'new':
                    work.add('reading', asset_id, input_rev=operation,
                             method=f'reading-copy-v3:{cutoff.isoformat()}:backfill', now=now)
                    if previous != 'ready':
                        old = work.claim('reading', 'reading', now=now)
                        assert old is not None
                        error = ('unexpected_exception exception_type=LibraryError '
                                 'Reading family or qualifiers are unconfirmed')
                        if previous == 'waiting':
                            self.assertTrue(work.retry(old, error, timedelta(minutes=5), now=now))
                        elif previous in ('failed', 'resolved-failure'):
                            self.assertTrue(work.fail(old, error, now=now))
                        else:
                            self.assertTrue(work.fail(old, 'Reading issue number is missing or ambiguous', now=now))
                    self.assertEqual(continuous.actor.step(now=now + timedelta(minutes=6)), 'idle')

                continuous.discover(now)
                target = reading / 'bd/Waiting series/Waiting series v04 - First title.cbz'
                if previous == 'resolved-failure':
                    self.assertEqual(continuous.actor.step(now=now), 'done')
                    self.assertTrue(target.is_file())
                    continue
                self.assertEqual(continuous.actor.step(now=now), 'idle')
                self.assertFalse(publisher.records())
                if previous == 'other-failure':
                    self.assertEqual(work.counts('reading'), {'reading': {'failed': 1}})
                    continue
                self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1}})
                with catalog.backend()._database.connection() as db:
                    self.assertEqual(db.execute("SELECT attempts FROM work_items WHERE stage='reading'").fetchone(), (0,))

                # Metadata changes the work, then copies commits the matching admission.
                state = catalog.working_set('admit', {'assets': [asset_id]})
                state['assets'][asset_id]['work_result']['work']['family'] = 'BD'
                catalog.save(state, expected=state['revision'])
                self.assertNotEqual(admission.publish_asset(asset_id)['id'], operation)
                continuous.step()
                self.assertEqual(work.counts('reading'), {'reading': {'done': 1}})
                self.assertTrue(target.is_file())

    def test_refunds_a_claim_when_the_family_changes_after_discovery(self) -> None:
        from collections.abc import Callable
        from datetime import datetime, timezone
        from typing import cast

        from library.admission import AdmissionPublisher
        from library.catalog import Catalog
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        setup = cast(Callable[[Path, unittest.TestCase], tuple[Catalog, Path, Path, str]], setup_library)
        catalog, reception, _, asset_id = setup(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'Manga', 'series': 'Waiting series', 'number': 4, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        cutoff = datetime.now(timezone.utc)
        AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        continuous = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(continuous.close)
        now = datetime.now(timezone.utc)
        continuous.discover(now)

        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['overrides'] = {'family': None}
        catalog.save(state, expected=state['revision'])
        self.assertEqual(continuous.actor.step(now=now), 'blocked')
        continuous.discover(now)
        self.assertEqual(continuous.work.counts('reading'), {'reading': {'blocked': 1}})
        self.assertFalse(publisher.records())
        with catalog.backend()._database.connection() as db:
            self.assertEqual(db.execute("SELECT attempts FROM work_items WHERE stage='reading'").fetchone(), (0,))

        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id].pop('overrides')
        catalog.save(state, expected=state['revision'])
        continuous.step()
        self.assertEqual(continuous.work.counts('reading'), {'reading': {'done': 1}})
        self.assertTrue((reading / 'manga/Waiting series/Waiting series v04 - First title.cbz').is_file())

    def test_publishes_catalogue_one_shots_and_integrals(self) -> None:
        from collections.abc import Callable
        from contextlib import nullcontext
        from datetime import datetime, timedelta, timezone
        from typing import cast
        from unittest.mock import patch
        from zipfile import ZipFile

        from library.admission import AdmissionPublisher
        from library.catalog import Catalog
        from library.content_screen import ScreenedPublication
        from library.operational_state import ProviderCache
        from library.primitives import digest
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        setup = cast(Callable[[Path, unittest.TestCase], tuple[Catalog, Path, Path, str]], setup_library)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cases: tuple[tuple[str, dict[str, str | bool], str, str], ...] = (
            ('one-shot', {}, 'bd/_oneshots/Album seul.cbz', ''),
            ('screened', {}, '', ''),
            ('upgrade', {'series': 'Old series'}, 'bd/_oneshots/Album seul.cbz', ''),
            ('backfill', {'series': 'Album seul'}, 'bd/_oneshots/Album seul.cbz', ''),
            ('no-proof', {'series': 'Old series'}, 'bd/_oneshots/Album seul.cbz', ''),
            ('different-series', {'series': 'Old series'}, 'bd/_oneshots/Album seul.cbz', ''),
            ('special-url', {'series': 'Old series'}, '', 'Special edition is not a reading one-shot'),
            ('special-cached', {'series': 'Old series'}, '', 'Special edition is not a reading one-shot'),
            ('special-replaced', {}, '', 'Special edition is not a reading one-shot'),
            ('rejected-replacement', {}, 'bd/_oneshots/Album seul.cbz', ''),
            ('rejected-page', {}, 'bd/_oneshots/Album seul.cbz', ''),
            ('integral', {'series': 'Old series', 'title': 'Complete', 'integral': True},
             'bd/Old series/Old series Intégrale 05 - Complete.cbz', ''),
            ('adult-series', {'family': 'BD_X18', 'series': 'Old series', 'number': '2'},
             'adult/Old series/Old series v02.cbz', ''),
            ('adult-one-shot', {'family': 'BD_X18', 'series': 'Old series'},
             'adult/_oneshots/Album seul.cbz', ''),
            ('review', {'series': 'Old series', 'integral': True}, '',
             'Reading publication requires a confirmed integral'),
            ('existing-integral', {'series': '?Le Club', 'integral': True}, '',
             'Reading publication contains multiple integrals for a series'),
        )
        for case, fields, target, error in cases:
            with self.subTest(case=case):
                base = Path(directory.name) / case
                base.mkdir()
                catalog, reception, original, asset_id = setup(base, self)
                library = base / 'library'
                reading = base / 'reading'
                reading.mkdir(mode=0o755)
                publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
                asset = catalog.get('assets', asset_id)
                assert asset is not None
                origin_id = asset['origins'][0]
                refs = {'assets': [asset_id], 'origins': [origin_id]}
                state = catalog.working_set('admit', refs)
                source = original
                if fields.get('integral'):
                    source = original.rename(original.with_name('Old series (2020) #INT005 - Complete.cbz'))
                    state['origins'][origin_id]['path'] = str(source.relative_to(reception))
                album_url = ('https://www.bedetheque.com/BD-Old-series-HS1-Album-seul-123.html'
                             if case == 'special-url' else 'https://www.bedetheque.com/BD-Album-seul-123.html')
                album = {'source': 'bedetheque', 'edition_ref': '123', 'url': album_url, 'title': 'Album seul'}
                state['assets'][asset_id]['work_result'] = {
                    'status': 'series_identified' if case == 'adult-series' else 'identified',
                    'work': {'family': 'BD', 'title': 'Album seul', **fields},
                    ('concordant_candidates' if case in ('no-proof', 'rejected-page', 'special-replaced',
                                                         'rejected-replacement') else 'provenance'): [album],
                }
                special_page = (f'<link rel="canonical" href="{album_url}">'
                                '<meta itemprop="name" content="Album seul">'
                                '<h2 class="bdt-ah-sub"><span class="bdt-numa">HS2</span>Album seul</h2>')
                if case in ('rejected-page', 'special-replaced', 'rejected-replacement'):
                    rejected_page = special_page.replace('Album seul', 'Other album')
                    cache = ProviderCache(catalog.directory, str(catalog.directory / 'library-provider-cache'))
                    cache.retain(album_url, {'status': 'ok', 'body': rejected_page})
                    state['assets'][asset_id]['work_result']['attempts'] = [
                        {'url': album_url, 'status': 'album_identity_mismatch', 'reason': '',
                         'page_digest': digest(rejected_page)}]
                proof = {'method': 'bedetheque-one-shot-v1',
                         'album': 'https://www.bedetheque.com/BD-Album-seul-123.html',
                         'series': 'https://www.bedetheque.com/serie-42-BD-Album-seul.html',
                         'ordinary_albums': 1}
                if case in ('one-shot', 'backfill', 'different-series', 'screened'):
                    state['assets'][asset_id]['work_result']['one_shot_proof'] = proof
                catalog.save(state, expected=state['revision'])
                if case in ('special-cached', 'special-replaced', 'rejected-replacement'):
                    cache = ProviderCache(catalog.directory, str(catalog.directory / 'library-provider-cache'))
                    cache.retain(album_url, {'status': 'ok', 'body':
                        special_page.replace('Album seul', 'Different album') if case == 'rejected-replacement'
                        else special_page})
                cutoff = datetime.now(timezone.utc)
                operation = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)['id']
                if case == 'review':
                    state = catalog.working_set('admit', refs)
                    state['assets'][asset_id]['reader_selection'] = {'review': 'distinct_edition'}
                    catalog.save(state, expected=state['revision'])
                if case == 'existing-integral':
                    previous = Candidate('f' * 64, asset_id, source, 'BD', 'Club', '4', '', integral=True)
                    publisher.publish(previous, 'bd/Club/Club Intégrale 04.cbz')
                backfill = case == 'backfill'
                if backfill:
                    cutoff = datetime.now(timezone.utc) + timedelta(seconds=1)
                now = max(cutoff, datetime.now(timezone.utc))
                continuous = ReadingContinuous(catalog, library, publisher, cutoff, backfill=backfill)
                self.addCleanup(continuous.close)
                if case == 'upgrade':
                    method = f'reading-copy-v3:{cutoff.isoformat()}'
                    continuous.work.add('reading', asset_id, input_rev=operation, method=method, now=now)
                    claimed = continuous.work.claim('reading', 'reading', method=method, now=now)
                    assert claimed is not None
                    self.assertTrue(continuous.work.fail(claimed, 'Reading issue number is missing or ambiguous', now=now))

                screening = (patch.object(publisher, 'publish', side_effect=ScreenedPublication)
                             if case == 'screened' else nullcontext())
                with patch.dict(os.environ, {'BOOKSYS_READING_NAME_PROOFS': ''}), screening:
                    continuous.discover(now)
                    outcome = continuous.actor.step(now=now)
                if case == 'screened':
                    self.assertEqual(outcome, 'done')
                    self.assertEqual(continuous.work.events('reading', asset_id)[0][2:],
                                     ('done', f'unknown {ScreenedPublication()}'))
                    self.assertFalse(publisher.records())
                elif target:
                    self.assertEqual(outcome, 'done')
                    self.assertTrue((reading / target).is_file())
                    if case in ('adult-series', 'adult-one-shot'):
                        with ZipFile(reading / target) as archive:
                            self.assertIn(b'<AgeRating>Adults Only 18+</AgeRating>', archive.read('ComicInfo.xml'))
                else:
                    refused = case.startswith('special-')
                    self.assertEqual(outcome, 'failed' if refused else 'blocked')
                    event = continuous.work.events('reading', asset_id)[0]
                    self.assertIn(error, event[3])
                    if refused:
                        self.assertTrue(event[3].startswith('class=refused '))
                    with catalog.backend()._database.connection() as db:
                        self.assertEqual(db.execute(
                            "SELECT attempts FROM work_items WHERE stage='reading' AND item=%s", (asset_id,)
                        ).fetchone(), (int(refused),))
                    self.assertNotIn(asset_id, {record['asset'] for record in publisher.records().values()})

    def test_alternate_copy_failures_wait_and_reopen_when_selection_clears(self) -> None:
        from datetime import datetime, timedelta, timezone

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        cases = (('pages_differ', False, True), ('work_unconfirmed', False, True),
                 ('pages_differ', True, True), ('work_unconfirmed', False, False))
        for reason, retained, failed in cases:
            with self.subTest(reason=reason, retained=retained, failed=failed), TemporaryDirectory() as folder:
                base = Path(folder)
                catalog, reception, _, asset_id = setup_library(base, self)
                library, reading = base / 'library', base / 'reading'
                reading.mkdir(mode=0o755)
                publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
                state = catalog.working_set('admit', {'assets': [asset_id]})
                state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
                    'family': 'BD', 'series': 'Waiting series', 'number': 4, 'title': 'First title'}}
                catalog.save(state, expected=state['revision'])
                cutoff = datetime.now(timezone.utc) + timedelta(days=(reason == 'pages_differ'))
                operation = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
                state = catalog.working_set('admit', {'assets': [asset_id]})
                state['assets'][asset_id]['reader_selection'] = {'review': reason, 'signature': operation['signature']}
                catalog.save(state, expected=state['revision'])
                service = ReadingContinuous(catalog, library, publisher, cutoff, backfill=True)
                self.addCleanup(service.close)
                work = service.work
                now = datetime.now(timezone.utc)
                if failed:
                    suffix = ':backfill' if reason == 'pages_differ' else ''
                    work.add('reading', asset_id, input_rev=operation['id'],
                             method=f'reading-copy-v4:{cutoff.isoformat()}{suffix}', now=now)
                    old = work.claim_item('reading', asset_id, 'old', now=now)
                    assert old is not None
                    work.fail(old, 'LibraryError: Reading issue has an unresolved alternate copy', now=now)
                    if reason == 'pages_differ':
                        # The scan policy checks old holds once, including those with no qualified peer.
                        self.assertEqual(service.step(), 'blocked')
                else:
                    self.assertEqual(service.step(), 'blocked')

                for _ in range(2):
                    self.assertEqual(service.step(), 'idle')
                with catalog.backend()._database.connection() as db:
                    row = db.execute("SELECT state, attempts, wait_reason FROM work_items WHERE stage='reading'").fetchone()
                wait_reason = 'reading_scan_choice' if reason == 'pages_differ' else 'reading_alternate_copy_selection'
                self.assertEqual(row, ('blocked', 0, wait_reason))
                self.assertFalse(publisher.records())

                state = catalog.working_set('admit', {'assets': [asset_id]})
                asset = state['assets'][asset_id]
                if retained:
                    del asset['admission']
                    asset['reader_selection'] = {'duplicate_of': 'b' * 64, 'journal': 'c' * 64}
                else:
                    asset.pop('reader_selection')
                catalog.save(state, expected=state['revision'])
                self.assertEqual(service.step(), 'done')
                self.assertEqual(asset_id in {record['asset'] for record in publisher.records().values()}, not retained)

    def test_alternate_copy_choice_does_not_hold_up_the_next_publication(self) -> None:
        from datetime import datetime, timedelta, timezone
        from typing import Callable, cast
        from zipfile import ZipFile

        from library.admission import AdmissionPublisher
        from library.catalog import Catalog
        from library.intake import receive
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library
        from test_library_readers import image_bytes

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        setup = cast(Callable[[Path, unittest.TestCase], tuple[Catalog, Path, Path, str]], setup_library)
        catalog, reception, _, first = setup(base, self)
        library, reading = base / 'library', base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        source = 'https://www7.bookys-ebooks.com/bandes-dessinees/2-album'
        second_copy = reception / 'package/second.cbz'
        with ZipFile(second_copy, 'w') as archive:
            archive.writestr('001.png', image_bytes())
            archive.writestr('002.png', image_bytes())
        state = receive(catalog, reception, {'items': {source: {'title': 'Second title'}}},
                        {'submissions': {source: {'status': 'queued', 'name': 'second', 'package_id': 2}}},
                        [{'pid': 2, 'name': 'second', 'folder': 'package', 'links': [
                            {'fid': 2, 'name': second_copy.name, 'status': 0, 'size': second_copy.stat().st_size}]}],
                        stable_seconds=.01)
        second, = set(state['assets']) - {first}
        for asset, number, title in ((first, 1, 'First title'), (second, 2, 'Second title')):
            state['assets'][asset]['work_result'] = {'status': 'identified', 'work': {
                'family': 'BD', 'series': 'Waiting series', 'number': number, 'title': title}}
        catalog.save(state, expected=state['revision'])

        cutoff = datetime.now(timezone.utc)
        admission = AdmissionPublisher(catalog, reception, library, isolated=True)
        first_admission = admission.publish_asset(first)
        second_admission = admission.publish_asset(second)
        service = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(service.close)
        work = service.work
        work.add('reading', first, input_rev=first_admission['id'], method=service.method, now=cutoff)
        work.add('reading', second, input_rev=second_admission['id'], method=service.method,
                 now=cutoff + timedelta(microseconds=1))
        state = catalog.working_set('admit', {'assets': [first]})
        state['assets'][first]['reader_selection'] = {'review': 'pages_differ', 'signature': first_admission['signature']}
        catalog.save(state, expected=state['revision'])

        # Discovery already passed the first asset when the copy choice became pending.
        service.after = first
        self.assertEqual(service.step(), 'blocked')
        self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1, 'ready': 1}})
        event = work.events('reading', first)[0]
        self.assertEqual(event[2], 'blocked')
        self.assertIn('Reading issue has an unresolved alternate copy', event[3])
        self.assertEqual(service.step(), 'done')
        self.assertEqual({record['asset'] for record in publisher.records().values()}, {second})
        self.assertEqual(service.step(), 'idle')

        state = catalog.working_set('admit', {'assets': [first]})
        del state['assets'][first]['reader_selection']
        catalog.save(state, expected=state['revision'])
        self.assertEqual(service.step(), 'done')
        self.assertEqual({record['asset'] for record in publisher.records().values()}, {first, second})
        self.assertEqual(work.counts('reading'), {'reading': {'done': 2}})
        self.assertEqual([event[2] for event in reversed(work.events('reading', first))],
                         ['ready', 'ready', 'claimed', 'blocked', 'ready', 'claimed', 'done'])

    def test_scan_choice_uses_the_current_issue_and_eligible_peers(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import patch
        from zipfile import ZipFile

        from library.admission import AdmissionPublisher
        from library.intake import receive
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library
        from test_library_readers import image_bytes

        cases = [('separate published runs', 0), ('separate private runs', 0),
                 ('cross-family unknown year', 0), ('relocated run', 0)]
        cases += [(reason, index) for reason in ('excluded peer', 'unknown family', 'adult conflict')
                  for index in (0, 1)]
        for case, index in cases:
            with self.subTest(case=case, index=index), TemporaryDirectory() as folder:
                base = Path(folder)
                catalog, reception, _, first = setup_library(base, self)
                public = base / 'reading'
                public.mkdir(mode=0o755)
                publisher = ReadingPublisher(public, catalog.directory, check_mount=lambda: None)
                library = base / 'library'
                service = ReadingContinuous(catalog, library, publisher, datetime.now(timezone.utc), backfill=True)
                self.addCleanup(service.close)
                source = 'https://www7.bookys-ebooks.com/bandes-dessinees/2-album'
                other = reception / 'package/other.cbz'
                with ZipFile(other, 'w') as archive:
                    archive.writestr('001.png', image_bytes())
                    archive.writestr('002.png', image_bytes())
                state = receive(catalog, reception, {'items': {source: {'title': 'Shared title'}}},
                                {'submissions': {source: {'status': 'queued', 'name': 'other', 'package_id': 2}}},
                                [{'pid': 2, 'name': 'other', 'folder': 'package', 'links': [
                                    {'fid': 2, 'name': other.name, 'status': 0, 'size': other.stat().st_size}]}],
                                stable_seconds=.01)
                second, = set(state['assets']) - {first}
                for key in (first, second):
                    state['assets'][key]['work_result'] = {'status': 'identified', 'work': {
                        'family': 'Comics', 'series': 'Sample series', 'title': 'Shared title', 'number': 2}}
                catalog.save(state, expected=state['revision'])
                admission = AdmissionPublisher(catalog, reception, library, isolated=True)

                if case == 'relocated run':
                    from library.reading import describe_asset

                    admission.publish_asset(first)
                    self.assertEqual(service.step(), 'done')
                    old_key, = publisher.records()
                    with patch('library.reading.qualified_names', return_value={first: {'year': 1990}}):
                        old_book = describe_asset(catalog, first, catalog.get('assets', first),
                                                  allow_integrals=True)
                    with patch.object(publisher, 'locations', return_value={
                            old_key: (publisher.records()[old_key]['target'], old_book.issue_key)}), \
                            patch('library.reading.qualified_names', return_value={second: {'year': 2016}}):
                        admission.publish_asset(second)
                        self.assertEqual(service.step(), 'done')
                    self.assertEqual({row['asset'] for row in publisher.records().values()}, {first, second})
                    continue

                if case == 'cross-family unknown year':
                    with patch('library.reading.qualified_names', return_value={first: {'year': 1990}}):
                        state = catalog.working_set('admit', {'assets': [second]})
                        state['assets'][second]['work_result']['work']['family'] = 'BD'
                        catalog.save(state, expected=state['revision'])
                        admission.publish_asset(first)
                        self.assertEqual(service.step(), 'done')
                        admission.publish_asset(second)
                        self.assertEqual(service.step(), 'done')
                    self.assertEqual({row['asset'] for row in publisher.records().values()}, {first})
                    continue

                if case.startswith('separate'):
                    proofs = {first: {'year': 1990}, second: {'year': 2016}}
                    with patch('library.reading.qualified_names', return_value=proofs):
                        admission.publish_asset(first)
                        if case == 'separate published runs':
                            self.assertEqual(service.step(), 'done')
                        admission.publish_asset(second)
                        if case == 'separate private runs':
                            state = catalog.working_set('admit', {'assets': [first]})
                            asset = state['assets'][first]
                            asset['reader_selection'] = {'review': 'pages_differ',
                                                         'signature': asset['admission']['signature']}
                            catalog.save(state, expected=state['revision'])
                            self.assertEqual(service.step(), 'done')
                        self.assertEqual(service.step(), 'done')
                    self.assertEqual({row['asset'] for row in publisher.records().values()}, {first, second})
                    continue

                for key in (first, second):
                    admission.publish_asset(key)
                self.assertEqual(service.step(), 'blocked')
                self.assertEqual(service.step(), 'blocked')
                self.assertFalse(publisher.records())
                changed, expected = (first, second) if index == 0 else (second, first)
                state = catalog.working_set('admit', {'assets': [changed]})
                peer = state['assets'][changed]
                if case == 'excluded peer':
                    peer['disposition'] = 'exclude'
                elif case == 'unknown family':
                    peer['work_result']['work']['family'] = None
                else:
                    peer['work_result']['field_conflicts'] = {'adult': [{'value': True}]}
                catalog.save(state, expected=state['revision'])
                for _ in range(3):
                    service.step()
                self.assertEqual({row['asset'] for row in publisher.records().values()}, {expected})

    def test_terminal_failure_is_due_once_after_reading_method_changes(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.french_metadata import ONE_SHOT_PROOF_METHOD
        from library.reading_continuous import ReadingContinuous
        from library.stage_model import StepResult
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, _, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'number': 4, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        cutoff = datetime.now(timezone.utc)
        operation = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)['id']

        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        now = datetime.now(timezone.utc)
        work.add('reading', asset_id, input_rev=operation, method=f'reading-copy-v1:{cutoff.isoformat()}', now=now)
        old = work.claim('reading', 'reading', now=now)
        assert old is not None

        current = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(current.close)
        current.discover(now)
        self.assertIsNone(current.claim(now))
        now += timedelta(seconds=current.work.lease_seconds + 1)
        expired = current.claim(now)
        assert expired is not None
        self.assertEqual((expired.item, expired.method, expired.attempts), (asset_id, old.method, 2))
        self.assertFalse(work.done(old, now=now))
        self.assertTrue(work.fail(expired, 'Reading publication requires a confirmed family, series and issue', now=now))
        current.discover(now)
        retry = current.claim(now)
        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual((retry.item, retry.input_rev, retry.attempts), (asset_id, operation, 1))

        self.assertTrue(work.fail(retry, 'Still ineligible under current rules', now=now))
        current.discover(now)
        self.assertIsNone(current.claim(now))
        self.assertEqual(current.step(), 'idle')

        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result']['one_shot_proof'] = {'method': ONE_SHOT_PROOF_METHOD}
        catalog.save(state, expected=state['revision'])
        with patch.object(current.actor, 'execute', return_value=StepResult('done')) as publish:
            self.assertEqual(current.step(), 'done')
        self.assertEqual(publish.call_args.args[0].input_revision, operation)
        self.assertEqual(publish.call_args.args[0].method, current.method + ':one-shot')

    def test_stale_claim_cannot_finish_after_a_method_reset(self) -> None:
        from datetime import datetime, timedelta, timezone

        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        catalog, _, _, asset_id = setup_library(Path(directory.name), self)
        work = WorkItems(catalog.backend()._database, max_attempts={'reading': 3}, lease_seconds=10)
        self.addCleanup(work.close)
        now = datetime.now(timezone.utc)
        work.add('reading', asset_id, input_rev='rev', method='m1', now=now)
        stale = work.claim('reading', 'reading', now=now)
        assert stale is not None
        now += timedelta(seconds=11)
        second = work.claim('reading', 'reading', now=now)
        assert second is not None and second.attempts == 2
        self.assertTrue(work.retry(second, 'again', timedelta(0), now=now))
        with work._tx() as db:
            self.assertEqual(work.add_in(db, 'reading', asset_id, input_rev='rev', method='m2', now=now), 'superseded')
        fresh = work.claim('reading', 'reading', now=now)
        assert fresh is not None
        self.assertEqual((fresh.attempts, fresh.method), (stale.attempts, 'm2'))
        self.assertFalse(work.done(stale, now=now))
        self.assertTrue(work.done(fresh, now=now))

    def test_backfill_publishes_admission_committed_before_cutoff(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.primitives import LibraryLockBusy
        from library.reading_continuous import OUTSIDE_CUTOFF, ReadingContinuous
        from library.work_actor import SHARED_DELAY
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, _, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'number': 4, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        operation = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)['id']
        cutoff = datetime.now(timezone.utc) + timedelta(seconds=1)
        now = cutoff + timedelta(minutes=10)

        normal = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(normal.close)
        with patch('library.reading_continuous.datetime') as clock:
            clock.now.return_value = now
            self.assertEqual(normal.step(), 'idle')
            # A previously queued job from before the backfill method was marked separately.
            normal.work.add('reading', asset_id, input_rev=operation, method=normal.method, now=now)
            self.assertEqual(normal.step(), 'done')
            self.assertEqual(normal.work.events('reading', asset_id)[0][2:], ('done', f'unknown {OUTSIDE_CUTOFF}'))
            self.assertFalse(list(reading.rglob('*.cbz')))

            normal.backfill = True
            with patch.object(publisher, 'publish', side_effect=LibraryLockBusy('fixture')):
                self.assertEqual(normal.step(), 'defer')
            self.assertEqual(normal.step(), 'idle')
            clock.now.return_value = now + SHARED_DELAY
            self.assertEqual(normal.step(), 'done')
        self.assertEqual(len(list(reading.rglob('*.cbz'))), 1)

    def test_backfill_replays_legacy_out_of_scope_only_for_legacy_methods(self) -> None:
        from datetime import datetime, timedelta, timezone

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from library.stage_model import StepResult
        from library.work_actor import WorkActor
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, _, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        state = catalog.working_set('admit', {'assets': [asset_id]})
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'number': 4, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        operation = AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)['id']
        cutoff = datetime.now(timezone.utc) + timedelta(seconds=1)
        now = cutoff + timedelta(minutes=10)
        backfill = ReadingContinuous(catalog, library, publisher, cutoff, backfill=True)
        self.addCleanup(backfill.close)
        detail = 'Admission is outside continuous reading scope'
        actor = WorkActor(backfill.store, backfill.work, 'reading',
                          lambda task, at: StepResult('done', diagnostic={'detail': detail}))
        for method, replayed in ((f'reading-copy-v2:{cutoff.isoformat()}', True),
                                 (f'{backfill.method}:backfill', False)):
            with self.subTest(method=method):
                backfill.work.add('reading', asset_id, input_rev=operation, method=method, now=now)
                self.assertEqual(actor.step(now=now), 'done')
                backfill.discover(now)
                self.assertEqual(backfill.claim(now) is not None, replayed)
                with backfill.store._database.connection(write=True) as db:
                    db.execute("DELETE FROM work_items WHERE stage='reading'")

    def test_operator_proof_and_qualified_periodical_reach_normal_publisher(self) -> None:
        from datetime import datetime, timezone
        import json
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.periodicals import periodical_result
        from library.reading import candidate
        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        for case, work, proof, expected in (
            ('run', {'status': 'identified', 'work': {'family': 'Comics', 'series': 'Batman', 'number': '2'}},
             {'year': 2011, 'volume': '1'}, 'comics/Batman (2011)/Batman (2011) v01 #002.cbz'),
            ('chapter', {'status': 'identified', 'work': {'family': 'Manga', 'series': 'Saga', 'number': '3'}},
             {'chapter': '9'}, 'manga/Saga/Saga v03 c009.cbz'),
            ('standalone', {'status': 'identified', 'work': {'family': 'BD', 'title': 'A standalone book'}},
             {'standalone': True}, 'bd/_oneshots/A standalone book.cbz'),
            ('catalogue-standalone', {'status': 'series_identified', 'reason_code': 'series_proof_accepted',
             'work': {'family': 'BD', 'title': 'A proven standalone', 'series': 'A proven standalone', 'number': ''},
             'series_proof': {'method': 'printed-series-volume-abc-v1', 'checks': [],
                              'records': [{'title': 'A proven standalone', 'series': '', 'edition_number': ''}]}},
             {}, 'bd/_oneshots/A proven standalone.cbz'),
            ('periodical', periodical_result({'provenance': {
                'series': [{'scope': 'asset', 'source': 'fixture', 'value': 'Fillette'}],
                'number': [{'scope': 'asset', 'source': 'fixture', 'value': '12'}],
             }}), {'month': '1967-06'}, 'periodicals/Fillette/Fillette #012 1967-06.cbz'),
        ):
            with self.subTest(case=case):
                root = base / case
                root.mkdir()
                catalogue, reception, _, asset = setup_library(root, self)
                state = catalogue.working_set('admit', {'assets': [asset]})
                self.assertIsNotNone(work)
                state['assets'][asset]['work_result'] = work
                catalogue.save(state, expected=state['revision'])
                library = root / 'library'
                private = AdmissionPublisher(catalogue, reception, library, isolated=True)
                private.publish_asset(asset)
                proof_file = root / 'proofs.json'
                proof_file.write_text(json.dumps({'schema': 1, 'assets': {
                    asset: {'reference': 'approved fixture evidence', **proof}}}))
                target_root = root / 'reading'
                target_root.mkdir(mode=0o755)
                publisher = ReadingPublisher(target_root, catalogue.directory, check_mount=lambda: None)
                with patch.dict(os.environ, {'BOOKSYS_READING_NAME_PROOFS': str(proof_file)}):
                    book = candidate(catalogue, library, asset)
                    self.assertEqual(publisher.target(book), expected)
                    if case == 'periodical':
                        continuous = ReadingContinuous(catalogue, library, publisher, datetime.now(timezone.utc),
                                                       backfill=True)
                        self.addCleanup(continuous.close)
                        continuous.step()
                        self.assertEqual(continuous.work.counts('reading'), {'reading': {'done': 1}})
                    else:
                        self.assertEqual(publisher.publish(book, None), 'published')
                    self.assertEqual((target_root / expected).read_bytes(), book.source.read_bytes())

    def test_discovers_after_cutover_and_skips_revised_admission(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        def admit(title: str) -> str:
            state = catalog.working_set('identify', {'assets': [asset_id]})
            state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
                'family': 'BD', 'series': 'Old series', 'number': 4, 'title': title}}
            catalog.save(state, expected=state['revision'])
            # Intent time can precede cutover. The committed copy is stamped later.
            with patch('library.admission.now', return_value='2026-01-01T00:00:00+00:00'):
                admission = AdmissionPublisher(catalog, reception, library, isolated=True)
                first = admission.publish_asset(asset_id)
                self.assertEqual(admission.publish_asset(asset_id), first)
                return first['id']

        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        admit('Before cutover')
        cutoff = datetime.now(timezone.utc)
        work.add('reading', asset_id, input_rev='obsolete', method='reading-copy-v1:old-cutoff')
        normal = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(normal.close)
        normal.step()
        self.assertEqual(list(reading.iterdir()), [])
        self.assertEqual(work.counts('reading'), {'reading': {'ready': 1}})

        initial_operation = admit('After cutover')
        self.assertEqual(normal.step(), 'done')
        target = reading / 'bd/Old series/Old series v04 - After cutover.cbz'
        self.assertTrue(target.is_file())
        first = target.read_bytes()
        original_bytes = original.read_bytes()

        def unavailable() -> None:
            raise OSError('Isolated reading storage unavailable')

        with patch.object(publisher, 'check_mount', unavailable):
            updated_operation = admit('Improved metadata')
            self.assertNotEqual(updated_operation, initial_operation)
            work.add('copies', asset_id, input_rev='normal-copy-sha', method='copies')
            copied = work.claim('copies', 'copies')
            assert copied is not None
            self.assertTrue(work.done(copied))
            restarted_again = ReadingContinuous(catalog, library, publisher, cutoff)
            self.addCleanup(restarted_again.close)
            restarted_again.after = 'f' * 64  # The regular admission sweep has passed this asset.
            restarted_again.step()
        self.assertEqual(target.read_bytes(), first)
        target.write_bytes(b'Komga-edited content')
        restarted_again.step()
        self.assertEqual(target.read_bytes(), b'Komga-edited content')
        with catalog.backend()._database.connection() as db:
            row = db.execute("SELECT state, input_rev FROM work_items WHERE stage='reading' AND item=%s",
                             (asset_id,)).fetchone()
        self.assertEqual(row, ('done', initial_operation))

        # Previously queued work for a revised operation settles without reading its source or target.
        target.unlink()
        target.parent.rmdir()
        work.add('reading', asset_id, input_rev=updated_operation, method=f'reading-copy-v3:{cutoff.isoformat()}')
        with patch('library.reading_continuous.select_candidate', side_effect=AssertionError('unexpected source')):
            restarted_again.step()
        self.assertFalse(target.parent.exists())
        self.assertEqual(work.counts('reading'), {'reading': {'done': 1}})
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_publish_waits_when_the_nas_is_unavailable(self) -> None:
        from datetime import datetime, timedelta, timezone
        from errno import EACCES, EIO, ENOENT, ESTALE
        from unittest.mock import patch

        from library.reading_continuous import ReadingContinuous
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, _, _, asset_id = setup_library(base, self)
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)
        now = datetime.now(timezone.utc)
        continuous = ReadingContinuous(catalog, base / 'library', publisher, now)
        self.addCleanup(continuous.close)
        continuous.work.add('reading', asset_id, input_rev='r', method=continuous.method, now=now)

        for minutes, error, outcome, attempts, reason in (
                (0, EIO, 'defer', 0, 'nas_unavailable'),
                (1, ESTALE, 'defer', 0, 'nas_unavailable'),
                (2, EACCES, 'defer', 0, 'nas_unavailable'),
                (3, ENOENT, 'retry', 1, 'retry')):
            with patch.object(publisher, 'locations', side_effect=OSError(error, 'fixture')):
                self.assertEqual(continuous.actor.step(now=now + timedelta(minutes=minutes), gate_result=''), outcome)
            with catalog.backend()._database.connection() as db:
                self.assertEqual(db.execute(
                    "SELECT state,attempts,wait_reason FROM work_items WHERE stage='reading'"
                ).fetchone(), ('waiting', attempts, reason))

    def test_external_only_admission_stays_outside_and_unmanaged_copy_is_visible(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading_continuous import ReadingContinuous
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        # The admission can read the same synthetic original through either source seam.
        origin_id = catalog.get('assets', asset_id)['origins'][0]
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        native_source = state['origins'][origin_id]['source']
        state['origins'][origin_id]['source'] = 'external:' + str(original.relative_to(reception))
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'Comics', 'series': 'Archived series', 'number': 7, 'title': 'First title'}}
        catalog.save(state, expected=state['revision'])
        cutoff = datetime.now(timezone.utc)
        with patch('library.intake.EXTERNAL_ROOT', reception):
            AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        archived = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(archived.close)
        self.assertEqual(archived.step(), 'done')
        self.assertEqual(archived.work.events('reading', asset_id)[0][2:],
                         ('done', 'unknown Admission is outside continuous reading scope'))
        self.assertEqual(list(reading.iterdir()), [])

        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id]['source'] = native_source
        state['assets'][asset_id]['work_result']['work']['title'] = 'Other title'
        catalog.save(state, expected=state['revision'])
        AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        target = reading / 'comics/Archived series/Archived series #007 - Other title.cbz'
        target.parent.mkdir(parents=True, mode=0o755)
        target.parent.parent.chmod(0o755)
        alias = target.with_name(target.name.lower())
        alias.write_bytes(b'local collection')

        native = ReadingContinuous(catalog, library, publisher, cutoff)
        self.addCleanup(native.close)
        native.step()
        work = WorkItems(catalog.backend()._database)
        self.addCleanup(work.close)
        self.assertEqual(work.counts('reading'), {'reading': {'blocked': 1}})
        events = work.events('reading', asset_id)
        self.assertIn('Relocation would create a case or Unicode collision', events[0][3])
        retained = alias.rename(reading / 'retained.cbz')
        now = datetime.now(timezone.utc)
        recheck = native.target_available

        def revised_during_check(asset: str, operation: str, records: dict[str, Record]) -> bool:
            with catalog.backend()._database.connection() as db:
                self.assertIsNone(db.execute("""
                    SELECT 1 FROM pg_stat_activity
                    WHERE state='idle in transaction' AND query LIKE '%WITH page AS MATERIALIZED%'
                    """).fetchone())
            work.add('reading', asset, input_rev='revised', method=native.method, now=now,
                     blocked='conflict_wait')
            return recheck(asset, operation, records)

        native.after = ''
        with patch.object(native, 'target_available', side_effect=revised_during_check) as probe:
            native.discover(now)
        probe.assert_called_once()
        with catalog.backend()._database.connection() as db:
            self.assertEqual(db.execute(
                "SELECT input_rev,state FROM work_items WHERE stage='reading'"
            ).fetchone(), ('revised', 'blocked'))

        native.after = ''
        native.discover(now + timedelta(seconds=1))
        self.assertEqual(native.actor.step(now=now + timedelta(seconds=1)), 'done')
        self.assertTrue(target.is_file())
        self.assertEqual(retained.read_bytes(), b'local collection')


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'),
                     'Requires an isolated PostgreSQL fixture')
class IntegralReadingTests(unittest.TestCase):
    def test_exact_integral_uses_its_own_stable_path_beside_numbered_issues(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        from library.admission import AdmissionPublisher
        from library.reading import candidate
        from library.reading_exact import publish_exact
        from library.work_items import WorkItems
        from test_library_publish import setup_library

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        catalog, reception, original, asset_id = setup_library(base, self)
        library = base / 'library'
        reading = base / 'reading'
        reading.mkdir(mode=0o755)
        publisher = ReadingPublisher(reading, catalog.directory, check_mount=lambda: None)

        origin_id = catalog.get('assets', asset_id)['origins'][0]
        source = original.parent / 'Old series (2020) #INT005 - Complete.cbz'
        original.rename(source)
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id].update(source='external:' + str(source.relative_to(reception)),
                                          path=str(source.relative_to(reception)))
        state['assets'][asset_id]['work_result'] = {'status': 'identified', 'work': {
            'family': 'BD', 'series': 'Old series', 'title': 'Complete', 'number': 5, 'integral': True}}
        catalog.save(state, expected=state['revision'])
        with patch('library.intake.EXTERNAL_ROOT', reception):
            AdmissionPublisher(catalog, reception, library, isolated=True).publish_asset(asset_id)
        WorkItems.upgrade(catalog.backend()._database)

        with self.assertRaises(LibraryError):
            candidate(catalog, library, asset_id)
        book = candidate(catalog, library, asset_id, allow_integrals=True)

        contents = b'numbered tome'
        issue = base / 'numbered.cbz'
        issue.write_bytes(contents)
        numbered = Candidate('f' * 64, hashlib.sha256(contents).hexdigest(),
                             issue, 'BD', 'Old series', '5', 'Numbered')
        publisher.publish(numbered, 'bd/Old series/Old series v05 - Numbered.cbz')
        target = 'bd/Old series/Old series Intégrale 05 - Complete.cbz'
        self.assertEqual(publisher.target(book), target)
        admission = catalog.backend().get('assets', asset_id, media=False)['admission']
        entries = [{'asset': asset_id, 'operation': admission['operation'], 'sha256': book.sha256, 'target': target}]
        self.assertEqual(list(publish_exact(catalog, library, publisher, entries, apply=False))[0]['disposition'], 'candidate')
        self.assertFalse((reading / target).exists())
        self.assertEqual(list(publish_exact(catalog, library, publisher, entries, apply=True))[0]['disposition'], 'published')
        self.assertEqual((reading / target).read_bytes(), book.source.read_bytes())
        self.assertEqual((reading / 'bd/Old series/Old series v05 - Numbered.cbz').read_bytes(), contents)

        self.assertEqual(publisher.target(replace(book, title='Corrected title')), target)
        self.assertEqual(publisher.target(replace(book, asset='e' * 64, issue='6')), target)

        numbered_label = source.parent / 'Old series (2020) #05.cbz'
        state = catalog.working_set('admit', {'assets': [asset_id], 'origins': [origin_id]})
        state['origins'][origin_id].update(source='external:' + str(numbered_label.relative_to(reception)),
                                          path=str(numbered_label.relative_to(reception)))
        catalog.save(state, expected=state['revision'])
        with self.assertRaisesRegex(LibraryError, 'confirmed integral marker'):
            candidate(catalog, library, asset_id, allow_integrals=True)

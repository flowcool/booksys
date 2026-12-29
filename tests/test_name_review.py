"""The review list of adult files that wait for a name. Synthetic names only."""
from __future__ import annotations

from contextlib import redirect_stdout
import csv
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from library.name_review import Doubtful, export_names, propose
from library.primitives import LibraryError, digest, empty
from tests.postgres_fixture import create_catalog
from tests.test_operator_names import add, key, reading_publisher


class ProposalTests(unittest.TestCase):
    def test_reads_only_complete_names(self):
        for labels, expected in (
                ([('Quiet Saga T03.cbz', '')], ('Quiet Saga', '3', '', '')),
                ([('Quiet_Saga_03.cbz', '')], ('Quiet Saga', '3', '', '')),
                ([('Quiet Saga - T03 - Night.pdf', '')], ('Quiet Saga', '3', '', 'Night')),
                ([('Quiet Saga - 03 - Night @BD_X18.cbz', '')], ('Quiet Saga', '3', '', 'Night')),
                ([('Quiet Saga Chapitre 07.cbz', '')], ('Quiet Saga', '', '7', '')),
                ([('Quiet Saga - ch. 7 - Night.cbz', '')], ('Quiet Saga', '', '7', 'Night')),
                ([('Quiet Saga T03.cbz', 'Quiet Saga - Tome 3 - Night')], ('Quiet Saga', '3', '', 'Night')),
                ([('Quiet Saga 3.cbz', 'Quiet Saga - Tome 3')], ('Quiet Saga', '3', '', '')),
                ([('Quiet Saga T03.cbz', ''), ('quiet saga - 03.cbz', '')], ('Quiet Saga', '3', '', '')),
                ([('Quiet Saga T03@BD_X18.cbz', '')], ('Quiet Saga', '3', '', '')),
                ([('Quiet Saga T03 [@Uploader].cbz', '')], ('Quiet Saga', '3', '', '')),
                ([('Quiet@Home ch 3.cbz', '')], ('Quiet@Home', '', '3', '')),
                ([('Lonely Title.cbz', 'New this week')], None)):
            with self.subTest(labels):
                self.assertEqual(propose(labels), expected)

    def test_a_doubtful_name_gives_no_proposal(self):
        for labels in (
                [('Quiet Saga ch 1-3.cbz', '')], [('Quiet Saga ch 1 ch 2.cbz', '')],
                [('Quiet Saga T03 ch 4.cbz', '')], [('Quiet Saga ch 3.5.cbz', '')],
                [('Quiet Saga ch 3 extra words.cbz', '')], [('[Artist] Quiet Saga T03.cbz', '')],
                [('Quiet Saga T03@Home.cbz', '')], [('Quiet Saga T03.cbz', 'Quiet Saga@Home - Tome 3')],
                [('Quiet Saga T03 [preview].cbz', '')], [('Quiet Saga - T03 - Album complet.cbz', '')],
                [('Quiet Saga T03.cbz', 'Quiet Saga - Tome 4')], [('Quiet Saga T03.cbz', 'Other Saga - Tome 3')],
                [('Quiet Saga - T03 - Night.cbz', 'Quiet Saga - T03 - Day')],
                [('Other Story.cbz', 'Quiet Saga - Tome 3')],
                [('Quiet Saga T03.cbz', ''), ('Quiet Saga T04.cbz', '')]):
            with self.subTest(labels), self.assertRaises(Doubtful):
                propose(labels)


class PlacementIndexTests(unittest.TestCase):
    def test_gives_the_placement_of_a_complete_read(self):
        from library import operator_names
        from library.operator_names import METHOD, PlacementIndex, Publications, _list_record, _place
        from library.reading import ReadingPublisher, issue_key

        records, locations, legacy_keys = {}, {}, {}

        def publish(family, series, number, target, *, moved='', alias='', legacy=''):
            ident = issue_key(family, series, str(number), False)
            records[ident] = {'asset': key(100 + len(records)), 'sha256': key(1), 'target': target,
                              'previous': '', 'pending': False}
            if moved:
                locations[ident] = moved, alias
            if legacy:
                legacy_keys[ident] = legacy

        for index in range(300):
            publish('BD_X18', f'Other {index}', 1, f'adult/Other {index}/Other {index} v01.cbz')
        publish('BD_X18', 'Quiet Saga', 1, 'adult/Quiet Saga/Quiet Saga v01.cbz')
        publish('Manga', 'Owned Saga', 1, 'adult/Owned Saga/Owned Saga v01.cbz')
        publish('BD', 'Mixed Saga', 1, 'adult/Mixed Saga/Mixed Saga v01.cbz')
        publish('Comics', 'Mixed Saga', 2, 'adult/Mixed Saga/Mixed Saga v02.cbz')
        publish('BD_X18', 'Old Name', 1, 'adult/Old Name/Old Name v01.cbz', moved='adult/New Name/New Name v01.cbz',
                alias=issue_key('BD_X18', 'New Name', '1', False))
        publish('BD_X18', 'Moved Saga', 1, 'adult/Moved Saga/Moved Saga v01.cbz', moved='adult/Taken/Taken v01.cbz')
        publish('BD_X18', 'Taken', 2, 'adult/Taken/Taken v02.cbz')
        publish('BD_X18', 'Dated', 1, 'adult/Dated/Dated v01.cbz', legacy=issue_key('BD_X18', 'Plain', '1', False))
        publications = Publications(ReadingPublisher, records, locations, legacy_keys, frozenset(), frozenset(), {})
        index, listed, seen, outcomes = PlacementIndex(publications), {}, [], set()

        def observed(row, near, rows):
            seen.append(len(near.records) + len(rows))
            return _place(row, near, rows)

        names = ['Quiet Saga', 'quiet saga', 'Owned Saga', 'Mixed Saga', 'Old Name', 'New Name', 'Moved Saga', 'Taken',
                 'Dated', 'Plain', 'Fresh', 'Fresh', 'FRESH', 'Other 7']
        with patch.object(operator_names, '_place', side_effect=observed):
            for position, (series, volume) in enumerate((name, volume) for volume in '123' for name in names):
                proof = {'method': METHOD, 'kind': 'volume', 'series': series, 'title': '', 'volume': volume,
                         'chapter': '', 'family': 'BD_X18'}
                row = {'asset': key(1000 + position), 'proof': proof}
                expected = _place(row, publications, listed)
                with self.subTest(series=series, volume=volume):
                    self.assertEqual(index.place(row), expected)
                if expected.outcome == 'approved':
                    _list_record(listed, row['asset'], {**proof, 'family': expected.family}, expected.path)
                outcomes.add(expected.outcome)
        self.assertEqual(index.listed, listed)
        self.assertLess(max(seen), 10)
        self.assertGreaterEqual(outcomes, {'approved', 'work_already_published', 'same_work_in_list', 'series_conflict'})


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class NameReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        reading_publisher(self, self.folder)

    def rows(self, path):
        with path.open(encoding='utf-8-sig', newline='') as stream:
            return {row['asset']: row for row in csv.DictReader(stream, delimiter=';')}

    def test_exports_waiting_files_that_approve_names_can_read(self):
        from library.operator_names import approve_names, read_list

        state = empty()
        review = {'status': 'review', 'work': {}}
        saga = add(state, 1, label='Quiet Saga T03.cbz', pages=48, work_result=review,
                   identification_failures={'count': 3, 'manual': 'three_failed_searches'})
        chapter = add(state, 2, label='Quiet Saga Chapitre 7.cbz', scope='BD_Adults')
        plain = add(state, 3, label='-Lonely; "Title".cbz')
        again = add(state, 4, label='Quiet Saga - Tome 3.cbz')
        add(state, 5, label='Quiet Saga T05.cbz', scope='N_art_Comics')
        add(state, 6, label='Quiet Saga T06.cbz', scope='Hentais_Scans_World')
        add(state, 7, label='Quiet underage T07.cbz')
        add(state, 8, label='Quiet Saga T08.cbz', work_result={
            'status': 'identified', 'work': {'family': 'BD_X18', 'series': 'Quiet Saga', 'number': '8'}})
        add(state, 9, label='Quiet Saga T09.cbz', disposition='exclude')
        add(state, 10, label='Quiet Saga T10.cbz', reader_selection={'duplicate_of': saga})
        state['origins'][next(iter(state['assets'][plain]['origins']))]['telegram']['caption'] = '=1+1\nsecond line'
        catalog = create_catalog(self, self.folder / 'state', state)
        before, output = catalog.revision, self.folder / 'review.csv'

        report = export_names(catalog, ['BD_X18', 'BD_Adults'], output)
        self.assertEqual(report['rows'], 4)
        self.assertEqual(report['reasons'], {'proposed': 2, 'no_number': 1, 'same_work_in_list': 1})
        self.assertEqual(report['skipped'], {'content_screen': 1, 'already_identified': 1, 'not_eligible': 1,
                                             'duplicate_copy': 1})
        self.assertEqual(catalog.revision, before)
        rows = self.rows(output)
        self.assertEqual(set(rows), {saga, chapter, plain, again})
        self.assertEqual({name: rows[saga][name] for name in ('decision', 'nom_actuel', 'nom_final', 'serie', 'tome',
                                                              'pages', 'canal', 'message', 'etat')},
                         {'decision': '', 'nom_actuel': 'Quiet Saga T03.cbz', 'serie': 'Quiet Saga', 'tome': '3',
                          'nom_final': 'adult/Quiet Saga/Quiet Saga v03.cbz', 'pages': '48', 'canal': 'BD_X18',
                          'message': '1', 'etat': 'three_failed_searches'})
        self.assertEqual((rows[chapter]['chapitre'], rows[chapter]['etat']), ('7', 'automatic'))
        self.assertEqual((rows[plain]['decision'], rows[plain]['nom_final'], rows[plain]['nom_actuel'],
                          rows[plain]['legende']), ('A VOIR', '', '\'-Lonely; "Title".cbz', "'=1+1"))
        self.assertEqual((rows[again]['decision'], rows[again]['nom_final']), ('A VOIR', ''))

        # Nothing applies before the operator decides. An existing list is never replaced.
        self.assertEqual(read_list(output)[1:], (4, []))
        with self.assertRaises(FileExistsError):
            export_names(catalog, ['BD_X18'], output)
        accepted = [{**row, 'decision': row['decision'] or 'OUI'} for row in rows.values()]
        with (self.folder / 'reviewed.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, list(accepted[0]), delimiter=';')
            writer.writeheader()
            writer.writerows(accepted)
        applied = approve_names(catalog, self.folder / 'reviewed.csv', 'review', apply_changes=True)
        self.assertEqual(applied['counts'], {'approved': 2})

    def test_a_bundle_member_is_counted_and_not_listed(self):
        state = empty()
        parent, member = add(state, 1, label='Quiet Bundle.zip'), key(2)
        asset = state['assets'].pop(parent)
        (parent_origin, received), = state['origins'].items()
        received['availability'] = 'bundle'
        child = digest({'parent_origin': parent_origin, 'member': 'Quiet Saga T02.cbz'})
        state['origins'][child] = {
            'source': received['source'], 'pid': None, 'fid': None, 'size': 1, 'availability': 'validated',
            'parent_origin': parent_origin, 'parent_sha256': parent, 'member': 'Quiet Saga T02.cbz',
            'member_sha256': member, 'sha256': member, 'path': f'bundle-inputs/{parent}/2.cbz'}
        state['assets'][member] = {**asset, 'sha256': member, 'origins': [child]}
        catalog = create_catalog(self, self.folder / 'state', state)
        report = export_names(catalog, ['BD_X18'], self.folder / 'review.csv')
        self.assertEqual((report['rows'], report['skipped']), (0, {'bundle_member': 1}))

    def test_uses_only_the_receipts_of_the_requested_sources(self):
        state = empty()
        asset = add(state, 1, label='Other Story T09.cbz', scope='Hentais_Scans_World')
        first = dict(state['assets'][asset])
        add(state, 2, label='Quiet Saga T03.cbz', digest=asset)
        state['assets'][asset]['origins'] += first['origins']
        catalog = create_catalog(self, self.folder / 'state', state)
        for scope, message, name in (('BD_X18', '2', 'Quiet Saga v03'), ('Hentais_Scans_World', '1', 'Other Story v09')):
            output = self.folder / f'{scope}.csv'
            export_names(catalog, [scope], output)
            row = self.rows(output)[asset]
            self.assertEqual((row['canal'], row['message'], Path(row['nom_final']).stem), (scope, message, name))
        export_names(catalog, ['BD_X18', 'Hentais_Scans_World'], self.folder / 'both.csv')
        self.assertEqual(self.rows(self.folder / 'both.csv')[asset]['motif'], 'doubtful_name')

    def test_refuses_another_source(self):
        catalog = create_catalog(self, self.folder / 'state', empty())
        with self.assertRaises(LibraryError):
            export_names(catalog, ['N_art_Comics'], self.folder / 'review.csv')

    def test_command_is_read_only(self):
        from library.cli import main

        state = empty()
        add(state, 1, label='Quiet Saga T03.cbz')
        catalog = create_catalog(self, self.folder / 'state', state)
        before, output = catalog.revision, self.folder / 'review.csv'
        with (patch('sys.argv', ['cli', '--state', str(catalog.directory), 'export-names', '--source', 'BD_X18',
                                 '--output', str(output)]), redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(main(), 0)
        self.assertEqual((json.loads(printed.getvalue())['rows'], catalog.revision), (1, before))


if __name__ == '__main__':
    unittest.main()

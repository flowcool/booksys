"""Operator series rules, with synthetic names only."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from library import content_screen, operator_names, series_blocks
from library.business_stages import BusinessStages
from library.primitives import LibraryError, empty
from library.stage_model import Task
from library.stage_runtime import StageRuntime
from library.telegram_paths import SCOPES
from library.telegram_pull import receipt_origin
from tests.postgres_fixture import create_catalog
from tests.test_content_screen import NoProviders
from tests.test_operator_names import add, reading_publisher

RULES = """schema: 1
rules:
  - id: rule-1
    sources: [BD_X18, BD_Adults]
    names: ["Área"]
  - id: rule-2
    sources: [BD_X18]
    patterns: ['^quiet saga( part \\d+)?$']
"""


def configure(test, folder: Path, text: str = RULES) -> Path:
    path = folder / 'blocks.yaml'
    path.write_text(text, encoding='utf-8')
    environment = patch.dict(os.environ, {series_blocks.SETTING: str(path)})
    environment.start()
    test.addCleanup(environment.stop)
    return path


class RuleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def origin(self, name, *, scope='BD_X18', caption=''):
        channel, topic = SCOPES[scope]
        return receipt_origin({
            'peer': channel, 'topic': topic, 'message': 1, 'path': f'{scope}/1_{name}', 'original_name': name,
            'size': 1, 'sha256': 'a' * 64, 'completion_proof': 'native', 'completion_ref': 'receipts/1.json',
            'caption': caption}, scope)[1]

    def test_titles_match_consecutive_words(self):
        path = configure(self, self.folder, 'schema: 1\nrules: [{id: t, titles: ["5 five", "femme objet", five]}]')
        rules = series_blocks.load(path)
        for label, expected in (('[Oh! Great] 5 ~FIVE~ [English]@BD_fr.cbz', 't'),
                                ('Pin-up 3 - Femme-objet - Aslan.cbz', 't'), ('fiveteen.cbz', '')):
            self.assertEqual(series_blocks.match(rules, {'o': self.origin(label)}), expected)
        path.write_text('schema: 1\nrules: [{id: t, titles: ["a-12"]}]')
        with self.assertRaises(LibraryError):
            series_blocks.load(path)

    def test_matches_exact_names_and_anchored_patterns(self):
        rules = series_blocks.load(configure(self, self.folder))
        for name, caption, expected in (
                ('AREA.cbz', '', 'rule-1'), ('Área T03.cbz', '', 'rule-1'), ('Area - Tome 3 - Night.pdf', '', 'rule-1'),
                ('area chapitre 12.cbz', '', 'rule-1'), ('Area - Intégrale.cbz', '', 'rule-1'),
                ('Area_T03@BD_X18.cbz', '', 'rule-1'), ('file.cbz', 'New\nArea - Tome 2', 'rule-1'),
                ('Quiet Saga Part 2 T01.cbz', '', 'rule-2'),
                ('Area@BD_X18.cbz', '', 'rule-1'), ('Area @Uploader.cbz', '', 'rule-1'),
                ('Area [@Uploader].cbz', '', 'rule-1'), ('file.cbz', 'Area - Tome 2 @bd_fr', 'rule-1'),
                ('Area@Home.cbz', '', ''), ('Area@Home T03.cbz', '', ''), ('Area@Home ch 3 @BD_X18.cbz', '', ''),
                ('Area @Home Again.cbz', '', ''), ('file.cbz', 'Area@Home', ''),
                ('Area[Arc] T03 extra.cbz', '', ''), ('Area [Arc] T03.cbz', '', ''), ('Area (Arc) - 03.cbz', '', ''),
                ('Area - Intégrale Nord - Intégrale.cbz', '', ''), ('Area - 3 Nord - 3.cbz', '', ''),
                ('Area - 03. Tome 3.cbz', '', 'rule-1'), ('𝗤𝘂𝗶𝗲𝘁 𝗦𝗮𝗴𝗮 T01.cbz', '', 'rule-2'),
                ('Area[Arc] ch 3.cbz', '', ''), ('Area T03 [Arc].cbz', '', 'rule-1'),
                ('Area 51.cbz', '', ''), ('Area_51.cbz', '', ''), ('Areas T03.cbz', '', ''),
                ('The Area T03.cbz', '', ''), ('Area Zero ch 2.cbz', '', ''), ('file.cbz', 'Not in this area', ''),
                ('Quiet Saga Part Two T01.cbz', '', '')):
            with self.subTest(name=name, caption=caption):
                self.assertEqual(series_blocks.match(rules, {'o': self.origin(name, caption=caption)}), expected)

    def test_a_rule_applies_only_to_its_sources(self):
        rules = series_blocks.load(configure(self, self.folder))
        for scope, expected in (('BD_Adults', 'rule-1'), ('Hentais_Scans_World', ''), ('N_art_Comics', '')):
            self.assertEqual(series_blocks.match(rules, {'o': self.origin('Area T03.cbz', scope=scope)}), expected)
        # A bundle member uses the source of its bundle, and its own name.
        parent = self.origin('Bundle.zip')
        for member, expected in (('Area/01.cbz', 'rule-1'), ('Other T01.cbz', '')):
            child = {'source': parent['source'], 'parent_origin': 'p', 'member': member}
            self.assertEqual(series_blocks.match(rules, {'p': parent, 'c': child}), expected)

    def test_refuses_a_malformed_file(self):
        rule = 'schema: 1\nrules:\n  - id: a\n    sources: [BD_X18]\n'
        for name, text in {
            'empty': '', 'not yaml': 'schema: [', 'schema': 'schema: 2\nrules: []', 'text schema': 'schema: true\nrules: []',
            'no rules': 'schema: 1', 'extra': 'schema: 1\nrules: []\nother: 1',
            'no name': rule, 'empty name': rule + '    names: ["--"]', 'number': rule + '    names: [300]',
            'one text': rule + '    names: Area', 'typing error': rule + '    name: [Area]',
            'repeated key': rule + '    names: [Area]\n    names: [Other]',
            'title scope': rule.replace('BD_X18', 'N_art_BD_FR') + '    titles: [Area]',
            'source': rule.replace('BD_X18', 'Unknown') + '    names: [Area]',
            'repeated ID': rule + '    names: [Area]\n' + rule[rule.index('  - id'):] + '    names: [Other]',
            'open pattern': rule + "    patterns: ['area']", 'empty pattern': rule + "    patterns: ['^.*$']",
            'bad pattern': rule + "    patterns: ['^(area$']", 'upper case': rule + "    patterns: ['^Area$']",
        }.items():
            path = configure(self, self.folder, text)
            with self.subTest(name), self.assertRaisesRegex(LibraryError, 'Invalid series block file'):
                series_blocks.load(path)

    def test_a_changed_file_applies_at_the_next_refresh_and_never_fails_open(self):
        path = configure(self, self.folder)
        origins = {'o': self.origin('Area T03.cbz')}
        state = {'assets': {'a': {'origins': ['o']}}, 'origins': origins}
        self.assertEqual(content_screen.operator_rule(state, 'a'), 'rule-1')
        path.write_text('schema: 1\nrules: [')
        self.assertEqual(content_screen.operator_rule(state, 'a'), 'rule-1')  # One step uses one version.
        for damage in (lambda: None, path.unlink):
            damage()
            with self.assertRaises(LibraryError):
                series_blocks.refresh()
            with self.assertRaises(LibraryError):
                content_screen.operator_rule(state, 'a')
        with patch.dict(os.environ, {series_blocks.SETTING: ''}):
            self.assertEqual(content_screen.operator_rule(state, 'a'), '')


@unittest.skipUnless(os.environ.get('BOOKSYS_TEST_PG_DSN_FILE'), 'isolated PostgreSQL required')
class SeriesBlockTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        environment = patch.dict(os.environ, {'BOOKSYS_WORK_STAGES': 'evidence,metadata,copies',
                                              'BOOKSYS_READING_ROOT': ''})
        environment.start()
        self.addCleanup(environment.stop)
        self.now = datetime.now(timezone.utc)

    def record(self, key):
        return self.catalog.backend().get('assets', key, media=False)

    def runtime(self, state):
        self.catalog = create_catalog(self, self.folder / 'state', state)
        providers = NoProviders()
        providers.events = []
        return StageRuntime(self.folder, self.folder / 'downloads', self.folder / 'collector',
                            providers=providers, client=None, browser=None, isolated=True)

    def test_an_existing_file_is_blocked_before_any_reading_or_provider(self):
        state = empty()
        key = add(state, 1, label='Area T03.cbz')
        other = add(state, 2, label='Area 51.cbz')
        double = add(state, 3, label='Area T04.cbz', disposition='exclude', disposition_reason='operator_duplicate')
        configure(self, self.folder)
        runtime = self.runtime(state)
        runtime.discover_business(now=self.now)
        with self.catalog.backend()._database.connection() as db:
            queued = set(db.execute('SELECT stage,item FROM work_items').fetchall())
        self.assertIn(('metadata', key), queued)
        self.assertNotIn(('evidence', key), queued)
        self.assertNotIn(double, {item for _, item in queued})
        current = self.catalog.working_set('identify', {'assets': [key]}, media=False)
        task, = BusinessStages.obligations(current, key, now=self.now)
        result = runtime.business.execute(
            Task(task.key, 'metadata', key, task.input_revision, task.method, None, self.now.isoformat()), now=self.now)
        self.catalog.backend().commit(result.prepared.change, expected_revision=result.prepared.revision,
                                      conflict=result.prepared.conflict)
        blocked = self.record(key)
        self.assertEqual((blocked['disposition'], blocked['disposition_reason'], blocked['operator_block']['rule']),
                         ('exclude', content_screen.REASON, 'rule-1'))
        self.assertEqual(set(blocked['operator_block']), {'rule', 'at'})
        self.assertTrue(content_screen.operator_blocked(blocked))
        self.assertFalse(content_screen.operator_blocked(self.record(other)))
        self.assertEqual(self.record(double)['disposition_reason'], 'operator_duplicate')
        current = self.catalog.working_set('identify', {'assets': [key]}, media=False)
        self.assertEqual(BusinessStages.obligations(current, key, now=self.now), [])

    def test_a_task_that_is_already_queued_also_applies_the_rule(self):
        from library.evidence_stage import execute
        from library.stage_model import METHODS, Obligation

        state = empty()
        key = add(state, 1, label='Area T03.cbz')
        configure(self, self.folder)
        runtime = self.runtime(state)
        for stage in ('evidence', 'metadata'):
            obligation = Obligation(stage, key, 'old', METHODS[stage])
            task = Task(obligation.key, stage, key, 'old', METHODS[stage], None, self.now.isoformat())
            with self.subTest(stage), patch('library.evidence_stage.read_asset', side_effect=AssertionError('reading')):
                result = (execute(self.catalog, self.folder, task, self.now) if stage == 'evidence'
                          else runtime.business.execute(task, now=self.now))
                self.assertEqual(result.prepared.change.upserts['assets'][key]['operator_block']['rule'], 'rule-1')

    def test_a_damaged_file_stops_the_stages_without_an_attempt(self):
        state = empty()
        key = add(state, 1, label='Area T03.cbz')
        path = configure(self, self.folder)
        runtime = self.runtime(state)
        runtime.discover_business(now=self.now)
        path.write_text('schema: 1')
        for stage in ('intake', 'evidence', 'metadata', 'copies'):
            self.assertEqual(runtime.queue_gate(stage, self.now), 'schema_invalid')
        runtime.actor('metadata').step(now=datetime.now(timezone.utc))
        with self.catalog.backend()._database.connection() as db:
            self.assertEqual(db.execute("SELECT attempts FROM work_items WHERE stage='metadata' AND item=%s",
                                        (key,)).fetchone()[0], 0)
        with self.assertRaisesRegex(LibraryError, 'Invalid series block file'):
            runtime.discover_business(now=self.now)
        self.assertEqual(self.record(key).get('disposition'), None)
        path.write_text(RULES)
        self.assertEqual(runtime.queue_gate('metadata', self.now), '')
        self.assertEqual(runtime.actor('metadata').step(now=datetime.now(timezone.utc)), 'done')
        self.assertTrue(content_screen.operator_blocked(self.record(key)))

    def test_a_new_rule_revisits_existing_files_once(self):
        state = empty()
        add(state, 1)
        runtime = self.runtime(state)
        without = runtime.business.discovery_fingerprint()
        path = configure(self, self.folder)
        first = runtime.business.discovery_fingerprint()
        path.write_text(RULES.replace('rule-1', 'rule-10'))
        series_blocks.refresh()
        self.assertEqual(len({without, first, runtime.business.discovery_fingerprint()}), 3)

    def test_a_file_saved_again_queues_the_files_that_another_release_acknowledged(self):
        state = empty()
        key = add(state, 1, label='Area T03.cbz')
        path = configure(self, self.folder)
        runtime = self.runtime(state)

        def queued():
            runtime.discover_business(now=self.now)
            with self.catalog.backend()._database.connection() as db:
                return db.execute("SELECT state,input_rev FROM work_items WHERE stage='metadata' AND item=%s", (key,)).fetchone()

        _, revision = queued()
        with self.catalog.backend()._database.connection(write=True) as db:
            db.execute("UPDATE work_items SET state='done' WHERE stage='metadata' AND item=%s", (key,))
        self.assertEqual(queued(), ('done', revision))
        stamp = path.stat()
        path.write_text(RULES)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))
        again = queued()
        self.assertEqual(again[0], 'ready')
        self.assertNotEqual(again[1], revision)

    def test_blocks_on_arrival_and_before_a_first_publication_but_not_a_published_file(self):
        from library.admission import AdmissionPublisher
        from library.intake import receive_external
        from library.operator_names import approve_names
        from library.reading_continuous import ReadingContinuous
        from tests.test_library_readers import image_bytes
        from tests.test_operator_names import approval, row

        archive, library = self.folder / 'archive', self.folder / 'library'
        for folder in (archive / 'BD_X18', self.folder / 'reception', self.folder / 'work'):
            folder.mkdir(parents=True, mode=0o755)

        def book(index, label):
            path = archive / 'BD_X18' / f'{index}_{label}'
            with zipfile.ZipFile(path, 'w') as target:
                target.comment = str(index).encode()
                target.writestr('001.png', image_bytes())
            return path

        state = empty()
        manifest = [{'name': '001.png', 'size': len(image_bytes()), 'sha256': hashlib.sha256(image_bytes()).hexdigest()}]
        assets = []
        for index in (1, 2, 4):
            path = book(index, f'Area T0{index}.cbz')
            assets.append(add(state, index, label=f'Area T0{index}.cbz', size=path.stat().st_size, assertions=[],
                              digest=hashlib.sha256(path.read_bytes()).hexdigest(), page_manifest=manifest))
        self.catalog = create_catalog(self, self.folder / 'state', state)
        publisher = reading_publisher(self, self.folder)
        approve_names(self.catalog, approval(self.folder, *(row(asset, series='Area', volume=str(index))
                                                            for index, asset in zip((1, 2, 4), assets))),
                      'review', apply_changes=True)
        cutoff = datetime.now(timezone.utc)
        with (patch('library.origins.ARCHIVE_ROOT', archive),
              patch('library.decode.WORK_ROOT', str(self.folder / 'work'))):
            admission = AdmissionPublisher(self.catalog, self.folder / 'reception', library, isolated=True)
            service = ReadingContinuous(self.catalog, library, publisher, cutoff)
            self.addCleanup(service.close)
            admission.publish_asset(assets[0])
            self.assertEqual(service.step(), 'done')
            admission.publish_asset(assets[1])

            path = configure(self, self.folder)
            report = operator_names.preview_series_blocks(self.catalog, path)['rules']['rule-1']
            self.assertEqual({name: [item['asset'] for item in value['files']] for name, value in report.items()},
                             {'published': [assets[0]], 'not_changed': [assets[1]], 'would_block': [assets[2]]})
            self.assertEqual(report['published']['files'][0]['path'], 'adult/Area/Area v01.cbz')

            published = self.record(assets[0])
            fresh = ReadingContinuous(self.catalog, library, publisher, cutoff)
            self.addCleanup(fresh.close)
            self.assertEqual(fresh.step(), 'done')
            self.assertEqual(self.record(assets[1])['operator_block']['rule'], 'rule-1')
            self.assertEqual([item['asset'] for item in publisher.records().values()], [assets[0]])
            current = self.catalog.working_set('identify', {'assets': [assets[0]]}, media=False)
            self.assertFalse(content_screen.blocked(current, assets[0]))
            self.assertEqual(self.record(assets[0]), published)

            # The final check applies a rule that starts after the selection.
            path.write_text('schema: 1\nrules: []')
            series_blocks.refresh()
            admission.publish_asset(assets[2])

            def activate(*_):
                path.write_text(RULES)
                series_blocks.refresh()
                return ('publish', '')

            with patch.object(fresh, 'check_scan_choice', side_effect=activate):
                self.assertEqual(fresh.step(), 'done')
            self.assertEqual(self.record(assets[2])['operator_block']['rule'], 'rule-1')
            self.assertEqual([item['asset'] for item in publisher.records().values()], [assets[0]])

            # The private copy of the published file goes back to the holding area. Its record stays.
            current = self.catalog.read()
            current['assets'][assets[0]]['work_result'] = {'status': 'review', 'work': {}}
            self.catalog.save(current, expected=current['revision'])
            admission.publish_asset(assets[0])
            held = self.record(assets[0])
            self.assertEqual(held['admission']['status'], 'holding')
            report = operator_names.preview_series_blocks(self.catalog, path)['rules']['rule-1']
            self.assertEqual([item['asset'] for item in report['published']['files']], [assets[0]])
            current = self.catalog.working_set('identify', {'assets': [assets[0]]}, media=False)
            self.assertFalse(content_screen.apply(current, assets[0]))
            self.assertEqual(current['assets'][assets[0]], held)
            discovered = self.catalog.backend().discovery_set(assets[0])
            self.assertEqual(content_screen.operator_rule(discovered, assets[0]), '')

            arrival = book(3, 'Area ch 3.cbz')
            digest = hashlib.sha256(arrival.read_bytes()).hexdigest()
            oid, origin = receipt_origin({
                'peer': SCOPES['BD_X18'][0], 'topic': None, 'message': 3, 'path': 'BD_X18/' + arrival.name,
                'original_name': 'Area ch 3.cbz', 'size': arrival.stat().st_size, 'sha256': digest,
                'completion_proof': 'native', 'completion_ref': 'receipts/3.json'}, 'BD_X18')
            current = self.catalog.read()
            current['origins'][oid] = origin
            self.catalog.save(current, expected=current['revision'])
            successors = []
            prepared = receive_external(self.catalog, oid, at=cutoff, successors=successors)
            self.assertEqual(prepared.change.upserts['assets'][digest]['operator_block']['rule'], 'rule-1')
            self.assertEqual(successors, [])
            path.write_text('schema: 1\nrules: [{id: title, titles: [Area]}]')
            series_blocks.refresh()
            prepared = receive_external(self.catalog, oid, at=cutoff, successors=successors)
        self.assertTrue(prepared.change.upserts['assets'][digest]['operator_block']['published'])
        self.assertEqual(successors, [])

    def test_preview_command_changes_nothing(self):
        from library.cli import main

        state = empty()
        block = {'rule': 'rule-1', 'at': '2026-12-01T00:00:00+00:00'}
        screened = {'disposition': 'exclude', 'disposition_reason': content_screen.REASON}
        waiting = add(state, 1, label='Area T01.cbz')
        done = add(state, 2, label='Area T02.cbz', operator_block=block, **screened)
        earlier = add(state, 3, label='Area T03.cbz', **screened)
        add(state, 4, label='Area 51.cbz')
        add(state, 5, label='Area T05.cbz', scope='Hentais_Scans_World')
        catalog = create_catalog(self, self.folder / 'state', state)
        reading_publisher(self, self.folder)
        path = self.folder / 'proposed.yaml'
        path.write_text(RULES)
        before = catalog.revision
        for text, status in ((RULES, 0), ('schema: 1', 2)):
            path.write_text(text)
            with (patch('sys.argv', ['cli', '--state', str(catalog.directory), 'preview-series-blocks', str(path)]),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(main(), status)
            if status == 0:
                report = json.loads(output.getvalue())['rules']
        self.assertEqual(catalog.revision, before)
        self.assertEqual(report['rule-2'], {})
        self.assertEqual({name: [item['asset'] for item in value['files']] for name, value in report['rule-1'].items()},
                         {'would_block': [waiting], 'already_blocked': [done], 'already_screened': [earlier]})
        self.assertEqual(report['rule-1']['would_block']['files'][0]['names'], 'Area T01')


if __name__ == '__main__':
    unittest.main()

"""Qualified filename shapes provide assertions, never a selected reference."""
import unittest

from library.names import parse_name


class NameTests(unittest.TestCase):
    def test_single_word_standalone_requires_file_and_capture_agreement(self):
        from library.asset_evidence import bind_evidence
        from library.work_identity import evaluate_work
        key = 'a' * 64
        asset = {'sha256': key, 'origins': ['o'], 'embedded': {'Series': 'Avila'},
                 'captured_hints': {'source': {'title': 'Avila (2026)'}}}
        state = {'assets': {key: asset}, 'origins': {'o': {
            'sha256': key, 'path': 'package/ZzAvila.cbz', 'source': 'source'}}}
        candidate = {'title': 'Avila'}
        self.assertEqual(evaluate_work(bind_evidence(state, key), [candidate])['status'], 'identified')
        asset['captured_hints']['source']['title'] = 'Another work'
        self.assertEqual(evaluate_work(bind_evidence(state, key), [candidate])['status'], 'review')

    def test_issue_annotations_do_not_become_part_of_the_series(self):
        self.assertEqual(parse_name('Train De Nuit (1992) #02 - Tome 2.cbz'),
                         {'series': 'Train De Nuit', 'number': '2'})
        self.assertEqual(parse_name('Girls bravo - 4. Tome 4'),
                         {'series': 'Girls bravo', 'number': '4'})
        self.assertEqual(parse_name('Girls bravo - 4. Tome 5'), {})
        self.assertEqual(parse_name('Horde Du Contrevent (La) (2017) Vol.2 #01 - Le Cosmos Est Mon Campement'), {})
        self.assertEqual(parse_name('Série Jaune (Elvifrance) (1983) #100 - Jeux de miroir'),
                         {'series': 'Série Jaune (Elvifrance)', 'number': '100', 'title': 'Jeux de miroir'})

    def test_psikopat_second_series_uses_the_final_issue_number(self) -> None:
        for label in ('ZzPsikopat - Serie 2 - 292.cbz', 'Psikopat - Série 2 - 292.cbz',
                      'Psikopat - Serie 2 - Tome 292.cbz'):
            with self.subTest(label=label):
                self.assertEqual(parse_name(label), {'series': 'Psikopat', 'number': '292'})

    def test_source_prefix_does_not_create_a_false_series_conflict(self):
        from library.asset_evidence import bind_evidence
        from library.work_identity import evaluate_work
        key = 'a' * 64
        state = {'assets': {key: {'sha256': key, 'origins': ['o'],
            'embedded': {'Series': 'Dépisteur (Le)', 'Number': '2', 'Title': 'Sous terre'}}},
            'origins': {'o': {'sha256': key, 'source': 'source',
                'path': 'zzdépisteur (le) - t02 - sous terre.cbz'}}}
        candidate = {'title': 'Sous terre', 'series': 'Depisteur', 'number': '2'}
        self.assertEqual(evaluate_work(bind_evidence(state, key), [candidate])['status'], 'identified')
        state['assets'][key]['embedded']['Number'] = '3'
        self.assertEqual(evaluate_work(bind_evidence(state, key), [candidate])['status'], 'review')
        self.assertEqual(parse_name('ZZ Top - T01.cbz')['series'], 'ZZ Top')

    def test_explicit_french_volume_and_title(self):
        self.assertEqual(parse_name('Les Geeks - T03 - Le peuple des geeks.cbz'),
                         {'series': 'Les Geeks', 'number': '3', 'title': 'Le peuple des geeks'})

    def test_unqualified_and_bundle_labels_abstain(self):
        for label in ('chapter.pdf', '000123.cbz', 'Les Geeks Intégrale 11 Tomes + 2 Best Of',
                      'Out There 5 page 01.jpg', 'random title.cbz', 'a' * 64 + '.pdf'):
            self.assertEqual(parse_name(label), {}, label)

    def test_numbered_album_without_subtitle(self):
        self.assertEqual(parse_name('Les Geeks - T03.pdf'), {'series': 'Les Geeks', 'number': '3'})

    def test_reception_separator_and_scan_annotations(self):
        for label, series, number in [('ZzRacaille Blues - 42.cbr', 'Racaille Blues', '42'),
                ('Les_Geeks_-_T03_-_Si__231_a_rate_formate__33__Collectif_Gang_Labourot.pdf', 'Les Geeks', '3'),
                ('Prince du Tennis_Tome 02@BD_Fr.cbr', 'Prince du Tennis', '2'),
                ('Chopperman T04.cbz', 'Chopperman', '4')]:
            fields = parse_name(label)
            self.assertEqual((fields.get('series'), fields.get('number')), (series, number), label)

    def test_integral_is_one_book_without_invented_number(self):
        self.assertEqual(parse_name('Le Grand Pouvoir du Chninkel - Intégrale.cbz'),
                         {'title': 'Le Grand Pouvoir du Chninkel', 'integral': True})

    def test_release_underscore_and_colon_labels(self):
        cases = [
            ('Neon.Genesis.Evangelion_Anima_01.cbz', 'Neon Genesis Evangelion Anima', '1'),
            ('Neon.Genesis.Evangelion.T06.FRENCH.RETAiL.COMiC.iNTERNAL.eBook-PRiNTER', 'Neon Genesis Evangelion', '6'),
            ('Griffe.Blanche.T01.L.oeuf.du.Dragon.Roi.2013.FRENCH.HYBRiD.COMiC.CBZ', 'Griffe Blanche', '1'),
            ('zzLe.Depisteur.T01.La.Tondue', 'Le Depisteur', '1'),
            ('Lou_Cale_The_Famous_01@BD_Fr', 'Lou Cale The Famous', '1'),
            ('Rising Stars 06@BD_Fr', 'Rising Stars', '6'),
            ('Love - Tome 01: Le Tigre - Federico Bertolucci, Frédéric Brrémaud', 'Love', '1'),
            ('Captain Tsubasa - Saison 1 T04: Anime comics - Captain Tsubasa', 'Captain Tsubasa - Saison 1', '4'),
            ('Lou_Cale_The_Famous_01.cbz', 'Lou Cale The Famous', '1'),
            ('Neon.Genesis.Evangelion.T06.truefrench', 'Neon Genesis Evangelion', '6'),
        ]
        for label, series, number in cases:
            with self.subTest(label=label):
                self.assertEqual(parse_name(label), {'series': series, 'number': number})
        for label in ('Catch 22', 'Fahrenheit.451.FRENCH', 'Wonder Woman - Historia',
                      'Series T01 T02', 'Series T01: T02', 'Series_2024_01'):
            with self.subTest(label=label):
                self.assertEqual(parse_name(label), {})

    def test_release_style_numbered_names(self):
        for label, series, number in [
                ('Leviathan_03.cbz', 'Leviathan', '3'),
                ('Out There 05_Cliffhanger Semic@BD_Fr.cbz', 'Out There', '5'),
                ('Sawako T07 (Karuho SHIINA) [eBook officiel FR][933].cbz', 'Sawako', '7'),
                ('Sounds of Life T01 (Amu) (2023) [Digital-1920u] [Manga FR] (PapriKa ).cbz', 'Sounds of Life', '1'),
                ('Hunter.X.Hunter.(T40).(TOGASHI).(2026).[Digital-1350].(Officiel).[CBZ].FR-NoFace.cbz',
                 'Hunter X Hunter', '40'),
                ('Anima Tome 02 Natsumi MUKAI SCAN.cbz', 'Anima', '2'),
                ('IRO - Tome 07 Three-18 Die Kisse Der Boeys@BD_fr.cbz', 'IRO', '7'),
                ('Dragonboule.Tome 01.cbz', 'Dragonboule', '1'),
                ('Les 7 Vies 03@BD.cbz', 'Les 7 Vies', '3')]:
            fields = parse_name(label)
            self.assertEqual((fields.get('series'), fields.get('number'), 'title' in fields),
                             (series, number, False), label)
        self.assertEqual(parse_name('Chambre 121 - L\'intégrale@BD_fr.cbz'),
                         {'title': 'Chambre 121', 'integral': True})

    def test_release_style_abstentions(self):
        for label in ('Une.fête.sans.fin.Robic.2026.fr.[CBZ]-beastieboy.cbz',
                      'Naruto T57-58 (2020) [FR].cbz', 'Naruto Tomes 1 a 3 [FR].cbz',
                      'Bleach Ch.0027 [FR].cbz', 'Bleach Chapitre 14.cbz',
                      'Series HS03 [FR].cbz', 'Pack Series 05.cbz', 'Series 05 + Series 06.cbz',
                      'Some Title [FR]@BD.cbz'):
            self.assertEqual(parse_name(label), {}, label)


class InnerQualifierTests(unittest.TestCase):
    def test_release_path_abstains_when_a_group_sits_inside_the_series(self) -> None:
        from library.names import parse_name
        self.assertEqual(parse_name('Rent a (Really Shy) Girlfriend T02 (Miyajima) (2023) [Digital-1920u] [Manga FR] ....cbz'), {})
        self.assertEqual(parse_name('Sawako T07 (Karuho SHIINA) [eBook officiel FR][933]'), {'series': 'Sawako', 'number': '7'})

import unittest

from library.primitives import LibraryError
from library.reading_names import ReadingName, path_key


class ReadingNameTests(unittest.TestCase):
    def test_comics_runs_have_different_folders_and_explicit_numbers(self):
        for year in (2011, 2016):
            with self.subTest(year=year):
                self.assertEqual(
                    ReadingName('Comics', 'Batman', year=year, issue='1').target(),
                    f'comics/Batman ({year})/Batman ({year}) #001.cbz',
                )

    def test_manga_volume_and_chapter_and_bd_tome(self):
        self.assertEqual(
            ReadingName('Manga', 'Série', volume='1', chapter='9').target(),
            'manga/Série/Série v01 c009.cbz',
        )
        self.assertEqual(
            ReadingName('BD', 'La nef des fous', title='Turbulences', volume='3').target(),
            'bd/La nef des fous/La nef des fous v03 - Turbulences.cbz',
        )

    def test_adult_chapters_have_a_separate_root(self):
        for family in ('BD_X18', 'BD', 'Manga', 'Comics'):
            with self.subTest(family=family):
                self.assertEqual(ReadingName(family, 'S', chapter='1', adult=True).target(),
                                 'hentai/S/S c001.cbz')
        self.assertEqual(ReadingName('BD_X18', 'S', chapter='1').target(), 'hentai/S/S c001.cbz')
        self.assertEqual(ReadingName('BD_X18', 'S', volume='1').target(), 'adult/S/S v01.cbz')
        self.assertEqual(ReadingName('BD_X18', title='S', kind='one-shot').target(),
                         'adult/_oneshots/S.cbz')

    def test_periodical_integral_and_one_shot(self):
        self.assertEqual(
            ReadingName('Periodical', 'Circuit Cellar', issue='9', month='1989-10', kind='periodical').target(),
            'periodicals/Circuit Cellar/Circuit Cellar #009 1989-10.cbz',
        )
        self.assertEqual(ReadingName('BD', 'Série', kind='integral').target(),
                         'bd/Série/Série Intégrale.cbz')
        self.assertEqual(ReadingName('BD', title='Album seul', kind='one-shot').target(),
                         'bd/_oneshots/Album seul.cbz')

    def test_rejects_incomplete_identifiers_and_multiple_kinds(self):
        for name in (
            ReadingName('BD', 'Série'),
            ReadingName('BD', '_OneShots', volume='1'),
            ReadingName('Manga', 'Série', chapter='2', issue='2'),
            ReadingName('Comics', 'Batman', issue='1', year='2011'),
            ReadingName('BD', 'Série', title='Standalone', kind='one-shot'),
        ):
            with self.subTest(name=name), self.assertRaises(LibraryError):
                name.target()
        self.assertEqual(path_key('bd/e\u0301/T.cbz'), path_key('BD/É/t.CBZ'))

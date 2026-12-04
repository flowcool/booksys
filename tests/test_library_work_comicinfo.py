"""Work-level exports preserve source annotations without an edition claim."""
import base64
import unittest
from xml.etree import ElementTree as ET
from library.xmlmetadata import work_comicinfo

class WorkComicInfoTests(unittest.TestCase):
    def test_qualified_french_contributors_export_roles(self):
        root = ET.fromstring(work_comicinfo({}, {'title': 'Known', 'contributors': [
            {'name': 'A', 'role': 'Scénario'}, {'name': 'B', 'role': 'Dessin'},
            {'name': 'C', 'role': 'Couleurs'}]}))
        self.assertEqual(root.findtext('Writer'), 'A')
        self.assertEqual(root.findtext('Penciller'), 'B')
        self.assertEqual(root.findtext('Colorist'), 'C')

    def test_preserves_annotations_and_maps_work_without_fabricating_age(self):
        source = b'<ComicInfo><Title>Old</Title><Notes>Manual note</Notes><Writer>Old writer</Writer><Pages><Page Image="0" Bookmark="Keep" /></Pages><PrivateUnknown>central only</PrivateUnknown></ComicInfo>'
        asset = {'source_comicinfo_base64': base64.b64encode(source).decode(), 'pages': 2,
                 'overrides': {'summary': 'Manual summary'}}
        data = work_comicinfo(asset, {'title': 'New title', 'adult': True, 'genres': ['Aventure'], 'summary': 'Reference'})
        root = ET.fromstring(data)
        self.assertEqual(root.findtext('Notes'), 'Manual note')
        self.assertEqual(root.findtext('Summary'), 'Manual summary')
        self.assertEqual(root.findtext('Title'), 'New title')
        self.assertEqual(root.find('Pages/Page').get('Bookmark'), 'Keep')
        self.assertIsNone(root.find('AgeRating'))
        self.assertIsNone(root.find('PrivateUnknown'))
        self.assertEqual(base64.b64decode(asset['source_comicinfo_base64']), source)


    def test_external_entities_are_rejected(self):
        from library.catalog import LibraryError
        asset = {'source_comicinfo_base64': base64.b64encode(b'<!DOCTYPE x [<!ENTITY x SYSTEM "file:///etc/passwd">]><ComicInfo/>').decode()}
        with self.assertRaises(LibraryError):
            work_comicinfo(asset, {'title': 'Known'})



    def test_partial_date_does_not_invent_day_and_roles_follow_schema_order(self):
        root = ET.fromstring(work_comicinfo({}, {'title': 'Known', 'date': '2020-03',
            'contributors': {'writer': ['A', 'B'], 'penciller': ['C']}}))
        self.assertEqual(root.findtext('Year'), '2020')
        self.assertEqual(root.findtext('Month'), '3')
        self.assertIsNone(root.find('Day'))
        self.assertEqual(root.findtext('Writer'), 'A, B')
        self.assertEqual(root.findtext('Penciller'), 'C')

    def test_inherited_volume_is_omitted_but_number_and_raw_source_remain(self):
        source = b'<ComicInfo><Series>Series</Series><Number>2</Number><Volume>2008</Volume></ComicInfo>'
        asset = {'source_comicinfo_base64': base64.b64encode(source).decode()}
        data = work_comicinfo(asset, {'series': 'Series', 'number': '2'})
        root = ET.fromstring(data)
        self.assertEqual(root.findtext('Series'), 'Series')
        self.assertEqual(root.findtext('Number'), '2')
        self.assertIsNone(root.find('Volume'))
        self.assertEqual(base64.b64decode(asset['source_comicinfo_base64']), source)

    def test_series_only_uses_proven_manga_direction_without_importing_unconfirmed_fields(self):
        from library.admission import projection, publication_comicinfo

        key = 'a' * 64
        source = b'<ComicInfo><Title>Unconfirmed title</Title><Volume>5</Volume><Manga>YesAndRightToLeft</Manga><Notes>Raw annotation</Notes></ComicInfo>'
        original = {'work_result': {'status': 'series_identified',
                                    'work': {'family': 'Manga', 'series': 'Series', 'number': 5}}}

        def export(asset):
            desired = projection({'assets': {key: asset}}, key)
            return desired['signature'], ET.fromstring(publication_comicinfo(asset, desired, key))

        baseline, unknown = export(original)
        self.assertIsNone(unknown.find('Manga'))
        asset = {**original, 'source_comicinfo_base64': base64.b64encode(source).decode()}
        revised, right_to_left = export(asset)
        self.assertNotEqual(baseline, revised)
        self.assertEqual(right_to_left.findtext('Manga'), 'YesAndRightToLeft')
        self.assertEqual(right_to_left.findtext('Number'), '5')
        self.assertIsNone(right_to_left.find('Title'))
        self.assertIsNone(right_to_left.find('Notes'))
        self.assertIsNone(right_to_left.find('Volume'))

        _, left_to_right = export({**asset, 'overrides': {'manga': 'Yes'}})
        self.assertEqual(left_to_right.findtext('Manga'), 'Yes')
        _, held = export({**asset, 'work_result': {
            **asset['work_result'], 'field_conflicts': {'manga': ['disagreement']}}})
        self.assertIsNone(held.find('Manga'))

    def test_only_changed_publication_inputs_refresh_copy_signatures(self):
        from library.admission import projection

        key = 'b' * 64
        work = {'family': 'BD', 'series': 'Series', 'number': 4, 'title': 'Title'}

        def signature(status, source=None):
            asset = {'work_result': {'status': status, 'work': work}}
            if source:
                asset['source_comicinfo_base64'] = base64.b64encode(source).decode()
            return projection({'assets': {key: asset}}, key)['signature']

        neutral = b'<ComicInfo><Notes>Manual notes</Notes></ComicInfo>'
        volume = b'<ComicInfo><Volume>0</Volume></ComicInfo>'
        count = b'<ComicInfo><Series>Series</Series><Count>12</Count></ComicInfo>'
        unrelated_count = b'<ComicInfo><Series>Different</Series><Count>12</Count></ComicInfo>'
        self.assertEqual(signature('identified'), signature('identified', neutral))
        self.assertNotEqual(signature('identified'), signature('identified', volume))
        self.assertEqual(signature('series_identified'), signature('series_identified', volume))
        self.assertEqual(signature('identified'), signature('identified', count))
        self.assertNotEqual(signature('identified'), signature('identified', unrelated_count))
        self.assertNotEqual(signature('series_identified'), signature('series_identified', count))
        self.assertEqual(signature('series_identified'), signature('series_identified', unrelated_count))

    def test_gtin_requires_a_schema_version_change_even_when_isbn_is_valid(self):
        from library.primitives import LibraryError
        from library.xmlmetadata import validate_xml

        with self.assertRaisesRegex(LibraryError, 'pinned 2.0 schema'):
            validate_xml(b'<ComicInfo><GTIN>9780306406157</GTIN></ComicInfo>')
        self.assertIsNone(ET.fromstring(work_comicinfo({}, {
            'title': 'Known', 'isbn': '9780306406157'})).find('GTIN'))

    def test_age_rating_accepts_exact_source_category_and_keeps_raw(self):
        for value, expected in (('Mature 17+', 'Mature 17+'), ('18+', None), ('mature 17+', None)):
            with self.subTest(value=value):
                source = f'<ComicInfo><AgeRating>{value}</AgeRating></ComicInfo>'.encode()
                asset = {'source_comicinfo_base64': base64.b64encode(source).decode()}
                root = ET.fromstring(work_comicinfo(asset, {'adult': True, 'recommended_age': 18}))
                self.assertEqual(root.findtext('AgeRating'), expected)
                self.assertEqual(base64.b64decode(asset['source_comicinfo_base64']), source)

    def test_series_only_age_rating_uses_source_category_without_adult_inference(self):
        from library.admission import projection, publication_comicinfo

        key = 'c' * 64
        work = {'family': 'BD', 'series': 'Series', 'adult': True, 'recommended_age': 18}
        asset = {'work_result': {'status': 'series_identified', 'work': work}}

        def category():
            desired = projection({'assets': {key: asset}}, key)
            return ET.fromstring(publication_comicinfo(asset, desired, key)).findtext('AgeRating')

        self.assertIsNone(category())
        asset['source_comicinfo_base64'] = base64.b64encode(
            b'<ComicInfo><AgeRating>Adults Only 18+</AgeRating></ComicInfo>').decode()
        self.assertEqual(category(), 'Adults Only 18+')

    def test_count_requires_positive_original_total_for_the_accepted_series(self):
        from library.admission import projection, publication_comicinfo

        key = 'd' * 64
        work = {'family': 'BD', 'series': 'The Series', 'number': 2, 'count': 8}
        for status in ('identified', 'series_identified'):
            for series, count, expected in (('The Series', '12', '12'),
                                            ('The Series', '-1', None),
                                            ('The Series', '0', None),
                                            ('A Different Series', '12', None),
                                            ('', '12', None),
                                            ('The Series', '', None)):
                with self.subTest(status=status, series=series, count=count):
                    source = f'<ComicInfo><Series>{series}</Series><Count>{count}</Count></ComicInfo>'.encode()
                    asset = {'work_result': {'status': status, 'work': work},
                             'source_comicinfo_base64': base64.b64encode(source).decode()}
                    desired = projection({'assets': {key: asset}}, key)
                    xml = ET.fromstring(publication_comicinfo(asset, desired, key))
                    self.assertEqual(xml.findtext('Count'), expected)
                    self.assertEqual(xml.findtext('Number'), '2')
                    self.assertEqual(base64.b64decode(asset['source_comicinfo_base64']), source)

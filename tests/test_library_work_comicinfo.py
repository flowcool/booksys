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

    def test_unknown_genres_keep_the_source_genre(self):
        source = b'<ComicInfo><Genre>Source genre</Genre></ComicInfo>'
        asset = {'source_comicinfo_base64': base64.b64encode(source).decode()}
        for fields, overrides, expected in (
            ({}, {}, 'Source genre'),
            ({'genres': []}, {}, 'Source genre'),
            ({'genres': None}, {}, 'Source genre'),
            ({'genres': ['Adventure', 'Mystery']}, {}, 'Adventure, Mystery'),
            ({'genres': []}, {'genres': []}, None),
            ({'genres': []}, {'genres': ['Override']}, 'Override'),
            ({'genres': [], 'field_conflicts': {'genres': ['disagreement']}}, {}, None),
        ):
            with self.subTest(fields=fields, overrides=overrides):
                root = ET.fromstring(work_comicinfo({**asset, 'overrides': overrides}, fields))
                self.assertEqual(root.findtext('Genre'), expected)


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

    def test_gtin_selects_pinned_draft_and_requires_a_canonical_isbn(self):
        from library.primitives import LibraryError
        from library.xmlmetadata import validate_xml

        self.assertEqual(validate_xml(b'<ComicInfo/>').stem, 'ComicInfo-2.0')
        self.assertEqual(validate_xml(b'<ComicInfo><GTIN>9780306406157</GTIN></ComicInfo>').stem,
                         'ComicInfo-2.1-draft')
        with self.assertRaisesRegex(LibraryError, 'canonical checksum-valid'):
            validate_xml(b'<ComicInfo><GTIN>9780306406158</GTIN></ComicInfo>')
        with self.assertRaisesRegex(LibraryError, 'pinned ComicInfo-2.1-draft schema'):
            validate_xml(b'<ComicInfo><GTIN>9780306406157</GTIN><Unknown/></ComicInfo>')
        self.assertIsNone(ET.fromstring(work_comicinfo({}, {
            'title': 'Known', 'isbn': '9780306406157'})).find('GTIN'))

    def test_edition_bound_gtin_updates_only_a_compatible_verified_copy(self):
        from library.admission import projection, publication_comicinfo
        from library.series_evidence import METHOD

        key, isbn = 'e' * 64, '9780306406157'
        work = {'family': 'BD', 'series': 'Series', 'number': 2, 'isbn': '0-306-40615-2'}
        work_result = {'status': 'identified', 'work': work}
        asset = {'sha256': key, 'work_result': work_result, 'embedded': {'ISBN': isbn}}
        barcode = {'asset_sha256': key, 'codes': [{'ean': isbn}]}

        def export(data):
            desired = projection({'assets': {key: data}}, key)
            return desired['signature'], ET.fromstring(publication_comicinfo(data, desired, key))

        original_signature, baseline = export(asset)
        self.assertIsNone(baseline.find('GTIN'))
        signature, qualified = export({**asset, 'barcode': barcode})
        self.assertEqual(qualified.findtext('GTIN'), isbn)
        self.assertNotEqual(signature, original_signature)
        for data in ({**asset, 'barcode': {**barcode, 'asset_sha256': 'wrong'}},
                     {**asset, 'barcode': barcode, 'embedded': {'ISBN': '9783440077894'}},
                     {**asset, 'barcode': barcode, 'work_result': {**work_result,
                         'field_conflicts': {'isbn': ['other edition']}}}):
            self.assertIsNone(export(data)[1].find('GTIN'))

        series_receipt = {**work_result, 'status': 'series_identified',
                          'series_proof': {'method': METHOD, 'checks': ['C'], 'edition_isbns': [isbn]}}
        self.assertEqual(export({**asset, 'barcode': barcode, 'work_result': series_receipt})[1].findtext('GTIN'), isbn)
        self.assertIsNone(export({**asset, 'barcode': barcode,
                                  'work_result': {**series_receipt, 'series_proof': {}}})[1].find('GTIN'))

        rating = base64.b64encode(b'<ComicInfo><CommunityRating>4.25</CommunityRating></ComicInfo>').decode()
        held_signature, held = export({**asset, 'barcode': barcode, 'source_comicinfo_base64': rating})
        self.assertIsNone(held.find('GTIN'))
        self.assertEqual(held.findtext('CommunityRating'), '4.25')
        self.assertEqual(held_signature, original_signature)

    def test_competing_or_attributed_categories_have_no_proof_in_either_export(self):
        from library.admission import projection, publication_comicinfo

        key = 'f' * 64
        work = {'family': 'Manga', 'series': 'Series', 'number': 2}
        source = b'<ComicInfo><Manga>YesAndRightToLeft</Manga><Manga>Yes</Manga><AgeRating attr="x">Teen</AgeRating></ComicInfo>'
        for status in ('identified', 'series_identified'):
            asset = {'work_result': {'status': status, 'work': work}}
            clean = projection({'assets': {key: asset}}, key)
            asset['source_comicinfo_base64'] = base64.b64encode(source).decode()
            desired = projection({'assets': {key: asset}}, key)
            root = ET.fromstring(publication_comicinfo(asset, desired, key))
            self.assertIsNone(root.find('Manga'))
            self.assertIsNone(root.find('AgeRating'))
            self.assertEqual(clean['signature'] == desired['signature'], status == 'series_identified')
            self.assertEqual(base64.b64decode(asset['source_comicinfo_base64']), source)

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

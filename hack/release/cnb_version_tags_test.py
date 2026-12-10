import importlib.util
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    'cnb_version_tags', Path(__file__).with_name('cnb_version_tags.py'))
versions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(versions)


# capability_id: rainbond.release.cnb-version-tag-ordering
class VersionTagTests(unittest.TestCase):
    def test_numeric_tags_normalize_without_lexicographic_comparison(self):
        for tag, expected in [('0', (0, 0, 0)), ('1', (1, 0, 0)),
                              ('v2', (2, 0, 0)), ('1.10', (1, 10, 0)),
                              ('v1.10.12', (1, 10, 12)), ('0.0.0', (0, 0, 0))]:
            with self.subTest(tag=tag):
                self.assertEqual(versions.parse_tag(tag), expected)

    def test_formal_versions_sort_by_each_numeric_component(self):
        tags = ['9', '1.10.0', '10', '1.9.99', '2', '1.10.12',
                '1.10.2', 'v1.10.1', 'v0.10.0']
        self.assertEqual(versions.ordered_versions(tags), [
            ('10',), ('9',), ('2',), ('1.10.12',), ('1.10.2',),
            ('v1.10.1',), ('1.10.0',), ('1.9.99',), ('v0.10.0',)])

    def test_same_version_aliases_are_grouped_for_content_verification(self):
        self.assertEqual(versions.ordered_versions([
            'v2.0.0', '1.2.3', '1', 'v1.2.3', '1.0', 'v1',
            '2', '1.0.0', 'v2.0']), [
                ('2', 'v2.0', 'v2.0.0'),
                ('1.2.3', 'v1.2.3'),
                ('1', '1.0', '1.0.0', 'v1')])

    def test_duplicate_tags_do_not_create_duplicate_aliases(self):
        self.assertEqual(versions.ordered_versions(
            ['v1.2.3', 'v1.2.3', '1.2.3', '1.2.3']),
            [('1.2.3', 'v1.2.3')])

    def test_nonformal_tags_are_excluded_instead_of_fallback_candidates(self):
        invalid = [
            '', 'latest', 'dev', 'dev-1.2.3', 'snapshot', 'main',
            '1.2.3-amd64', '1.2.3-arm64', 'v1.2.3-linux-amd64',
            '1.2.3-rc.1', '1.2.3-beta', '1.2.3+build.7',
            'v1.2.3-release', '1.2.3-rainbond.1', 'V1.2.3',
            '01', '01.2.3', '1.02.3', '1.2.03', 'v01.0',
            ' 1.2.3', '1.2.3 ', '1.2.3\n', 'v', 'v.1',
            '1.', '.1', '1..2', '1.2.3.4', '-1', '+1',
            '١.٢.٣', '１.２.３', '1_2_3', 'sha256:123',
        ]
        for tag in invalid:
            with self.subTest(tag=repr(tag)):
                self.assertIsNone(versions.parse_tag(tag))
        self.assertEqual(versions.ordered_versions(invalid + ['1.2.3']),
                         [('1.2.3',)])

    def test_tag_length_is_bounded_before_integer_conversion(self):
        self.assertEqual(versions.parse_tag('9' * 128),
                         (int('9' * 128), 0, 0))
        self.assertIsNone(versions.parse_tag('9' * 129))
        self.assertIsNone(versions.parse_tag('v' + '9' * 128))

    def test_parse_rejects_non_string_values(self):
        for value in [None, True, 123, b'1.2.3', ['1.2.3'], {'tag': '1.2.3'}]:
            with self.subTest(value=value):
                self.assertIsNone(versions.parse_tag(value))

    def test_input_order_never_changes_grouping_or_version_order(self):
        tags = ['v1.2.3', '1.2.3', 'v10', '10.0.0', '9', 'latest']
        expected = [('10.0.0', 'v10'), ('9',), ('1.2.3', 'v1.2.3')]
        self.assertEqual(versions.ordered_versions(tags), expected)
        self.assertEqual(versions.ordered_versions(reversed(tags)), expected)

    def test_empty_or_all_nonformal_inventory_has_no_selection(self):
        self.assertEqual(versions.ordered_versions([]), [])
        self.assertEqual(versions.ordered_versions(['latest', 'dev-1']), [])

    def test_bounded_iterators_are_consumed_without_requiring_a_list(self):
        self.assertEqual(versions.ordered_versions(
            tag for tag in ['1.2', '2', 'v1.2.0']),
            [('2',), ('1.2', 'v1.2.0')])

    def test_total_inventory_bound_includes_duplicate_and_nonformal_rows(self):
        self.assertEqual(versions.ordered_versions(['1'] * 4096), [('1',)])
        for tag in ['1', 'latest']:
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                versions.ordered_versions(tag for _ in range(4097))

    def test_invalid_inventory_or_row_types_are_rejected(self):
        for tags in [None, '1.2.3', b'1.2.3', {'1.2.3': True}, 123,
                     ['1.2.3', None], ['1.2.3', b'2']]:
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                versions.ordered_versions(tags)


if __name__ == '__main__':
    unittest.main()

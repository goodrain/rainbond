import copy
import importlib.util
import json
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    'cnb_standard_pair', Path(__file__).with_name('cnb_standard_pair.py'))
pair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pair)

LABEL = 'io.buildpacks.builder.metadata'
DIGEST = 'sha256:' + 'a' * 64


def config(metadata):
    value = metadata if isinstance(metadata, str) else json.dumps(metadata)
    return {'config': {'Labels': {LABEL: value}}}


# capability_id: rainbond.release.cnb-standard-run-pair
class StandardRunPairTests(unittest.TestCase):
    def test_modern_default_is_the_first_image_not_a_sorted_or_latest_run(self):
        document = {'images': [
            {'image': 'registry.example.com/run:1.9',
             'mirrors': ['mirror.example.com/run:99']},
            {'image': 'registry.example.com/run:1.10'}]}
        self.assertEqual(pair.run_reference(config(document)),
                         'registry.example.com/run:1.9')

    def test_standard_familiar_tag_reference_is_preserved(self):
        for value in ['paketobuildpacks/run-noble:0.0.1', 'ubuntu:24.04',
                      'localhost/run:1', 'localhost:5000/run:1',
                      'registry:5000/team/run:1',
                      '[2001:db8::1]:5000/team/run:1']:
            with self.subTest(reference=value):
                self.assertEqual(pair.run_reference(config(
                    {'images': [{'image': value}]})), value)

    def test_complete_digest_references_preserve_the_original_tag_and_spelling(self):
        for value in ['registry.example.com/team/run@' + DIGEST,
                      'registry.example.com:443/team/run:v1.0@' + DIGEST,
                      'paketobuildpacks/run-noble:0.0.1@' + DIGEST]:
            with self.subTest(reference=value):
                self.assertEqual(pair.run_reference(config(
                    {'images': [{'image': value}]})), value)

    def test_legacy_stack_run_image_is_used_only_when_modern_images_are_absent(self):
        legacy = {'stack': {'runImage': {'image': 'repo.example/run:1',
                                        'mirrors': ['mirror.example/run:9']}}}
        self.assertEqual(pair.run_reference(config(legacy)), 'repo.example/run:1')
        legacy['images'] = [{'image': 'repo.example/run:2'}]
        self.assertEqual(pair.run_reference(config(legacy)), 'repo.example/run:2')

    def test_present_but_invalid_modern_images_cannot_fall_back_to_legacy(self):
        for value in [None, False, {}, [], 'repo.example/run:1',
                      [None], [{}], [{'image': ''}],
                      [{'image': 'bad'}, {'image': 'repo.example/run:2'}]]:
            document = {'images': value,
                        'stack': {'runImage': {'image': 'repo.example/run:1'}}}
            with self.subTest(images=value), self.assertRaises(ValueError):
                pair.run_reference(config(document))

    def test_nonstandard_run_images_and_mirrors_are_not_pair_sources(self):
        for document in [
            {'runImages': [{'image': 'repo.example/run:1'}]},
            {'runImage': {'image': 'repo.example/run:1'}},
            {'images': [{'mirrors': ['repo.example/run:1']}]},
            {'stack': {'runImage': {'mirrors': ['repo.example/run:1']}}},
        ]:
            with self.subTest(metadata=document), self.assertRaises(ValueError):
                pair.run_reference(config(document))

    def test_metadata_must_be_an_original_nonempty_label_string(self):
        for value in [None, {}, [], 1, True, '', ' ', 'null', '[]', '1', 'true']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                pair.run_reference({'config': {'Labels': {LABEL: value}}})
        for value in [None, [], {}, {'config': None}, {'config': []},
                      {'config': {}}, {'config': {'Labels': None}},
                      {'config': {'Labels': []}}]:
            with self.subTest(config=value), self.assertRaises(ValueError):
                pair.run_reference(value)

    def test_wrong_config_label_cannot_substitute_for_standard_metadata(self):
        value = config({'images': [{'image': 'repo.example/run:1'}]})
        value['config']['Labels']['io.rainbond.cnb.capabilities'] = value['config']['Labels'].pop(LABEL)
        with self.assertRaises(ValueError):
            pair.run_reference(value)

    def test_duplicate_json_keys_are_rejected_at_all_depths(self):
        for value in [
            '{"images":[{"image":"repo.example/run:1"}],"images":[{"image":"repo.example/run:2"}]}',
            '{"images":[{"image":"repo.example/run:1","image":"repo.example/run:2"}]}',
            '{"images":[{"image":"repo.example/run:1"}],"other":{"key":1,"key":2}}',
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                pair.run_reference(config(value))

    def test_malformed_nonfinite_and_excessively_nested_json_are_rejected(self):
        for value in ['{', '{"images":',
                      '{"images":[{"image":"repo.example/run:1"}],"unused":NaN}',
                      '{"images":[{"image":"repo.example/run:1"}],"unused":Infinity}',
                      '{"images":[{"image":"repo.example/run:1"}],"unused":-Infinity}',
                      '[' * 1200 + '0' + ']' * 1200]:
            with self.subTest(value=value[:100]), self.assertRaises(ValueError):
                pair.run_reference(config(value))

    def test_label_bound_is_measured_as_utf8_bytes_not_python_characters(self):
        base = json.dumps({'images': [{'image': 'repo.example/run:1'}]},
                          separators=(',', ':'))
        self.assertEqual(pair.run_reference(config(base + ' ' * (65536-len(base)))),
                         'repo.example/run:1')
        for value in [base + ' ' * (65537-len(base)),
                      '{"images":[{"image":"repo.example/run:1"}],"x":"' + '\u00e9' * 32768 + '"}',
                      '{"images":[{"image":"repo.example/run:1"}],"x":"\ud800"}']:
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                pair.run_reference(config(value))

    def test_reference_requires_a_tag_or_a_valid_sha256_digest(self):
        for value in ['repo.example/run', 'run', 'repo.example/run:',
                      'repo.example/run@sha256:' + 'a' * 63,
                      'repo.example/run@sha256:' + 'A' * 64,
                      'repo.example/run@sha512:' + 'a' * 128,
                      'repo.example/run@', 'repo.example/run:1@@' + DIGEST,
                      'repo.example/run:1@invalid']:
            with self.subTest(reference=value), self.assertRaises(ValueError):
                pair.run_reference(config({'images': [{'image': value}]}))

    def test_unsafe_reference_syntax_is_rejected_without_side_effects(self):
        invalid = [
            'https://repo.example/run:1', 'user:pass@repo.example/run:1',
            'repo.example/run:1?x=1', 'repo.example/run:1#x',
            'repo.example/run:1;id', 'repo.example/run:$(id)',
            'repo.example/run:`id`', 'repo.example/run:1\n',
            'repo.example/run:1\x00', 'repo.example/run:1\t',
            'repo.example/run:1 ', ' repo.example/run:1',
            'repo.example/../run:1', 'repo.example/./run:1',
            'repo.example//run:1', 'repo.example/Run:1',
            'repo.example\\run:1', '/run:1', 'run/:1',
            'repo.example:0/run:1', 'repo.example:65536/run:1',
            'repo.example:bad/run:1', 'repo..example/run:1',
            '-repo.example/run:1', 'repo.example-/run:1',
            '[not-ipv6]:5000/run:1', '[2001:db8::1]extra/run:1',
            '[fe80::1%eth0]:5000/run:1',
            '[2001:db8::1]:0/run:1', '[2001:db8::1]:65536/run:1',
        ]
        for value in invalid:
            with self.subTest(reference=value), self.assertRaises(ValueError):
                pair.run_reference(config({'images': [{'image': value}]}))

    def test_reference_and_repository_component_bounds_are_enforced(self):
        for value in ['repo.example/' + 'a' * 256 + ':1',
                      'repo.example/run:' + 'a' * 129,
                      'repo.example/' + 'a/' * 510 + 'run:1']:
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                pair.run_reference(config({'images': [{'image': value}]}))

    def test_input_and_capability_labels_are_not_modified(self):
        value = config({'images': [{'image': 'repo.example/run:1'}]})
        value['config']['Labels']['io.rainbond.cnb.capabilities'] = 'unchanged'
        before = copy.deepcopy(value)
        self.assertEqual(pair.run_reference(value), 'repo.example/run:1')
        self.assertEqual(value, before)

    def test_each_native_config_keeps_its_own_standard_pair(self):
        for arch, image in [('amd64', 'repo.example/run:1'),
                            ('arm64', 'repo.example/run:2')]:
            value = config({'images': [{'image': image}]})
            value['architecture'] = arch
            self.assertEqual(pair.run_reference(value), image)


if __name__ == '__main__':
    unittest.main()

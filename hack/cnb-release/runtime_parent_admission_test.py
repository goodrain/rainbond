"""Exact reviewed parent data never admits an unreviewed image or file change."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import runtime_generation as generation
import runtime_roles as roles


# capability_id: rainbond.release.reviewed-parent-source
class ReviewedParentTests(unittest.TestCase):
    def fixture(self):
        before = {'known': {'type': 'file', 'sha256': 'a' * 64}}
        after = {'known': {'type': 'file', 'sha256': 'b' * 64}}
        data = {'schema_version': 1, 'kind': 'reviewed-paketo-java-parent-source-update',
                'baseline_image': 'official:old@sha256:' + 'a' * 64,
                'current_image': 'official:new@sha256:' + 'b' * 64,
                'native_rebuild_and_strict_scan_required': True,
                'actual_native_pass_claimed': False,
                'architectures': {a: {
                    'baseline_child': 'before-native', 'current_child': 'after-native',
                    'baseline_catalog_sha256': hashlib.sha256(generation.canonical(before)).hexdigest(),
                    'current_catalog_sha256': hashlib.sha256(generation.canonical(after)).hexdigest(),
                    'targets': {}} for a in ('amd64', 'arm64')}}
        baseline = {'image': data['baseline_image'], 'catalog': before, 'child': 'before-native'}
        current = {'image': data['current_image'], 'catalog': after, 'architecture': 'amd64', 'child': 'after-native'}
        return data, baseline, current

    def test_only_the_exact_reviewed_image_and_both_catalogs_are_admitted(self):
        data, baseline, current = self.fixture()
        with patch.object(roles, 'load_java_parent_review', return_value=data):
            result = roles.reviewed_java_parent('java', data['current_image'], 'amd64', baseline, current)
        self.assertEqual(result['catalog_sha256'], data['architectures']['amd64']['current_catalog_sha256'])
        self.assertFalse(result['native_verified'])

    def test_another_image_or_another_role_does_not_receive_admission(self):
        data, baseline, current = self.fixture()
        with patch.object(roles, 'load_java_parent_review', return_value=data):
            self.assertIsNone(roles.reviewed_java_parent('node-engine', data['current_image'], 'amd64', baseline, current))
            self.assertIsNone(roles.reviewed_java_parent('java', 'unknown', 'amd64', baseline, current))

    def test_modified_source_paths_or_bytes_are_rejected(self):
        for side in ('before', 'after'):
            data, baseline, current = self.fixture()
            (baseline if side == 'before' else current)['catalog']['injected'] = {'type': 'file', 'sha256': 'e' * 64}
            with self.subTest(side=side), patch.object(roles, 'load_java_parent_review', return_value=data), self.assertRaises(ValueError):
                roles.reviewed_java_parent('java', data['current_image'], 'amd64', baseline, current)

    def test_wrong_architecture_is_rejected(self):
        data, baseline, current = self.fixture()
        with patch.object(roles, 'load_java_parent_review', return_value=data), self.assertRaises(ValueError):
            roles.reviewed_java_parent('java', data['current_image'], 'arm64', baseline, current)

    def test_another_native_child_digest_is_rejected(self):
        data, baseline, current = self.fixture()
        current['child'] = 'unreviewed-native'
        with patch.object(roles, 'load_java_parent_review', return_value=data), self.assertRaises(ValueError):
            roles.reviewed_java_parent('java', data['current_image'], 'amd64', baseline, current)

    def test_data_profile_cannot_claim_native_success_before_rebuild_and_scan(self):
        data, baseline, current = self.fixture()
        data['actual_native_pass_claimed'] = True
        with patch.object(roles, 'load_java_parent_review', return_value=data), self.assertRaises(ValueError):
            roles.reviewed_java_parent('java', data['current_image'], 'amd64', baseline, current)

    def test_real_review_profile_is_checksum_bound(self):
        data = roles.load_java_parent_review()
        self.assertEqual(set(data['architectures']), {'amd64', 'arm64'})
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'modified.gz'
            target.write_bytes(b'changed')
            with patch.object(roles, 'JAVA_PARENT_REVIEW_PATH', target), self.assertRaises(ValueError):
                roles.load_java_parent_review()

    def test_reviewed_go_parent_selects_only_exact_fixed_current_image(self):
        import noble_selection as selection
        data = selection.load_go_parent_review()
        plan = selection.inputs({'go': {'image': data['image']}})
        self.assertEqual(plan['upstream_images'], {'go': data['image']})
        self.assertEqual(plan['reviewed_go_parent'], selection.go_parent_marker(data))
        self.assertIsNone(selection.inputs({'go': {'image': data['image'].replace('4.23.7', '4.23.8')}}))

    def test_reviewed_go_native_recipe_replaces_all_three_original_targets_only(self):
        import noble_selection as selection
        import noble_repair
        data = selection.load_go_parent_review()
        original = noble_repair.load_recipe()
        before = generation.canonical(original)
        result = selection.materialize_go_review(original, selection.go_parent_marker(data))
        self.assertEqual(generation.canonical(original), before)
        for arch in ('amd64', 'arm64'):
            targets = [t for t in result['targets'] if t['role'] == 'buildpack-go' and t['architecture'] == arch]
            self.assertEqual(len(targets), 3)
            self.assertEqual(targets, data['architectures'][arch]['targets'])
            self.assertTrue(all(t['source_go_mod_sha256'] and t['expected_non_ar_modules_sha256'] for t in targets))
        self.assertEqual([t for t in original['targets'] if t['role'] != 'buildpack-go'],
                         [t for t in result['targets'] if t['role'] != 'buildpack-go'])

    def test_reviewed_go_changed_marker_is_rejected_before_build(self):
        import noble_selection as selection
        import noble_repair
        marker = selection.go_parent_marker(selection.load_go_parent_review())
        marker['profile_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            selection.materialize_go_review(noble_repair.load_recipe(), marker)

    def test_reviewed_go_parent_data_is_bound_to_checksum_and_real_source_reviews(self):
        import noble_selection as selection
        data = selection.load_go_parent_review()
        self.assertEqual(len(data['source_reviews']), 3)
        self.assertTrue(all(row['production_go_unchanged'] for row in data['source_reviews'].values()))
        self.assertFalse(data['actual_native_pass_claimed'])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'modified.gz'
            target.write_bytes(b'changed')
            with patch.object(selection, 'GO_PARENT_REVIEW_PATH', target), self.assertRaises(ValueError):
                selection.load_go_parent_review()

    def test_reviewed_go_lock_reaches_only_the_new_native_source_before_external_build(self):
        import noble_selection as selection
        import release
        data = selection.load_go_parent_review()
        for architecture in ('amd64', 'arm64'):
            lock = {'buildpacks': {'go': {'image': data['image']}}}
            lock['noble_repair'] = selection.inputs(lock['buildpacks'])
            lock['snapshot'] = release.snapshot_id(lock)
            observed = []
            def stop(members, *args):
                observed.extend(members)
                raise RuntimeError('stop before external build')
            with tempfile.TemporaryDirectory() as directory, patch.object(selection, 'native'), patch.object(selection, 'compile_source', side_effect=stop):
                with self.assertRaisesRegex(RuntimeError, 'stop before external build'):
                    selection.build(lock, architecture, Path(directory) / 'native', '127.0.0.1:1234/review')
            self.assertTrue(observed)
            self.assertTrue(all(t in data['architectures'][architecture]['targets'] for t in observed))

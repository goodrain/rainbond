"""Bind only the measured remaining helper parents to reviewed source repairs."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import noble_repair
import noble_selection
import remaining_helpers
import release


# capability_id: rainbond.release.remaining-noble-helper-source
class RemainingHelperTests(unittest.TestCase):
    def test_real_profile_preserves_measured_scope_and_dirty_upx_truth(self):
        data = remaining_helpers.load_review()
        self.assertEqual(set(data['images']), {'python', 'nginx', 'java-native-image'})
        for arch in ('amd64', 'arm64'):
            targets = data['architectures'][arch]['targets']
            self.assertEqual(len(targets), 14)
            self.assertEqual(sum(t['repairs'] == ['ar-negative-size-guard'] for t in targets), 13)
            self.assertTrue(all(t['architecture'] == arch and t['preserve_non_ar_modules'] for t in targets))
            for role in data['architectures'][arch]['roles']:
                self.assertEqual(role['target_paths'], [t['image_path'].lstrip('/') for t in targets if t['role'] == role['role']])
            upx = next(t for t in targets if t['buildpack_id'] == 'paketo-buildpacks/upx')
            self.assertEqual(upx['vcs_modified'], 'true')
            self.assertEqual(upx['source_rebuild']['original_dirty_patch'], 'unavailable-not-recovered')
            self.assertEqual(upx['source_rebuild']['source_commit'], upx['source_commit'])
            self.assertEqual(upx['source_rebuild']['original_binary_sha256'], upx['sha256'])
        self.assertFalse(data['actual_native_pass_claimed'])

    def test_only_exact_known_parent_images_receive_a_marker(self):
        data = remaining_helpers.load_review()
        for name, image in data['images'].items():
            selected = remaining_helpers.select({name: {'image': image}})
            self.assertEqual(selected['images'], {name: image})
            self.assertIsNone(remaining_helpers.select({name: {'image': image.rsplit('@', 1)[0] + '@sha256:' + '0' * 64}}))
        self.assertIsNone(remaining_helpers.select({'unknown': {'image': next(iter(data['images'].values()))}}))

    def test_materialization_changes_only_selected_parent_roles_and_never_input(self):
        data = remaining_helpers.load_review()
        original = noble_repair.load_recipe()
        frozen = copy.deepcopy(original)
        for name, image in data['images'].items():
            marker = remaining_helpers.select({name: {'image': image}})
            result = remaining_helpers.materialize(original, marker)
            for kind in ('roles', 'targets'):
                self.assertEqual([r for r in result[kind] if r['role'] != 'buildpack-' + name],
                                 [r for r in original[kind] if r['role'] != 'buildpack-' + name])
                expected = [r for arch in ('amd64', 'arm64') for r in data['architectures'][arch][kind]
                            if r['role'] == 'buildpack-' + name]
                self.assertEqual([r for r in result[kind] if r['role'] == 'buildpack-' + name], expected)
        self.assertEqual(original, frozen)

    def test_changed_marker_digest_parent_or_role_is_rejected(self):
        data = remaining_helpers.load_review()
        marker = remaining_helpers.select({n: {'image': i} for n, i in data['images'].items()})
        for key, value in [('profile_sha256', '0' * 64), ('source_reviews_sha256', '0' * 64), ('images', {'unknown': next(iter(data['images'].values()))})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                remaining_helpers.materialize(noble_repair.load_recipe(), {**marker, key: value})

    def test_profile_bytes_and_symlinks_cannot_be_substituted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'changed.gz'
            path.write_bytes(b'changed')
            with patch.object(remaining_helpers, 'PROFILE_PATH', path), self.assertRaises(ValueError):
                remaining_helpers.load_review()
            link = Path(folder) / 'linked.gz'
            link.symlink_to(remaining_helpers.PROFILE_PATH)
            with patch.object(remaining_helpers, 'PROFILE_PATH', link), self.assertRaises(ValueError):
                remaining_helpers.load_review()

    def test_all_new_parents_enter_the_existing_locked_native_repair_path(self):
        data = remaining_helpers.load_review()
        for arch in ('amd64', 'arm64'):
            packs = {name: {'image': image} for name, image in data['images'].items()}
            lock = {'buildpacks': packs}
            lock['noble_repair'] = noble_selection.inputs(packs)
            self.assertEqual(lock['noble_repair']['reviewed_remaining_helpers'], remaining_helpers.select(packs))
            self.assertEqual(lock['noble_repair']['upstream_images'], data['images'])
            lock['snapshot'] = release.snapshot_id(lock)
            seen = []
            def stop(targets, *args):
                seen.extend(targets)
                raise RuntimeError('stop before native compiler')
            with tempfile.TemporaryDirectory() as folder, patch.object(noble_selection, 'native'), patch.object(noble_selection, 'compile_source', side_effect=stop):
                with self.assertRaisesRegex(RuntimeError, 'stop before native compiler'):
                    noble_selection.build(lock, arch, Path(folder) / 'native', '127.0.0.1:1234/review')
            self.assertTrue(seen)
            self.assertTrue(all(t in data['architectures'][arch]['targets'] for t in seen))

    def test_new_profile_cpython_cannot_bypass_original_non_ar_vector(self):
        item = {'preserve_non_ar_modules': True}
        with patch.object(noble_repair.cpython_runtime, 'verify_target', return_value=True), patch.object(noble_repair, 'verify_original_contract', side_effect=ValueError('non-ar changed')):
            with self.assertRaisesRegex(ValueError, 'non-ar changed'):
                noble_repair.verify_target_contract(item, 'info', '', {}, Path('unused'))

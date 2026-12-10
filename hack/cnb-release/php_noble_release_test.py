"""PHP migration contracts; fixture metadata is not native acceptance evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capabilities
import release
from capabilities_test import IDENTITY, schema2
from inventory_test import dep, write_pack, write_order


# capability_id: rainbond.release.php-noble-producer
class NoblePHPProducerTests(unittest.TestCase):
    def test_recipe_adds_php_without_changing_existing_language_order(self):
        recipe = {'buildpacks': [{'id': 'paketo-buildpacks/python', 'uri': 'old/python:1'}],
                  'order': [{'group': [{'id': 'paketo-buildpacks/python', 'version': '1'}]}]}
        before = copy.deepcopy(recipe)
        pins = {'php': {'version': '3.8.4', 'image': 'registry.invalid/php:3.8.4@sha256:' + 'a' * 64}}
        actual = release.with_noble_php(recipe, pins)
        self.assertEqual(recipe, before)
        self.assertEqual(actual['order'][:-1], before['order'])
        self.assertEqual(actual['order'][-1], {'group': [{'id': 'paketo-buildpacks/php', 'version': '3.8.4'}]})
        self.assertEqual(actual['buildpacks'][-1]['uri'], 'docker://' + pins['php']['image'])
        self.assertEqual(release.with_noble_php(actual, pins), actual)

    def test_actual_goodrain_apt_and_procfile_order_keeps_php_before_fallback(self):
        apt = {'id': 'paketo-buildpacks/apt', 'version': '0.4.1', 'optional': True}
        fallback = {'group': [apt, {'id': 'paketo-buildpacks/procfile', 'version': '5.11.0'}]}
        python = {'group': [apt, {'id': 'paketo-buildpacks/python', 'version': '1'}]}
        recipe = {'buildpacks': [], 'order': [python, fallback]}
        pins = {'php': {'version': '3.8.4', 'image': 'registry.invalid/php:3.8.4@sha256:' + 'a' * 64}}
        actual = release.with_noble_php(recipe, pins)
        self.assertEqual(actual['order'][0], python)
        self.assertEqual(actual['order'][-1], fallback)
        self.assertEqual(actual['order'][1]['group'], [apt, {'id': 'paketo-buildpacks/php', 'version': '3.8.4'}])
        self.assertEqual(release.with_noble_php(actual, pins), actual)
        actual['order'] = [python, fallback, actual['order'][1]]
        self.assertEqual(release.with_noble_php(actual, pins)['order'][-1], fallback)

    def test_recipe_rejects_missing_php_pin_or_duplicate_php_order(self):
        with self.assertRaises(ValueError):
            release.with_noble_php({'buildpacks': [], 'order': []}, {})
        recipe = {'buildpacks': [], 'order': [{'group': [{'id': 'paketo-buildpacks/php'}]}] * 2}
        with self.assertRaises(ValueError):
            release.with_noble_php(recipe, {'php': {'version': '3', 'image': 'pin'}})

    def test_one_labeled_noble_builder_is_reused_for_legacy_php_roles(self):
        raw = 'registry.invalid/ubuntu-noble-builder:tag-unlabeled@sha256:' + 'a' * 64
        final = raw.replace('-unlabeled', '')
        manifest = {**IDENTITY, 'images': {'builder': raw, 'php_builder': raw, 'run': 'run', 'php_run': 'run'},
                    'image_architectures': {'builder': ['amd64'], 'php_builder': ['amd64']},
                    'languages': {'php': [{'version': '8.3', 'default': True}]}}
        with patch.object(capabilities, 'generate', return_value={'architecture': 'amd64'}) as generate, \
                patch.object(capabilities, 'image_provenance', return_value={}), \
                patch.object(release, 'require_new_image'), patch.object(release, 'platform_image', return_value=raw), \
                patch.object(release, 'write_builder_capabilities', return_value=final) as write:
            release.label_builder_images(manifest, {'amd64': Path('/metadata')}, Path('/work'), lock={'php': {'mode': 'shared-noble'}})
        self.assertEqual(manifest['images']['php_builder'], manifest['images']['builder'])
        self.assertEqual(write.call_count, 1)
        self.assertEqual(generate.call_args.args[0], 'amd64')

    def test_noble_label_accepts_php_together_with_other_actual_languages(self):
        value = schema2()
        value['languages']['php'] = [{'version': '8.3', 'default': True}]
        self.assertTrue(capabilities.validate(value))
        old = schema2(role='php_builder')
        self.assertTrue(capabilities.validate(old))
        old['languages']['java'] = [{'version': '17', 'default': True}]
        with self.assertRaises(ValueError):
            capabilities.validate(old)

    def test_fallback_default_is_read_from_noble_php_runtime(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_pack(root, 'paketo-buildpacks/php-dist', '2.10.39', [dep('php', '8.5.1', stack='io.buildpacks.stacks.noble')])
            config = next(root.rglob('buildpack.toml'))
            config.write_text(config.read_text() + '\n[metadata.default-versions]\nphp = "8.5.*"\n')
            write_pack(root, 'paketo-buildpacks/php', '3.8.4', children=[('paketo-buildpacks/php-dist', '2.10.39')])
            write_order(root, [('paketo-buildpacks/php', '3.8.4')])
            import inventory
            manifest = inventory.inspect_roots({'amd64': root})
            declared = release.declared_builder_defaults({'amd64': root}, manifest)
            self.assertEqual(declared['php'], {'amd64': ['8.5']})

    def test_policy_selects_php_composite_and_shared_noble_mode(self):
        policy = json.loads((release.HERE / 'policy.json').read_text())
        self.assertIn('php', policy['builder_buildpacks'])
        self.assertEqual(policy['php_builder_mode'], 'shared-noble')

    def test_daily_latest_uses_one_noble_pair_for_compatibility_roles(self):
        import latest
        from latest_test import fixture, sha
        raw, lock, query, commands, _, _ = fixture(shared=True)
        value = latest.publish(raw, lock, expected_sha256=sha(raw), build_id='500.1', query=query, authenticate=lambda: None)
        self.assertEqual(value['builders']['builder'], value['builders']['php_builder'])
        self.assertEqual(value['runs']['run'], value['runs']['php_run'])
        self.assertFalse(any('jammy' in str(row) for row in commands))
        self.assertTrue(value['ready'])
        copies=[row[-1] for row in commands if row[:2]==['crane','copy']]
        self.assertEqual(len(copies),len(set(copies)))

    def test_shared_alias_mismatch_is_rejected_before_registry_access(self):
        import latest
        from latest_test import fixture, sha
        raw, lock_raw, query, commands, _, _ = fixture(shared=True)
        manifest = json.loads(raw)
        manifest['images']['php_run'] = manifest['images']['run'].replace('ubuntu-noble-run', 'run-jammy-full')
        changed = json.dumps(manifest).encode()
        with self.assertRaisesRegex(ValueError, 'shared Noble PHP'):
            latest.plan(changed, lock_raw, expected_sha256=sha(changed), build_id='500.1', query=query)
        self.assertEqual(commands, [])

    def test_generated_catalog_keeps_shared_pair_and_actual_php_scope(self):
        import platform_sync
        from platform_sync_test import fixture
        manifest = fixture()
        for alias, role in (('php_builder', 'builder'), ('php_run', 'run')):
            manifest['images'][alias] = manifest['images'][role]
            manifest['image_architectures'][alias] = manifest['image_architectures'][role]
        # A multiarch Run/Builder alone cannot expand the runtime's observed scope.
        source = platform_sync.generate_files(manifest)[platform_sync.GENERATED_PATH]
        self.assertRegex(source, r'PHPCNBBuilderImage\s*= "' + manifest['images']['builder'] + '"')
        self.assertRegex(source, r'PHPCNBRunImage\s*= "' + manifest['images']['run'] + '"')
        self.assertRegex(source, r'"php":\s*\{"amd64"\}')
        manifest['language_architectures']['php'] = ['amd64', 'arm64']
        source = platform_sync.generate_files(manifest)[platform_sync.GENERATED_PATH]
        self.assertRegex(source, r'"php":\s*\{"amd64", "arm64"\}')

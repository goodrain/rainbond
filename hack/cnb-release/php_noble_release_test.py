"""PHP migration contracts; fixture metadata is not native acceptance evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

import capabilities
import release
from capabilities_test import IDENTITY, schema2, schema3, value as schema1
from inventory_test import append_order, base_root, dep, write_order, write_pack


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
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base_root(root)
            write_pack(root, 'paketo-buildpacks/php-dist', '3.0.0',
                       [dep('php', '8.3.11', stack='io.buildpacks.stacks.noble')])
            write_pack(root, 'paketo-buildpacks/php', '3.8.4',
                       children=[('paketo-buildpacks/php-dist', '3.0.0')])
            append_order(root, 'paketo-buildpacks/php', '3.8.4')
            manifest = {**IDENTITY, 'images': {'builder': raw, 'php_builder': raw, 'run': 'run', 'php_run': 'run'},
                        'image_architectures': {'builder': ['amd64'], 'php_builder': ['amd64'],
                                                'run': ['amd64'], 'php_run': ['amd64']},
                        'languages': {'java': [{'version': '17', 'default': True}],
                                      'nodejs': [{'version': '24.13.0', 'default': True}],
                                      'php': [{'version': '8.3', 'default': True}]}}
            with patch.object(capabilities, 'image_provenance', side_effect=AssertionError('schema 3 must not read legacy provenance')), \
                    patch.object(release, 'require_new_image'), patch.object(release, 'platform_image', return_value=raw), \
                    patch.object(release, 'write_builder_capabilities', return_value=final) as write:
                release.label_builder_images(manifest, {'amd64': root}, Path('/work'), lock={'php': {'mode': 'shared-noble'}})
        self.assertEqual(manifest['images']['php_builder'], manifest['images']['builder'])
        self.assertEqual(write.call_count, 1)
        written_label = write.call_args.args[2]
        self.assertEqual(set(written_label), {'schema_version', 'snapshot', 'architecture', 'languages'})
        self.assertEqual(written_label['schema_version'], 3)
        self.assertEqual(written_label['snapshot'], IDENTITY['snapshot'])
        self.assertEqual(written_label['architecture'], 'amd64')
        self.assertEqual(set(written_label['languages']), {'java', 'nodejs', 'php'})
        self.assertEqual(written_label['languages']['php'], [{'version': '8.3', 'default': True}])

    def test_noble_label_accepts_php_together_with_other_actual_languages(self):
        value = schema3(languages={
            'dotnet': [{'version': '8.0', 'default': True}],
            'golang': [{'version': '1.24', 'default': True}],
            'java': [{'version': '21', 'default': True}],
            'nodejs': [{'version': '24.13.0', 'default': True}],
            'php': [{'version': '8.3', 'default': True}],
            'python': [{'version': '3.12', 'default': True}],
        })
        self.assertTrue(capabilities.validate(value, identity={'snapshot': IDENTITY['snapshot']}, architecture='amd64'))
        for forbidden, sample in (('release', IDENTITY['release']), ('image_role', 'builder'),
                                  ('upstream', schema2()['upstream']), ('paired_run', schema2()['paired_run'])):
            invalid = copy.deepcopy(value)
            invalid[forbidden] = sample
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        # Historical Schema 1 & 2 fixtures retain backward compatibility and strict PHP separation.
        for legacy in (schema1(), schema2()):
            self.assertTrue(capabilities.validate(legacy, identity=IDENTITY))
            mixed = copy.deepcopy(legacy)
            mixed['languages']['php'] = [{'version': '8.3', 'default': True}]
            with self.assertRaises(ValueError):
                capabilities.validate(mixed)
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

    def test_php_aliases_follow_the_selected_versioned_noble_pair(self):
        lock = {'php': {'mode': 'shared-noble'}}
        for tag in ('0.0.167', '0.0.168'):
            builder = 'registry.invalid/ubuntu-noble-builder:' + tag + '@sha256:' + 'a' * 64
            run = 'registry.invalid/ubuntu-noble-run:' + tag + '@sha256:' + 'b' * 64
            manifest = {'images': {'builder': builder, 'php_builder': builder, 'run': run, 'php_run': run},
                        'image_architectures': {role: ['amd64', 'arm64'] for role in ('builder', 'php_builder', 'run', 'php_run')}}
            before = copy.deepcopy(manifest)
            with patch.object(release, 'run') as command:
                release.verify_shared_php_images(lock, manifest)
            self.assertEqual(manifest, before)
            command.assert_not_called()

    def test_shared_alias_mismatch_is_rejected_without_registry_access(self):
        manifest = {'images': {'builder': 'builder', 'php_builder': 'builder', 'run': 'run', 'php_run': 'other-run'},
                    'image_architectures': {role: ['amd64'] for role in ('builder', 'php_builder', 'run', 'php_run')}}
        with patch.object(release, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'shared Noble PHP'):
                release.verify_shared_php_images({'php': {'mode': 'shared-noble'}}, manifest)
            command.assert_not_called()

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

    def test_prepare_workflow_uses_shared_noble_and_final_formal_publication_without_publish_latest(self):
        workflow = yaml.safe_load((Path(__file__).resolve().parents[2] / '.github/workflows/prepare-cnb-release.yml').read_text())
        jobs = workflow['jobs']
        self.assertNotIn('publish-latest', jobs)
        self.assertIn('publish-formal', jobs)
        self.assertEqual(jobs['publish-formal']['needs'], ['lock', 'assemble', 'smoke-amd64', 'smoke-arm64', 'finalize'])
        self.assertIn('publish-formal', jobs['timing-summary']['needs'])
        self.assertNotIn('publish-latest', jobs['timing-summary']['needs'])
        formal_runs = '\n'.join(step.get('run', '') for step in jobs['publish-formal']['steps'])
        self.assertIn('formal_publish.py publish', formal_runs)
        self.assertNotIn('latest.py', formal_runs)
        images_runs = '\n'.join(step.get('run', '') for step in jobs['images']['steps'])
        self.assertNotIn('php_candidate.py', images_runs)
        self.assertNotIn('--php-builder-result', images_runs)

    def test_shared_noble_online_candidate_deduplicates_five_logical_roles_to_three_physical_images(self):
        import hashlib
        import buildkit_proof
        import online
        lock = {'schema_version': 1, 'release': 'v6.13.0-release', 'registry': 'docker.io/rainbond',
                'public_base': 'https://cdn.example.com/cnb',
                'sources': {'builder': {'repository': 'goodrain/ubuntu-noble-builder', 'commit': 'b' * 40}},
                'preparer_sha256': release.preparer_hashes(),
                'worker_sha256': buildkit_proof.source_hashes(Path(__file__).resolve().parents[2]),
                'php': {'mode': 'shared-noble'}}
        lock['snapshot'] = release.snapshot_id(lock)
        raw_lock = json.dumps(lock, sort_keys=True, separators=(',', ':')).encode()
        lock_sha = hashlib.sha256(raw_lock).hexdigest()
        tag = '6.13.0-cnb.' + lock['snapshot'] + '.500.1'
        builder = lock['registry'] + '/ubuntu-noble-builder:' + tag + '@sha256:' + '1' * 64
        run = lock['registry'] + '/ubuntu-noble-run:' + tag + '@sha256:' + '2' * 64
        buildkit = lock['registry'] + '/buildkit:' + tag + '@sha256:' + '3' * 64
        manifest = {
            'schema_version': 1, 'release': lock['release'], 'snapshot': lock['snapshot'],
            'lock_sha256': lock_sha, 'sources': copy.deepcopy(lock['sources']),
            'worker_sha256': copy.deepcopy(lock['worker_sha256']),
            'dependency_mirror': lock['public_base'] + '/releases/' + lock['snapshot'] + '/dependencies',
            'images': {'builder': builder, 'run': run, 'php_builder': builder, 'php_run': run, 'buildkit': buildkit},
            'image_architectures': {role: ['amd64', 'arm64'] for role in ('builder', 'run', 'php_builder', 'php_run', 'buildkit')},
        }
        self.assertEqual(len(set(manifest['images'].values())), 3)
        self.assertEqual(online.candidate_inputs(manifest, lock, lock_sha),
                         {'release': lock['release'], 'snapshot': lock['snapshot'],
                          'lock_sha256': lock_sha, 'build_id': '500.1'})
        drifted = copy.deepcopy(manifest)
        drifted['images']['php_builder'] = lock['registry'] + '/ubuntu-noble-builder:' + tag + '@sha256:' + '9' * 64
        with self.assertRaisesRegex(ValueError, 'shared Noble PHP'):
            online.candidate_inputs(drifted, lock, lock_sha)

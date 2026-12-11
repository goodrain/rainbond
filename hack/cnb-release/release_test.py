import copy
import hashlib
import io
import json
import tarfile
import tempfile
import subprocess
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import release
import buildkit_repair
import php_repair


# capability_id: rainbond.release.cnb-snapshot
class SnapshotTests(unittest.TestCase):
    def test_noble_index_uses_native_config_and_preserves_component_versions(self):
        for invalid in (None, 'child-config', 'index-digest', 'index-missing'):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as folder:
                repair = {'recipe_version': 'audited', 'recipe_sha256': 'b' * 64,
                          'upstream_images': {'go': 'upstream'}}
                lock = {'snapshot': '1' * 16, 'registry': 'registry.example.invalid/rainbond',
                        'buildpacks': {'go': {'version': '4.0.1', 'image': 'upstream'},
                                      'java': {'version': '1.0.0', 'image': 'untouched'}},
                        'noble_repair': repair}
                target = lock['registry'] + '/go:tag-noble'
                children = {arch: target + '-' + arch + '@sha256:' + digit * 64
                            for arch, digit in [('amd64', 'c'), ('arm64', 'd')]}
                rows = [{'platform': {'os': 'linux', 'architecture': arch}, 'digest': image.rsplit('@', 1)[-1]}
                        for arch, image in children.items()]
                raw_index = json.dumps({'schemaVersion': 2, 'manifests': rows})
                final = target + '@sha256:' + hashlib.sha256(raw_index.encode()).hexdigest()
                for arch, image in children.items():
                    (Path(folder) / (arch + '.json')).write_text(json.dumps({
                        'schema_version': 1, 'snapshot': lock['snapshot'], 'build_id': 'run.1',
                        'architecture': arch, 'complete': True, 'repair': repair,
                        'evidence_sha256': 'f' * 64, 'images': {'go': image}}))
                calls = []
                def inspect(command):
                    calls.append(command)
                    if command[:2] == ['crane', 'digest']:
                        return command[-1].rsplit('@', 1)[-1]
                    if command[:2] == ['crane', 'config']:
                        arch = next(arch for arch, image in children.items() if image == command[-1])
                        return json.dumps({'os': 'linux', 'architecture': 'amd64' if invalid == 'child-config' else arch})
                    if command[:2] == ['crane', 'manifest']:
                        if command[-1] != final:
                            return json.dumps({'schemaVersion': 2, 'config': {}, 'layers': []})
                        actual = copy.deepcopy(rows)
                        if invalid == 'index-digest': actual[1]['digest'] = 'sha256:' + '0' * 64
                        if invalid == 'index-missing': actual.pop()
                        return json.dumps({'schemaVersion': 2, 'manifests': actual})
                    return ''
                with patch.object(release, 'resolve_noble_repair', return_value=repair), \
                        patch.object(release, 'require_new_image'), patch.object(release, 'pin_image', return_value=final), \
                        patch.object(release, 'run', inspect):
                    if invalid:
                        with self.assertRaisesRegex(ValueError, 'config|index'):
                            release.create_noble_buildpacks(lock, folder, 'tag', 'run.1')
                    else:
                        pins, record = release.create_noble_buildpacks(lock, folder, 'tag', 'run.1')
                        self.assertEqual(pins['go'], {'version': '4.0.1', 'image': final})
                        self.assertEqual(pins['java'], lock['buildpacks']['java'])
                        self.assertEqual(record['images'], {'go': final})
                        self.assertEqual(record['index_manifests'], {'go': raw_index})
                writes = [command for command in calls if command[:3] == ['crane', 'index', 'append']]
                if invalid == 'child-config': self.assertEqual(writes, [])
                else:
                    self.assertEqual(writes, [['crane', 'index', 'append', '--manifest', children['amd64'],
                                              '--manifest', children['arm64'], '--tag', target]])

    def test_noble_readiness_requires_complete_matching_native_source_proofs(self):
        repair = {'recipe_version': 'audited', 'recipe_sha256': 'a' * 64, 'upstream_images': {'go': 'upstream'}}
        lock = {'registry': 'docker.io/rainbond', 'release': 'v0.0.0-release', 'snapshot': '1' * 16,
                'buildpacks': {}, 'noble_repair': repair}
        prefix = 'docker.io/rainbond/go:0.0.0-cnb.' + lock['snapshot'] + '.run.1-noble'
        native = {arch: {'schema_version': 1, 'snapshot': lock['snapshot'], 'architecture': arch, 'complete': True, 'repair': repair,
                        'build_id': 'run.1', 'evidence_sha256': 'd' * 64,
                        'images': {'go': prefix + '-' + arch + '@sha256:' + digit * 64}}
                  for arch, digit in [('amd64', 'b'), ('arm64', 'c')]}
        raw_index = json.dumps({'schemaVersion': 2, 'manifests': [
            {'platform': {'os': 'linux', 'architecture': arch}, 'digest': part['images']['go'].rsplit('@', 1)[-1]}
            for arch, part in native.items()]})
        manifest = {'noble_repair': {**repair, 'images': {'go': prefix + '@sha256:' + hashlib.sha256(raw_index.encode()).hexdigest()},
                                    'native_images': native, 'index_manifests': {'go': raw_index}}}
        with patch.object(release, 'resolve_noble_repair', return_value=repair):
            self.assertTrue(release.verify_noble_repair(lock, manifest))
            for invalid in ('missing', 'arch', 'run', 'recipe', 'schema', 'index-digest', 'child-digest', 'index-bytes'):
                changed = copy.deepcopy(manifest)
                part = changed['noble_repair']['native_images']['arm64']
                if invalid == 'missing': changed['noble_repair']['native_images'].pop('arm64')
                elif invalid == 'arch': part['architecture'] = 'amd64'
                elif invalid == 'run': part['build_id'] = 'other.1'
                elif invalid == 'schema': part['schema_version'] = True
                elif invalid == 'index-digest': changed['noble_repair']['images']['go'] = prefix + '@sha256:' + 'f' * 64
                elif invalid == 'child-digest': part['images']['go'] = prefix + '-arm64@sha256:' + 'f' * 64
                elif invalid == 'index-bytes': changed['noble_repair']['index_manifests']['go'] = raw_index + ' '
                else: part['repair']['recipe_sha256'] = 'f' * 64
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    release.verify_noble_repair(lock, changed)

    def test_noble_source_repair_rejects_stale_partial_or_cross_arch_results_before_registry_writes(self):
        repair = {'recipe_version': 'noble-test', 'recipe_sha256': 'b' * 64,
                  'upstream_images': {'go': 'docker.io/paketobuildpacks/go:1@sha256:' + 'a' * 64}}
        lock = {'snapshot': '1' * 16, 'registry': 'registry.example.invalid/rainbond',
                'buildpacks': {'go': {'version': '1', 'image': repair['upstream_images']['go']}}, 'noble_repair': repair}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            records = {arch: {'schema_version': 1, 'snapshot': lock['snapshot'], 'build_id': 'run.1',
                'architecture': arch, 'complete': True, 'repair': copy.deepcopy(repair), 'evidence_sha256': 'e' * 64,
                'images': {'go': lock['registry'] + '/go:tag-noble-' + arch + '@sha256:' + digit * 64}}
                for arch, digit in [('amd64', 'c'), ('arm64', 'd')]}
            for invalid in ('missing', 'arch', 'snapshot', 'role', 'recipe', 'target'):
                with self.subTest(invalid=invalid):
                    for path in directory.glob('*.json'): path.unlink()
                    parts = copy.deepcopy(records)
                    if invalid == 'missing': parts.pop('arm64')
                    elif invalid == 'recipe': parts['arm64']['repair']['recipe_sha256'] = '0' * 64
                    elif invalid == 'role': parts['arm64']['images'] = {}
                    elif invalid == 'target': parts['arm64']['images']['go'] = records['amd64']['images']['go']
                    else: parts['arm64']['architecture' if invalid == 'arch' else invalid] = 'wrong'
                    for arch, part in parts.items(): (directory / (arch + '.json')).write_text(json.dumps(part))
                    with patch.object(release, 'resolve_noble_repair', return_value=repair), patch.object(release, 'run') as run, self.assertRaises(ValueError):
                        release.create_noble_buildpacks(lock, directory, 'tag', 'run.1')
                    run.assert_not_called()

    def test_candidate_visibility_is_checked_with_an_empty_auth_store(self):
        image = 'registry.example.invalid/rainbond/run:candidate@sha256:' + 'a' * 64
        def inspect(command, **kwargs):
            self.assertEqual(command, ['crane', 'manifest', image])
            auth = Path(kwargs['env']['DOCKER_CONFIG']) / 'config.json'
            self.assertEqual(json.loads(auth.read_text()), {'auths': {}})
            self.assertEqual(kwargs['env']['REGISTRY_AUTH_FILE'], str(auth))
            return '{}'
        with patch.object(release, 'run', inspect):
            release.require_public_candidates({'run': image})
        with patch.object(release, 'run', side_effect=subprocess.CalledProcessError(1, ['crane'], stderr='UNAUTHORIZED')):
            with self.assertRaisesRegex(ValueError, 'public|anonymously'):
                release.require_public_candidates({'run': image})

    def test_exact_audited_php_builder_locks_its_explicit_source_repair(self):
        compiler = 'docker.io/library/golang:1.27.4@sha256:' + 'b' * 64
        with patch.object(release, 'pin_image', return_value=compiler) as pin:
            result = release.resolve_php_repair(php_repair.BASE_IMAGE)
        self.assertEqual(result, {'recipe_version': php_repair.RECIPE_VERSION,
            'recipe_sha256': release.sha256(release.HERE / 'php-remediation.json'), 'go_image': compiler})
        pin.assert_called_once_with('docker.io/library/golang:1.27.4')
        with patch.object(release, 'pin_image') as pin:
            self.assertIsNone(release.resolve_php_repair('docker.io/paketobuildpacks/builder-jammy-full:future@sha256:' + 'a' * 64))
        pin.assert_not_called()

    def test_known_vulnerable_php_builder_cannot_use_missing_or_partial_repair(self):
        lock = {'snapshot': '1' * 16, 'php': {'builder': php_repair.BASE_IMAGE}}
        with patch.object(release, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'repair'):
                release.select_php_builder(lock, None, 'registry.example.invalid/php:candidate')
        run.assert_not_called()
        lock['php']['repair'] = {'recipe_version': php_repair.RECIPE_VERSION,
            'recipe_sha256': release.sha256(release.HERE / 'php-remediation.json'),
            'go_image': 'docker.io/library/golang:1.27.4@sha256:' + 'b' * 64}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'result.json'
            record = {'schema_version': 1, 'snapshot': lock['snapshot'], 'upstream_builder': php_repair.BASE_IMAGE,
                      'repair_required': True, 'repair': copy.deepcopy(lock['php']['repair']), 'complete': False,
                      'selected_targets': [php_repair.load_recipe()['targets'][0]['image_path']],
                      'image': 'registry.example.invalid/php:candidate@sha256:' + 'c' * 64,
                      'evidence_sha256': 'd' * 64}
            path.write_text(json.dumps(record))
            with patch.object(release, 'run') as run, self.assertRaisesRegex(ValueError, 'complete|repair'):
                release.select_php_builder(lock, path, 'registry.example.invalid/php:candidate')
            run.assert_not_called()

    def test_complete_php_repair_binds_all_targets_snapshot_and_actual_native_child(self):
        target = 'registry.example.invalid/rainbond/builder-jammy-full:candidate'
        lock = {'snapshot': '1' * 16, 'php': {'builder': php_repair.BASE_IMAGE,
                'repair': {'recipe_version': php_repair.RECIPE_VERSION,
                           'recipe_sha256': release.sha256(release.HERE / 'php-remediation.json'),
                           'go_image': 'docker.io/library/golang:1.27.4@sha256:' + 'b' * 64}}}
        record = {'schema_version': 1, 'snapshot': lock['snapshot'], 'upstream_builder': lock['php']['builder'],
                  'repair_required': True, 'repair': copy.deepcopy(lock['php']['repair']), 'complete': True,
                  'selected_targets': [item['image_path'] for item in php_repair.load_recipe()['targets']],
                  'image': target + '@sha256:' + 'c' * 64, 'evidence_sha256': 'd' * 64}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'result.json'
            path.write_text(json.dumps(record))
            with patch.object(release, 'platform_image', return_value=record['image']) as inspect:
                self.assertEqual(release.select_php_builder(lock, path, target), (record['image'], record))
            inspect.assert_called_once_with(record['image'], 'amd64')
            for field in ('snapshot', 'upstream_builder', 'image', 'selected_targets'):
                changed = copy.deepcopy(record)
                changed[field] = [*changed[field][:-1], changed[field][0]] if field == 'selected_targets' else 'wrong'
                path.write_text(json.dumps(changed))
                with self.subTest(field=field), patch.object(release, 'platform_image') as inspect, self.assertRaises(ValueError):
                    release.select_php_builder(lock, path, target)
                inspect.assert_not_called()

    def test_image_copy_must_preserve_the_already_scanned_source_digest(self):
        source = 'registry.example.invalid/source:fixed@sha256:' + 'a' * 64
        target = 'registry.example.invalid/candidate:run'
        for exists in (False, True):
            for same in (False, True):
                with self.subTest(exists=exists, same=same):
                    def run(command):
                        if command[:2] == ['crane', 'digest']:
                            if not exists:
                                raise subprocess.CalledProcessError(1, command, stderr='MANIFEST_UNKNOWN')
                            return source.rsplit('@', 1)[-1]
                        return ''
                    copied = target + '@sha256:' + ('a' if same else 'b') * 64
                    with patch.object(release, 'run', run), patch.object(release, 'pin_image', return_value=copied):
                        if same:
                            self.assertEqual(release.copy_image(source, target), copied)
                        else:
                            with self.assertRaisesRegex(ValueError, 'digest'):
                                release.copy_image(source, target)

    def test_exact_audited_buildkit_candidate_locks_its_explicit_native_repair(self):
        policy = {'buildkit': {'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0'}}
        compiler = 'docker.io/library/golang:1.27.5-alpine3.24@sha256:' + 'b' * 64
        with patch.object(release, 'stable_release', return_value='v0.35.1'), \
                patch.object(release, 'pin_image', side_effect=[buildkit_repair.BASE_IMAGE, compiler]):
            actual = release.resolve_buildkit(policy)
        self.assertEqual(actual['repair'], {'recipe_version': buildkit_repair.RECIPE_VERSION,
            'recipe_sha256': release.sha256(release.HERE / 'buildkit-remediation.json'), 'go_image': compiler})

    def test_buildkit_repair_assembly_requires_both_native_results_bound_to_the_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            lock = {'snapshot': '1' * 16, 'buildkit': {'image': buildkit_repair.BASE_IMAGE, 'version': '0.35.1',
                    'repair': {'recipe_version': buildkit_repair.RECIPE_VERSION,
                               'recipe_sha256': release.sha256(release.HERE / 'buildkit-remediation.json'),
                               'go_image': 'docker.io/library/golang:1.27.5-alpine3.24@sha256:' + 'd' * 64}}}
            target = 'registry.example.invalid/rainbond/buildkit:candidate'
            records = {}
            for architecture in ('amd64', 'arm64'):
                records[architecture] = {'schema_version': 1, 'snapshot': lock['snapshot'], 'build_id': 'job.1',
                    'architecture': architecture, 'upstream_image': buildkit_repair.BASE_IMAGE,
                    'image': target + '-' + architecture + '@sha256:' + ('a' if architecture == 'amd64' else 'b') * 64,
                    'repair': copy.deepcopy(lock['buildkit']['repair']), 'evidence_sha256': 'f' * 64}
            for invalid in ('missing', 'image', 'arch', 'snapshot', 'build_id', 'recipe'):
                with self.subTest(invalid=invalid):
                    actual = copy.deepcopy(records)
                    if invalid == 'missing':
                        actual.pop('arm64')
                    elif invalid == 'recipe':
                        actual['arm64']['repair']['recipe_sha256'] = 'e' * 64
                    else:
                        field = {'arch': 'architecture'}.get(invalid, invalid)
                        actual['arm64'][field] = 'wrong'
                    for path in directory.glob('*.json'):
                        path.unlink()
                    for architecture, record in actual.items():
                        (directory / (architecture + '.json')).write_text(json.dumps(record))
                    with patch.object(release, 'run') as run, self.assertRaises(ValueError):
                        release.create_buildkit_image(lock, directory, target, 'job.1')
                    run.assert_not_called()

            for architecture, record in records.items():
                (directory / (architecture + '.json')).write_text(json.dumps(record))
            final = target + '@sha256:' + 'e' * 64
            rows = [{'platform': {'os': 'linux', 'architecture': arch}, 'digest': record['image'].rsplit('@', 1)[-1]}
                    for arch, record in records.items()]
            for corrupt in (False, True):
                actual = copy.deepcopy(rows)
                if corrupt:
                    actual[1]['digest'] = 'sha256:' + '0' * 64
                def run(command):
                    if command[:2] == ['crane', 'manifest']:
                        return json.dumps({'schemaVersion': 2, 'manifests': actual})
                    return ''
                with patch.object(release, 'platform_image', side_effect=lambda image, arch: image), \
                        patch.object(release, 'require_new_image'), patch.object(release, 'pin_image', return_value=final), \
                        patch.object(release, 'run', run):
                    if corrupt:
                        with self.assertRaisesRegex(ValueError, 'index'):
                            release.create_buildkit_image(lock, directory, target, 'job.1')
                    else:
                        image, metadata = release.create_buildkit_image(lock, directory, target, 'job.1')
                        self.assertEqual(image, final)
                        self.assertEqual(metadata['upstream_image'], lock['buildkit']['image'])
                        self.assertEqual(metadata['native_images'], records)

    def test_buildkit_resolves_the_official_latest_stable_and_allows_new_zero_major_minors(self):
        policy = {'buildkit': {'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0'}}
        with patch.object(release, 'stable_release', return_value='v0.36.2') as latest, \
                patch.object(release, 'pin_image', return_value='verified-image') as pin:
            result = release.resolve_buildkit(policy)
        latest.assert_called_once_with('moby/buildkit')
        pin.assert_called_once_with('docker.io/moby/buildkit:v0.36.2')
        self.assertEqual(result, {'version': '0.36.2', 'image': 'verified-image', 'latest_available': 'v0.36.2'})

    def test_buildkit_rejects_known_old_and_unreviewed_major_releases(self):
        policy = {'buildkit': {'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0'}}
        for version in ('v0.12.0', 'v0.35.0', 'v1.0.0', 'v2.0.1'):
            with self.subTest(version=version), patch.object(release, 'stable_release', return_value=version), \
                    patch.object(release, 'pin_image') as pin, self.assertRaisesRegex(ValueError, 'compatibility review'):
                release.resolve_buildkit(policy)
            pin.assert_not_called()

    def test_buildkit_never_falls_back_when_the_latest_candidate_lacks_an_architecture(self):
        policy = {'buildkit': {'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0'}}
        with patch.object(release, 'stable_release', return_value='v0.35.1'), \
                patch.object(release, 'pin_image', side_effect=ValueError('image must support linux/arm64')) as pin, \
                self.assertRaisesRegex(ValueError, 'arm64'):
            release.resolve_buildkit(policy)
        pin.assert_called_once()

    def test_lifecycle_platform_api_uses_each_fixed_image_config_metadata(self):
        image = 'registry.example.invalid/builder:1@sha256:' + 'a' * 64
        metadata = {'lifecycle': {'version': '0.21.30', 'api': {'platform': '0.7'},
                                 'apis': {'platform': {'supported': ['0.7', '0.13', '0.15']}}}}
        config = {'os': 'linux', 'architecture': 'arm64',
                  'config': {'Labels': {'io.buildpacks.builder.metadata': json.dumps(metadata)}}}
        with patch.object(release, 'run', return_value=json.dumps(config)) as run:
            release.verify_lifecycle_api(image, 'arm64', '0.13')
        run.assert_called_once_with(['crane', 'config', '--platform', 'linux/arm64', image])

    def test_lifecycle_platform_api_rejects_missing_malformed_and_incompatible_metadata(self):
        image = 'registry.example.invalid/builder:1@sha256:' + 'a' * 64
        for metadata in [None, 'not-json', json.dumps([]), json.dumps({'lifecycle': None}),
                         json.dumps({'lifecycle': {'api': {'platform': '0.13'}}}),
                         *[json.dumps({'lifecycle': {'apis': {'platform': {'supported': supported}}}})
                           for supported in (None, '0.13', ['0.14'], ['0.13', 14])]]:
            with self.subTest(metadata=metadata):
                config = {'os': 'linux', 'architecture': 'amd64',
                          'config': {'Labels': {'io.buildpacks.builder.metadata': metadata}}}
                with patch.object(release, 'run', return_value=json.dumps(config)), self.assertRaises(ValueError):
                    release.verify_lifecycle_api(image, 'amd64', '0.13')
        for os_name, arch in [('linux', 'amd64'), ('windows', 'arm64')]:
            config = {'os': os_name, 'architecture': arch}
            with self.subTest(os=os_name, arch=arch), patch.object(release, 'run', return_value=json.dumps(config)), \
                    self.assertRaisesRegex(ValueError, 'config'):
                release.verify_lifecycle_api(image, 'arm64', '0.13')

    def test_builder_assembly_pins_each_lifecycle_platform_and_combines_verified_children(self):
        self._builder_assembly_case()

    def test_builder_assembly_rejects_incomplete_or_mislabelled_final_index(self):
        for invalid in ('missing', 'swapped', 'wrong-digest'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'index'):
                self._builder_assembly_case(invalid)

    def _builder_assembly_case(self, invalid=None):
        with tempfile.TemporaryDirectory() as folder:
            target = 'registry.example.invalid/builder:candidate'
            lifecycle = 'registry.example.invalid/lifecycle:1@sha256:' + 'a' * 64
            child_refs = {arch: target + '-' + arch + '@sha256:' + digit * 64
                          for arch, digit in [('amd64', 'b'), ('arm64', 'c')]}
            fixed = target + '@sha256:' + 'd' * 64
            creation = []
            config = {'build': {'image': 'fixed-build'}, 'run': {'images': [{'image': 'fixed-run'}]}}
            def platform_image(reference, arch):
                if reference == lifecycle:
                    return lifecycle.split('@')[0] + '@sha256:' + ('e' if arch == 'amd64' else 'f') * 64
                self.assertEqual(reference, child_refs[arch])
                return reference
            def pin(reference, **kwargs):
                if reference == target:
                    self.assertEqual(kwargs['required_architectures'], ('amd64', 'arm64'))
                    return fixed
                arch = reference.rsplit('-', 1)[1]
                self.assertEqual(kwargs['required_architectures'], (arch,))
                return child_refs[arch]
            def run(command, **kwargs):
                if command[:3] == ['pack', 'builder', 'create']:
                    import tomllib
                    recipe = tomllib.loads(Path(command[command.index('--config') + 1]).read_text())
                    creation.append((command[3], command[command.index('--target') + 1], recipe))
                    self.assertEqual(command.count('--target'), 1)
                elif command[:3] == ['crane', 'index', 'append']:
                    self.assertEqual(command, ['crane', 'index', 'append', '--manifest', child_refs['amd64'],
                                               '--manifest', child_refs['arm64'], '--tag', target])
                else:
                    self.assertEqual(command, ['crane', 'manifest', fixed])
                    rows = [{'digest': child_refs[arch].rsplit('@', 1)[1],
                             'platform': {'os': 'linux', 'architecture': arch}} for arch in ('amd64', 'arm64')]
                    if invalid == 'missing':
                        rows.pop()
                    elif invalid == 'swapped':
                        rows[1]['platform']['architecture'] = 'amd64'
                    elif invalid == 'wrong-digest':
                        rows[1]['digest'] = 'sha256:' + '1' * 64
                    return json.dumps({'manifests': rows})
                return ''
            with patch.object(release, 'run', run), patch.object(release, 'platform_image', platform_image), \
                    patch.object(release, 'pin_image', pin), patch.object(release, 'require_new_image') as require:
                result = release.create_builder_images(config, Path(folder) / 'builder.toml', target, lifecycle)
            self.assertEqual(result, fixed)
            self.assertEqual(require.call_args_list, [unittest.mock.call(target), unittest.mock.call(target + '-amd64'),
                                                       unittest.mock.call(target + '-arm64')])
            self.assertEqual(len(creation), 2)
            for arch, (name, platform, recipe) in zip(('amd64', 'arm64'), creation):
                self.assertEqual((name, platform), (target + '-' + arch, 'linux/' + arch))
                self.assertEqual(recipe['lifecycle']['uri'], 'docker://' + platform_image(lifecycle, arch))
                self.assertEqual(recipe['build'], config['build'])
                self.assertEqual(recipe['run'], config['run'])
            self.assertNotIn('lifecycle', config)

    def test_platform_image_resolves_locked_index_and_checks_real_child_config(self):
        parent = 'registry.example.invalid/lifecycle:1@sha256:' + 'a' * 64
        child = parent.split('@')[0] + '@sha256:' + 'b' * 64
        commands = []
        def run(command, **kwargs):
            commands.append(command)
            if command[:2] == ['crane', 'digest']:
                self.assertEqual(command, ['crane', 'digest', '--platform', 'linux/arm64', parent])
                return child.rsplit('@', 1)[1]
            self.assertEqual(command[-1], child)
            if command[1] == 'manifest':
                return json.dumps({'schemaVersion': 2, 'config': {}, 'layers': []})
            return json.dumps({'os': 'linux', 'architecture': 'arm64'})
        with patch.object(release, 'run', run):
            self.assertEqual(release.platform_image(parent, 'arm64'), child)
        self.assertEqual([command[1] for command in commands], ['digest', 'manifest', 'config'])

    def test_platform_image_rejects_index_wrong_config_and_invalid_digest(self):
        parent = 'registry.example.invalid/lifecycle:1@sha256:' + 'a' * 64
        for digest, manifest, config in [
                ('sha256:' + 'b' * 64, {'manifests': []}, {'os': 'linux', 'architecture': 'arm64'}),
                ('sha256:' + 'b' * 64, {'schemaVersion': 2, 'config': {}, 'layers': []}, {'os': 'linux', 'architecture': 'amd64'}),
                ('sha256:' + 'b' * 64, {'schemaVersion': 2, 'config': {}, 'layers': []}, {'os': 'windows', 'architecture': 'arm64'}),
                ('not-a-digest', {}, {})]:
            with self.subTest(digest=digest, manifest=manifest, config=config):
                def run(command, **kwargs):
                    return digest if command[1] == 'digest' else json.dumps(manifest if command[1] == 'manifest' else config)
                with patch.object(release, 'run', run), self.assertRaises(ValueError):
                    release.platform_image(parent, 'arm64')

    def test_lifecycle_archive_verifies_both_real_elf_binaries_without_following_links(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'rootfs.tar'
            for arch, machine in [('amd64', 62), ('arm64', 183)]:
                with self.subTest(arch=arch):
                    with tarfile.open(archive, 'w') as stream:
                        for name in ('lifecycle', 'launcher'):
                            header = b'\x7fELF\x02\x01\x01' + bytes(11) + machine.to_bytes(2, 'little')
                            member = tarfile.TarInfo('/cnb/lifecycle/' + name)
                            member.size = len(header)
                            stream.addfile(member, io.BytesIO(header))
                        member = tarfile.TarInfo('/cnb/lifecycle/creator')
                        member.type, member.linkname = tarfile.SYMTYPE, 'lifecycle'
                        stream.addfile(member)
                    release.verify_lifecycle_architecture(archive, arch)

    def test_lifecycle_archive_rejects_wrong_machine_missing_binary_and_links(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'rootfs.tar'
            correct = b'\x7fELF\x02\x01\x01' + bytes(11) + (183).to_bytes(2, 'little')
            for binaries in [
                    [('lifecycle', correct), ('launcher', correct[:18] + (62).to_bytes(2, 'little'))],
                    [('lifecycle', correct)], [('lifecycle', correct), ('launcher', b'not ELF')],
                    [('lifecycle', correct), ('launcher', None)]]:
                with self.subTest(binaries=binaries):
                    with tarfile.open(archive, 'w') as stream:
                        for name, data in binaries:
                            member = tarfile.TarInfo('cnb/lifecycle/' + name)
                            if data is None:
                                member.type, member.linkname = tarfile.SYMTYPE, 'lifecycle'
                                stream.addfile(member)
                            else:
                                member.size = len(data)
                                stream.addfile(member, io.BytesIO(data))
                    with self.assertRaisesRegex(ValueError, 'lifecycle|ELF'):
                        release.verify_lifecycle_architecture(archive, 'arm64')

    def test_stable_versions_exclude_prerelease_and_floating_tags(self):
        self.assertEqual(release.latest_stable(['latest', '2', 'v2.4.0', '2.5.0-rc.1', '2.3.9']), 'v2.4.0')
        with self.assertRaises(ValueError):
            release.latest_stable(['latest', '1.0.0-rc.1'])

    def test_snapshot_id_is_order_independent_and_changes_with_dependencies(self):
        self.assertEqual(release.snapshot_id({'a': 1, 'b': 2}), release.snapshot_id({'b': 2, 'a': 1}))
        self.assertNotEqual(release.snapshot_id({'a': 1}), release.snapshot_id({'a': 2}))

    def test_defaults_keep_same_release_line_and_never_fallback_to_another_major(self):
        languages = {'nodejs': [{'version': '22.1.0'}, {'version': '22.2.0'}, {'version': '24.1.0'}]}
        self.assertEqual(release.apply_defaults(languages, {'nodejs': '22.0.0'})['nodejs'], [
            {'version': '22.1.0', 'default': False}, {'version': '22.2.0', 'default': True}, {'version': '24.1.0', 'default': False}])
        with self.assertRaisesRegex(ValueError, 'default'):
            release.apply_defaults({'java': [{'version': '21'}]}, {'java': '17'})

    def test_toml_roundtrip_preserves_order_and_versions(self):
        import tomllib
        document = {'buildpack': {'id': 'goodrain/pnpm-start', 'version': '1.2.3'},
                    'order': [{'group': [{'id': 'a/b', 'version': '2.0.0', 'optional': True}]}],
                    'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]}
        self.assertEqual(tomllib.loads(release.toml_text(document)), document)

    def test_archive_extraction_only_reads_buildpack_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'image.tar'
            with tarfile.open(archive, 'w') as out:
                for name in ['cnb/buildpacks/a/1.0/buildpack.toml', '../../outside', 'usr/bin/tool']:
                    data = b'api = "0.7"\n'
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    out.addfile(entry, io.BytesIO(data))
            with self.assertRaises(ValueError):
                release.extract_metadata(archive, Path(tmp) / 'root')
            self.assertFalse((Path(tmp) / 'outside').exists())

    def test_archive_extraction_maps_real_absolute_image_metadata_into_its_private_root(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive, destination = root / 'image.tar', root / 'metadata'
            # Actual Java 22.11.0 crane export begins with these absolute image
            # paths, including ordinary executable links outside our allowlist.
            members = [('/cnb/buildpacks/paketo-buildpacks_ca-certificates', tarfile.DIRTYPE, b''),
                       ('/cnb/buildpacks/paketo-buildpacks_ca-certificates/3.14.8/bin/build', tarfile.SYMTYPE, b''),
                       ('/cnb/buildpacks/paketo-buildpacks_ca-certificates/3.14.8/buildpack.toml', tarfile.REGTYPE, b'api = "0.7"\n'),
                       ('./cnb/order.toml', tarfile.REGTYPE, b'order = []\n'),
                       ('/cnb/lifecycle/lifecycle.toml', tarfile.REGTYPE, b'[api.platform]\nsupported = ["0.13"]\n'),
                       (r'usr/lib/systemd/system/system-systemd\x2dcryptsetup.slice', tarfile.REGTYPE, b'not metadata'),
                       ('/etc/fixture', tarfile.REGTYPE, b'not metadata')]
            with tarfile.open(archive, 'w') as stream:
                for name, kind, data in members:
                    member = tarfile.TarInfo(name)
                    member.type, member.size = kind, len(data)
                    if kind == tarfile.SYMTYPE:
                        member.linkname = '/outside-executable'
                    stream.addfile(member, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
            release.extract_metadata(archive, destination)
            actual = {str(path.relative_to(destination)): path.read_bytes() for path in destination.rglob('*') if path.is_file()}
            self.assertEqual(actual, {name.lstrip('/').removeprefix('./'): data for name, kind, data in members
                                     if name.endswith(('/buildpack.toml', '/order.toml', '/lifecycle.toml'))})
            self.assertFalse((destination / 'etc').exists())
            self.assertFalse((destination / 'usr').exists())
            self.assertFalse((destination / 'cnb/buildpacks/paketo-buildpacks_ca-certificates/3.14.8/bin').exists())

    def test_archive_metadata_path_rejects_traversal_and_metadata_links(self):
        for name, kind in [('/cnb/buildpacks/../outside/buildpack.toml', tarfile.REGTYPE),
                           ('cnb/buildpacks/a/../../outside/buildpack.toml', tarfile.REGTYPE),
                           (r'cnb/buildpacks/a\unsafe/1/buildpack.toml', tarfile.REGTYPE),
                           (r'usr/lib/systemd/system/../system-systemd\x2dcryptsetup.slice', tarfile.REGTYPE),
                           ('/cnb/buildpacks/a/1/buildpack.toml', tarfile.SYMTYPE),
                           ('cnb/buildpacks/a/1/buildpack.toml', tarfile.SYMTYPE),
                           ('/cnb/order.toml', tarfile.LNKTYPE)]:
            with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                archive, destination = root / 'image.tar', root / 'metadata'
                with tarfile.open(archive, 'w') as stream:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                        member.linkname = '/outside-metadata'
                    stream.addfile(member)
                with self.assertRaisesRegex(ValueError, 'unsafe path|metadata.*link'):
                    release.extract_metadata(archive, destination)
                self.assertFalse(destination.exists())

    def test_archive_metadata_cannot_follow_a_preexisting_destination_link(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive, destination, outside = root / 'image.tar', root / 'metadata', root / 'outside'
            outside.mkdir()
            destination.mkdir()
            (destination / 'cnb').symlink_to(outside, target_is_directory=True)
            with tarfile.open(archive, 'w') as stream:
                member = tarfile.TarInfo('/cnb/order.toml')
                data = b'order = []\n'
                member.size = len(data)
                stream.addfile(member, io.BytesIO(data))
            with self.assertRaisesRegex(ValueError, 'unsafe.*destination'):
                release.extract_metadata(archive, destination)
            self.assertFalse((outside / 'order.toml').exists())

    def test_rewrite_node_preserves_custom_pnpm_orders_and_pins_dependencies(self):
        recipe = {'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '1.0.0'},
                  'order': [{'group': [{'id': 'goodrain/pnpm-install', 'version': '1.0.0'}]}]}
        package = {'buildpack': {'uri': 'build/buildpack.tgz'}, 'dependencies': [{'uri': 'docker://docker.io/rainbond/pnpm-install:1.0.0'}]}
        pin = 'docker.io/test/pnpm-install:2.0.0@sha256:' + 'a' * 64
        result, config = release.rewrite_node(recipe, package, {'pnpm-install': {'version': '2.0.0', 'image': pin}}, '1.0.0-rb.1')
        self.assertEqual(result['order'][0]['group'][0]['id'], 'goodrain/pnpm-install')
        self.assertEqual(result['order'][0]['group'][0]['version'], '2.0.0')
        self.assertEqual(config['dependencies'][0]['uri'], 'docker://' + pin)
        self.assertEqual(config['buildpack']['uri'], '.')

    def test_packaging_rejects_source_escape_patterns_and_symlinks_before_pack(self):
        for case in ('parent-pattern', 'absolute-pattern', 'parent-directory-link',
                     'absolute-file-link', 'absolute-internal-link', 'relocated-link-escape',
                     'recipe-link', 'package-config-link'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source, outside = root / 'source', root / 'outside'
                source.mkdir()
                outside.mkdir()
                (outside / 'config.json').write_text('synthetic-host-boundary-sentinel')
                (source / 'bin').mkdir()
                (source / 'bin/run').write_text('local-executable-fixture')
                patterns = ['buildpack.toml', 'bin/*']
                if case == 'parent-pattern':
                    patterns.append('../outside/config.json')
                elif case == 'absolute-pattern':
                    patterns.append(str(outside / 'config.json'))
                elif case == 'parent-directory-link':
                    (source / 'bin/run').unlink()
                    (source / 'bin').rmdir()
                    (source / 'bin').symlink_to(outside, target_is_directory=True)
                elif case == 'absolute-file-link':
                    (source / 'bin/build').symlink_to(outside / 'config.json')
                elif case == 'absolute-internal-link':
                    (source / 'bin/build').symlink_to(source / 'bin/run')
                elif case == 'relocated-link-escape':
                    (source / 'bin/build').symlink_to('../../source/bin/run')
                recipe = {'buildpack': {'id': 'goodrain/pnpm-install', 'version': '1.0.0'},
                          'metadata': {'include-files': patterns}}
                config = {'buildpack': {'uri': '.'}}
                for name, data in [('buildpack.toml', recipe), ('package.toml', config)]:
                    (source / name).write_text(release.toml_text(data))
                if case in ('recipe-link', 'package-config-link'):
                    name = 'buildpack.toml' if case == 'recipe-link' else 'package.toml'
                    (source / name).rename(outside / name)
                    (source / name).symlink_to(outside / name)
                with patch.object(release, 'require_new_image'), patch.object(release, 'run') as command, \
                        patch.object(release, 'pin_image') as pin:
                    with self.assertRaisesRegex(ValueError, 'unsafe|outside|relative|contain|link'):
                        release.package_buildpack(source, 'localhost/review/pnpm:1', '1.0.1', expected_id='goodrain/pnpm-install')
                    command.assert_not_called()
                    pin.assert_not_called()

    def test_packaging_preserves_normal_internal_executable_links_in_private_staging(self):
        import tomllib
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source'
            binaries = source / 'linux/amd64/bin'
            binaries.mkdir(parents=True)
            (binaries / 'run').write_text('local-executable-fixture')
            (binaries / 'build').symlink_to('run')
            recipe = {'buildpack': {'id': 'goodrain/pnpm-install', 'version': '1.0.0'},
                      'metadata': {'include-files': ['buildpack.toml', 'linux/*/bin/*']}}
            (source / 'buildpack.toml').write_text(release.toml_text(recipe))
            (source / 'package.toml').write_text(release.toml_text({'buildpack': {'uri': '.'}, 'targets': [{'os': 'linux', 'arch': 'amd64'}]}))
            def package(command, cwd=None):
                staging = Path(cwd)
                link = staging / 'linux/amd64/bin/build'
                self.assertTrue(link.is_symlink())
                self.assertEqual(os.readlink(link), 'run')
                self.assertEqual(link.read_text(), 'local-executable-fixture')
                self.assertTrue(link.resolve().is_relative_to(staging.resolve()))
                self.assertEqual(tomllib.loads((staging / 'buildpack.toml').read_text())['buildpack']['version'], '1.0.1')
            with patch.object(release, 'require_new_image'), patch.object(release, 'run', side_effect=package) as command, \
                    patch.object(release, 'pin_image', return_value='pinned-result'):
                self.assertEqual(release.package_buildpack(source, 'localhost/review/pnpm:1', '1.0.1', expected_id='goodrain/pnpm-install'), 'pinned-result')
                command.assert_called_once()

    def test_pnpm_leaf_packages_cannot_add_unlocked_or_local_dependencies(self):
        for provider in ('goodrain/pnpm-install', 'goodrain/pnpm-start'):
            for dependency in ('file:///outside/buildpack.tgz', '../../outside/buildpack.tgz',
                               'docker://docker.io/example/buildpack:1@sha256:' + 'a' * 64):
                with self.subTest(provider=provider, dependency=dependency), tempfile.TemporaryDirectory() as folder:
                    source = Path(folder)
                    (source / 'buildpack.toml').write_text(release.toml_text({'buildpack': {'id': provider, 'version': '1.0.0'}}))
                    (source / 'package.toml').write_text(release.toml_text({'buildpack': {'uri': '.'}, 'dependencies': [{'uri': dependency}]}))
                    with patch.object(release, 'require_new_image'), patch.object(release, 'run') as command, patch.object(release, 'pin_image'):
                        with self.assertRaisesRegex(ValueError, 'leaf.*dependencies'):
                            release.package_buildpack(source, 'localhost/review/pnpm:1', '1.0.1', expected_id=provider)
                        command.assert_not_called()

    def test_packaging_cannot_disguise_a_leaf_as_a_composite_with_an_extra_pinned_dependency(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)
            (source / 'buildpack.toml').write_text(release.toml_text({
                'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '1.0.0'}}))
            (source / 'package.toml').write_text(release.toml_text({'buildpack': {'uri': '.'},
                'dependencies': [{'uri': 'docker://docker.io/example/unlocked:1@sha256:' + 'a' * 64}]}))
            with patch.object(release, 'require_new_image') as require, patch.object(release, 'run') as command:
                with self.assertRaisesRegex(ValueError, 'identity'):
                    release.package_buildpack(source, 'localhost/review/pnpm:1', '1.0.1', expected_id='goodrain/pnpm-install')
            require.assert_not_called()
            command.assert_not_called()

    def test_composite_dependency_set_must_match_the_callers_locked_uris_exactly(self):
        good = 'docker://docker.io/example/locked:1@sha256:' + 'a' * 64
        extra = 'docker://docker.io/example/unlocked:1@sha256:' + 'b' * 64
        for uris in ([], [good, extra], [good, good], [extra]):
            with self.subTest(uris=uris), tempfile.TemporaryDirectory() as folder:
                source = Path(folder)
                (source / 'buildpack.toml').write_text(release.toml_text({
                    'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '1.0.0'}}))
                (source / 'package.toml').write_text(release.toml_text({'buildpack': {'uri': '.'},
                    'dependencies': [{'uri': uri} for uri in uris]}))
                with patch.object(release, 'require_new_image') as require, patch.object(release, 'run') as command:
                    with self.assertRaisesRegex(ValueError, 'locked dependencies'):
                        release.package_buildpack(source, 'localhost/review/nodejs:1', '1.0.1',
                                                  expected_id='paketo-buildpacks/nodejs', allowed_dependencies=[good])
                require.assert_not_called()
                command.assert_not_called()

    def test_composite_packaging_requires_pinned_docker_dependencies(self):
        import tomllib
        good = 'docker://docker.io/example/buildpack:1@sha256:' + 'a' * 64
        for uri in (good, 'file:///outside/buildpack.tgz', '../outside/buildpack.tgz', 'docker://docker.io/example/buildpack:latest'):
            with self.subTest(uri=uri), tempfile.TemporaryDirectory() as folder:
                source = Path(folder)
                (source / 'buildpack.toml').write_text(release.toml_text({'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '1.0.0'}}))
                (source / 'package.toml').write_text(release.toml_text({'buildpack': {'uri': '.'}, 'dependencies': [{'uri': uri}]}))
                def package(command, cwd=None):
                    self.assertEqual(tomllib.loads((Path(cwd) / 'package.toml').read_text())['dependencies'], [{'uri': good}])
                with patch.object(release, 'require_new_image'), patch.object(release, 'run', side_effect=package) as command, patch.object(release, 'pin_image'):
                    if uri == good:
                        release.package_buildpack(source, 'localhost/review/nodejs:1', '1.0.1', expected_id='paketo-buildpacks/nodejs', allowed_dependencies=[good])
                        command.assert_called_once()
                    else:
                        with self.assertRaisesRegex(ValueError, 'dependencies.*pinned'):
                            release.package_buildpack(source, 'localhost/review/nodejs:1', '1.0.1', expected_id='paketo-buildpacks/nodejs', allowed_dependencies=[good])
                        command.assert_not_called()

    def test_pnpm_metadata_contract_updates_only_declared_configuration(self):
        import copy
        import inventory
        import tomllib
        pnpm = {'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128}
        document = {'api': '0.7', 'buildpack': {'id': 'goodrain/pnpm-install', 'version': '2.3.3'},
                    'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}],
                    'metadata': {'include-files': ['buildpack.toml', 'linux/*/bin/*'],
                                 'default-versions': {'pnpm': '10.8.1', 'other': '1.0.0'},
                                 'dependencies': [{'id': 'other', 'opaque': 'preserved'}, {'id': 'pnpm', 'version': '10.8.1'}]}}
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source'
            source.mkdir()
            path = source / 'buildpack.toml'
            path.write_text(release.toml_text(document))
            code = source / 'build.go'
            original_code = b'package pnpminstall\n// committed metadata reader must remain unchanged\n'
            code.write_bytes(original_code)
            release.configure_pnpm_metadata(source, pnpm)
            updated = tomllib.loads(path.read_text())
            self.assertEqual(updated['metadata']['default-versions'], {'pnpm': '10.9.1', 'other': '1.0.0'})
            actual_dependency = next(item for item in updated['metadata']['dependencies'] if item['id'] == 'pnpm')
            self.assertEqual(actual_dependency, {'id': 'pnpm', **pnpm, 'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]})
            self.assertEqual(updated['metadata']['dependencies'][0], document['metadata']['dependencies'][0])
            self.assertEqual(updated['metadata']['include-files'], document['metadata']['include-files'])
            self.assertEqual(updated['buildpack'], document['buildpack'])
            self.assertEqual(code.read_bytes(), original_code)
            roots = {}
            for arch in ('amd64', 'arm64'):
                root = Path(folder) / arch
                config = root / 'cnb/buildpacks/goodrain_pnpm-install/2.3.3/buildpack.toml'
                config.parent.mkdir(parents=True)
                # Keep the real PNPM record only for the completed-image fixture.
                runtime_metadata = copy.deepcopy(updated)
                runtime_metadata['metadata']['dependencies'] = [actual_dependency]
                config.write_text(release.toml_text(runtime_metadata))
                (root / 'cnb/order.toml').write_text(release.toml_text({
                    'order': [{'group': [{'id': 'goodrain/pnpm-install', 'version': '2.3.3'}]}]}))
                roots[arch] = root
            manifest = inventory.inspect_roots(roots)
            release.validate_pnpm_inventory(manifest, pnpm)
            self.assertEqual(len(manifest['artifacts']), 1)
            self.assertEqual(manifest['artifacts'][0]['architectures'], ['amd64', 'arm64'])

    def test_pnpm_metadata_contract_rejects_old_or_ambiguous_forks_before_writes(self):
        import copy
        pnpm = {'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128}
        baseline = {'buildpack': {'id': 'goodrain/pnpm-install', 'version': '2.3.3'},
                    'metadata': {'default-versions': {'pnpm': '10.8.1'}, 'dependencies': [{'id': 'pnpm'}]}}
        for invalid in ('missing-default', 'missing-dependency', 'duplicate', 'wrong-provider', 'bad-lock-uri', 'bad-lock-checksum'):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as folder:
                document, lock = copy.deepcopy(baseline), dict(pnpm)
                if invalid == 'missing-default':
                    del document['metadata']['default-versions']
                elif invalid == 'missing-dependency':
                    document['metadata']['dependencies'] = []
                elif invalid == 'duplicate':
                    document['metadata']['dependencies'].append({'id': 'pnpm'})
                elif invalid == 'wrong-provider':
                    document['buildpack']['id'] = 'other/provider'
                elif invalid == 'bad-lock-uri':
                    lock['uri'] = 'https://example.invalid/pnpm.tgz'
                else:
                    lock['checksum'] = 'sha512:invalid'
                path = Path(folder) / 'buildpack.toml'
                original = release.toml_text(document)
                path.write_text(original)
                with self.assertRaises(ValueError):
                    release.configure_pnpm_metadata(Path(folder), lock)
                self.assertEqual(path.read_text(), original)

    def test_finished_pnpm_inventory_must_match_the_lock_exactly(self):
        import copy
        pnpm = {'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128}
        artifact = {'id': 'pnpm', **pnpm, 'sha256': '', 'path': 'pnpm/-/pnpm-10.9.1.tgz',
                    'architectures': ['amd64', 'arm64'], 'buildpack': 'goodrain/pnpm-install@2.3.3-rainbond.fixture'}
        manifest = {'artifacts': [artifact], 'buildpacks': [{'id': 'goodrain/pnpm-install', 'version': '2.3.3-rainbond.fixture', 'arch': arch} for arch in ('amd64', 'arm64')]}
        release.validate_pnpm_inventory(manifest, pnpm)
        for invalid in ('missing', 'duplicate', 'version', 'uri', 'checksum', 'architecture', 'provider', 'missing-provider-arch'):
            with self.subTest(invalid=invalid):
                altered = copy.deepcopy(manifest)
                if invalid == 'missing':
                    altered['artifacts'] = []
                elif invalid == 'duplicate':
                    altered['artifacts'].append(dict(artifact))
                elif invalid == 'architecture':
                    altered['artifacts'][0]['architectures'] = ['amd64']
                elif invalid == 'provider':
                    altered['artifacts'][0]['buildpack'] = 'other/provider@1.0.0'
                elif invalid == 'missing-provider-arch':
                    altered['buildpacks'].pop()
                else:
                    altered['artifacts'][0][invalid] += '-mismatch'
                with self.assertRaises(ValueError):
                    release.validate_pnpm_inventory(altered, pnpm)

    def test_manifest_gate_rejects_missing_packages_and_tampered_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'recipe').write_text('fixed')
            manifest = {'schema_version': 1, 'release': 'v6.10.0-release', 'snapshot': '123456789abcdef0',
                        'sources': {}, 'images': {}, 'languages': {}, 'nginx_buildpack_version': '1.3.8',
                        'generated_files': {'recipe': hashlib.sha256(b'fixed').hexdigest()}, 'packages': []}
            with self.assertRaisesRegex(ValueError, 'packages'):
                release.verify_prepared(manifest, root, 'v6.10.0-release')

    def test_upload_reuses_identical_objects_but_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'artifact'
            source.write_bytes(b'new')
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                if args[1] == 'stat':
                    return '{}'
                if args[1] == 'cp' and args[2].startswith('tos://'):
                    Path(args[3]).write_bytes(b'old')
                return ''
            with patch.object(release, 'run', run):
                with self.assertRaisesRegex(ValueError, 'overwrite'):
                    release.upload_verified(source, 'tos://test/releases/abc/file', 'tosutil')
            self.assertFalse(any(c[1] == 'cp' and c[2] == str(source) for c in calls))

    def test_tos_stat_http404_formats_allow_new_object_upload_and_readback(self):
        formats = [
            'Error: Http status [404]',
            'Error: Http status code [404]',
            'tos: unexpected status code error: StatusCode=404, ExpectedCodes=[200]',
            'tos.UnexpectedStatusCodeError{StatusCode:404, ExpectedCodes:[200]}',
            'HTTP/1.1 404 Not Found',
            'StatusCode=404, Code=NoSuchKey',
        ]
        for message in formats:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'artifact'
                source.write_bytes(b'verified content')
                calls = []
                def command(args):
                    calls.append(args)
                    if args[1] == 'stat':
                        raise subprocess.CalledProcessError(6, args, output=message, stderr=None)
                    if args[1] == 'cp' and str(args[2]).startswith('tos://'):
                        Path(args[3]).write_bytes(source.read_bytes())
                    return ''
                with patch.object(release, 'run', command):
                    release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')
                self.assertEqual([args[1] for args in calls], ['stat', 'cp', 'cp'])
                self.assertEqual(calls[1][2], source)
                self.assertEqual(calls[1][3], calls[2][2])

    def test_tos_stat_failure_never_guesses_absence_from_exit_code_or_url(self):
        failures = [
            (6, '', ''),
            (6, 'command failed', ''),
            (6, 'Http status [403]', ''),
            (6, 'StatusCode=503, Code=ServiceUnavailable', ''),
            (6, 'StatusCode=404, Code=NoSuchBucket', ''),
            (6, 'StatusCode=404, Code=AccessDenied', ''),
            (6, 'StatusCode=404\nHttp status [403]', ''),
            (6, 'connection refused https://example.invalid/StatusCode=404', ''),
            (6, 'connection refused https://example.invalid/?StatusCode=404', ''),
            (6, 'AccessDenied: tos://bucket/NoSuchKey', ''),
            (6, 'Http status [4040]', ''),
            (5, 'configuration initialization failed', 'StatusCode=404'),
        ]
        for code, stdout, stderr in failures:
            with self.subTest(code=code, stdout=stdout, stderr=stderr), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'artifact'
                source.write_bytes(b'artifact')
                error = subprocess.CalledProcessError(code, ['tosutil', 'stat'], output=stdout, stderr=stderr)
                with patch.object(release, 'run', side_effect=error) as command:
                    with self.assertRaises(subprocess.CalledProcessError):
                        release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')
                self.assertEqual(command.call_count, 1)

    def test_tos_new_object_upload_still_rejects_bad_readback(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'artifact'
            source.write_bytes(b'expected')
            def command(args):
                if args[1] == 'stat':
                    raise subprocess.CalledProcessError(6, args, output='', stderr='StatusCode=404')
                if args[1] == 'cp' and str(args[2]).startswith('tos://'):
                    Path(args[3]).write_bytes(b'corrupted')
                return ''
            with patch.object(release, 'run', command):
                with self.assertRaisesRegex(ValueError, 'readback checksum'):
                    release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')

    def test_cli_dispatches_readonly_and_preparation_phases_without_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'release.json'
            manifest.write_text('{}')
            cases = [
                ('resolve', ['--release', 'v6.10.0-release', '--registry', 'example.com/rainbond', '--public-base', 'https://example.com/cnb', '--output', str(manifest)]),
                ('build', ['--lock', str(manifest), '--work-dir', tmp, '--output', str(manifest), '--build-id', '123.1']),
                ('finalize', ['--manifest', str(manifest), '--repo', tmp]),
                ('summary', ['--manifest', str(manifest), '--output', str(manifest)]),
                ('publish', ['--manifest', str(manifest), '--work-dir', tmp, '--prefix', 'tos://bucket/cnb', '--tosutil', 'tosutil', '--resources-only']),
                ('verify', ['--manifest', str(manifest), '--repo', tmp, '--release', 'v6.10.0-release'])]
            for command, options in cases:
                target = 'verify_prepared' if command == 'verify' else command
                with self.subTest(command=command), patch.object(release, target) as called, patch('sys.argv', ['release.py', command, *options]):
                    release.main()
                    called.assert_called_once()
            with patch.object(release, 'resolve', side_effect=ValueError('bad release')), patch('sys.argv', ['release.py', 'resolve', *cases[0][1]]), patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    release.main()

    def test_summary_explains_removed_versions_and_application_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = {'release': 'v6.10.0-release', 'snapshot': 'a' * 16, 'nginx_buildpack_version': '1.3.8',
                       'languages': {'java': [{'version': '17', 'default': True}, {'version': '21', 'default': False}]}}
            release.write_json(root / 'current.json', current)
            release.write_json(root / 'previous.json', {'languages': {'java': [{'version': '13', 'default': True}]}})
            release.summary(SimpleNamespace(manifest=root / 'current.json', previous=root / 'previous.json', output=root / 'summary.md'))
            output = (root / 'summary.md').read_text()
            self.assertIn('| java | 17, 21 | 17, 21 | 13 | 17 |', output)
            self.assertIn('rebuild and deployment', output)

    def test_request_json_http_failure_reports_only_safe_endpoint_and_status(self):
        import contextlib
        import traceback
        import urllib.error
        url = 'https://user-placeholder:credential-placeholder@registry.npmjs.org/pnpm/latest-10?token=query-placeholder'
        failure = urllib.error.HTTPError(url, 403, 'response-reason-placeholder', {'X-Private': 'response-header-placeholder'}, io.BytesIO(b'response-body-placeholder'))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {'GH_TOKEN': 'auth-placeholder'}, clear=True), patch('release.urllib.request.urlopen', side_effect=failure), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(ValueError) as raised:
                release.request_json(url)
        output = str(raised.exception) + stdout.getvalue() + stderr.getvalue() + ''.join(traceback.format_exception(raised.exception))
        self.assertIn('HTTP 403', output)
        self.assertIn('registry.npmjs.org/pnpm/latest-10', output)
        for private in ('user-placeholder', 'credential-placeholder', 'query-placeholder', 'response-reason-placeholder', 'response-header-placeholder', 'response-body-placeholder', 'auth-placeholder', '?token='):
            self.assertNotIn(private, output)
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertTrue(failure.fp.closed)

    def test_request_json_auth_is_limited_to_https_github_including_redirects(self):
        calls, handlers = [], []
        def opened(request, **kwargs):
            calls.append(request)
            return io.BytesIO(b'{"ok": true}')
        def opener(handler):
            handlers.append(handler)
            return SimpleNamespace(open=opened)
        urls = ('https://api.github.com/repos/goodrain/rainbond',
                'https://go.dev/dl/?mode=json', 'http://api.github.com/repos/goodrain/rainbond',
                'https://api.github.com.example.invalid/repos/test',
                'https://user-placeholder:credential-placeholder@api.github.com/repos/test')
        with patch.dict(os.environ, {'GH_TOKEN': 'auth-placeholder'}, clear=True), patch('release.urllib.request.urlopen', side_effect=opened), patch('release.urllib.request.build_opener', side_effect=opener):
            for url in urls:
                self.assertEqual(release.request_json(url), {'ok': True})
        self.assertEqual(calls[0].get_header('Authorization'), 'Bearer auth-placeholder')
        self.assertTrue(all(request.get_header('Authorization') is None for request in calls[1:]))
        self.assertTrue(all(request.get_header('Accept') == 'application/json' for request in calls))
        self.assertEqual(len(handlers), 1)
        handler = handlers[0]
        for target in ('https://registry.npmjs.org/redirect', 'http://api.github.com/redirect'):
            redirected = handler.redirect_request(calls[0], None, 302, 'Found', {}, target)
            self.assertIsNone(redirected.get_header('Authorization'))
        same = handler.redirect_request(calls[0], None, 302, 'Found', {}, 'https://api.github.com/renamed')
        self.assertEqual(same.get_header('Authorization'), 'Bearer auth-placeholder')

    def test_public_scanner_release_discovery_does_not_send_a_github_token(self):
        endpoint = 'https://api.github.com/repos/aquasecurity/trivy/releases/latest'
        response = {'tag_name': 'v0.77.0', 'prerelease': False, 'draft': False}
        with patch.dict(os.environ, {'GH_TOKEN': 'auth-placeholder'}, clear=True), \
                patch('release.urllib.request.urlopen', return_value=io.BytesIO(json.dumps(response).encode())) as opened, \
                patch('release.urllib.request.build_opener') as authenticated:
            self.assertEqual(release.stable_release('aquasecurity/trivy', github_auth=False), 'v0.77.0')
        self.assertEqual(opened.call_args.args[0].full_url, endpoint)
        self.assertIsNone(opened.call_args.args[0].get_header('Authorization'))
        authenticated.assert_not_called()

    def test_public_scanner_release_discovery_still_rejects_nonstable_releases(self):
        cases = ({'tag_name': 'v0.77.0', 'draft': True},
                 {'tag_name': 'v0.78.0-rc.1', 'prerelease': True},
                 {'tag_name': 'v0.78.0-rc.1'}, {'tag_name': 'latest'})
        for response in cases:
            with self.subTest(response=response), patch.object(release, 'request_json', return_value=response) as request:
                with self.assertRaises(ValueError):
                    release.stable_release('aquasecurity/trivy', github_auth=False)
                request.assert_called_once_with('https://api.github.com/repos/aquasecurity/trivy/releases/latest', github_auth=False)

    def test_github_release_discovery_does_not_retry_http_errors_anonymously(self):
        import urllib.error
        for github_auth in (True, False):
            for status in (403, 404, 429):
                endpoint = ('https://api.github.com/repos/private-owner/private-repo/releases/latest'
                            if github_auth else 'https://api.github.com/repos/aquasecurity/trivy/releases/latest')
                failure = urllib.error.HTTPError(endpoint, status, 'private-response-placeholder', {}, io.BytesIO(b'private-body-placeholder'))
                with self.subTest(github_auth=github_auth, status=status), \
                        patch.dict(os.environ, {'GH_TOKEN': 'auth-placeholder'}, clear=True), \
                        patch('release.urllib.request.urlopen', side_effect=failure) as anonymous, \
                        patch('release.urllib.request.build_opener', return_value=SimpleNamespace(open=Mock(side_effect=failure))) as authenticated:
                    with self.assertRaisesRegex(ValueError, f'HTTP {status}'):
                        release.stable_release('private-owner/private-repo' if github_auth else 'aquasecurity/trivy', github_auth=github_auth)
                if github_auth:
                    authenticated.assert_called_once()
                    authenticated.return_value.open.assert_called_once()
                    request = authenticated.return_value.open.call_args.args[0]
                    self.assertEqual(request.get_header('Authorization'), 'Bearer auth-placeholder')
                    anonymous.assert_not_called()
                else:
                    anonymous.assert_called_once()
                    self.assertIsNone(anonymous.call_args.args[0].get_header('Authorization'))
                    authenticated.assert_not_called()

    def test_external_commands_keep_arguments_separate_and_surface_failure(self):
        with patch('release.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='result\n', stderr='')) as command:
            self.assertEqual(release.run(['tool', 'one argument']), 'result')
            self.assertEqual(command.call_args.args[0], ['tool', 'one argument'])
        with patch('release.subprocess.run', return_value=SimpleNamespace(returncode=1, stdout='', stderr='failure')):
            with self.assertRaises(subprocess.CalledProcessError):
                release.run(['tool'])
        with patch.dict(os.environ, {}, clear=True), patch('release.urllib.request.urlopen', return_value=io.BytesIO(b'{"ok":true}')):
            self.assertEqual(release.request_json('https://api.github.com/repos/goodrain/test'), {'ok': True})


    def test_tool_contract_separates_module_root_and_main_package(self):
        tools = {
            'pack': {'module': 'github.com/buildpacks/pack', 'module_root': 'github.com/buildpacks/pack', 'package': '.'},
            'crane': {'module': 'github.com/google/go-containerregistry/cmd/crane', 'module_root': 'github.com/google/go-containerregistry', 'package': './cmd/crane'},
            'govulncheck': {'module': 'golang.org/x/vuln/cmd/govulncheck', 'module_root': 'golang.org/x/vuln', 'package': './cmd/govulncheck'},
        }
        for name, tool in tools.items():
            with self.subTest(tool=name):
                self.assertEqual(release.tool_module(tool), (tool['module_root'], tool['package']))
        for invalid in (
            {'module': 'github.com/buildpacks/pack/cmd/pack'},
            {**tools['pack'], 'package': '../outside'},
            {**tools['pack'], 'module': 'github.com/other/unlocked'},
            {**tools['pack'], 'version_symbol': 'unlocked/pkg.Version'},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                release.tool_module(invalid)

    def test_install_tools_respects_verified_source_replaces_and_official_version_symbol(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'verified-pack-source'
            source.mkdir()
            original = 'module github.com/buildpacks/pack\nreplace example.com/library => example.com/library v1.3.2\n'
            (source / 'go.mod').write_text(original)
            tool = {'module': 'github.com/buildpacks/pack', 'module_root': 'github.com/buildpacks/pack',
                    'package': '.', 'install_from_source': True, 'version': 'v0.40.11', 'version_symbol': 'github.com/buildpacks/pack/pkg/client.Version'}
            lock_path = root / 'lock.json'
            release.write_json(lock_path, {'tools': {'pack': tool}})
            commands = []
            def run(command, *, cwd=None, env=None):
                commands.append(command)
                self.assertEqual(env['GOSUMDB'], 'sum.golang.org')
                self.assertEqual(env['GOPROXY'], 'https://proxy.golang.org')
                self.assertEqual(env['GONOSUMDB'], '')
                self.assertEqual(env['GOPRIVATE'], '')
                self.assertEqual(env['GOWORK'], 'off')
                if command[:4] == ['go', 'mod', 'download', '-json']:
                    self.assertEqual(command[4], 'github.com/buildpacks/pack@v0.40.11')
                    return json.dumps({'Path': tool['module_root'], 'Version': tool['version'], 'Dir': str(source), 'Sum': 'h1:' + 'a' * 43 + '='})
                self.assertEqual(cwd, source)
                self.assertEqual(command, ['go', 'install', '-mod=readonly', '-trimpath', '-ldflags',
                                          '-X github.com/buildpacks/pack/pkg/client.Version=0.40.11', '.'])
                self.assertEqual((source / 'go.mod').read_text(), original)
                return ''
            with patch.object(release, 'run', run), patch.dict(os.environ, {'GOSUMDB': 'off', 'GOPRIVATE': '*'}):
                release.install_tools(SimpleNamespace(lock=lock_path, tools=['pack']))
            self.assertEqual(len(commands), 2)
            self.assertEqual((source / 'go.mod').read_text(), original)

    def test_standard_go_tools_keep_versioned_executable_module_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tool = {'module': 'github.com/google/go-containerregistry/cmd/crane',
                    'module_root': 'github.com/google/go-containerregistry', 'package': './cmd/crane', 'version': 'v0.22.1'}
            lock_path = root / 'lock.json'
            release.write_json(lock_path, {'tools': {'crane': tool}})
            with patch.object(release, 'run', return_value='') as run:
                release.install_tools(SimpleNamespace(lock=lock_path, tools=['crane']))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ['go', 'install', tool['module'] + '@v0.22.1'])
            self.assertEqual(run.call_args.kwargs['env']['GOSUMDB'], 'sum.golang.org')

    def test_install_tools_does_not_build_unverified_or_different_module(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'module'
            source.mkdir()
            tool = {'module': 'github.com/buildpacks/pack', 'module_root': 'github.com/buildpacks/pack', 'package': '.', 'install_from_source': True, 'version': 'v0.40.11'}
            lock_path = root / 'lock.json'
            release.write_json(lock_path, {'tools': {'pack': tool}})
            valid = {'Path': tool['module_root'], 'Version': tool['version'], 'Dir': str(source), 'Sum': 'h1:' + 'a' * 43 + '='}
            for field, value in [('Path', 'github.com/other/module'), ('Version', 'v0.40.10'), ('Dir', str(root / 'missing')), ('Sum', ''), ('Error', 'checksum mismatch')]:
                with self.subTest(field=field), patch.object(release, 'run', return_value=json.dumps({**valid, field: value})) as run:
                    with self.assertRaises(ValueError):
                        release.install_tools(SimpleNamespace(lock=lock_path, tools=['pack']))
                    self.assertEqual(run.call_count, 1)
            with patch.object(release, 'run', side_effect=subprocess.CalledProcessError(1, ['go'])) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    release.install_tools(SimpleNamespace(lock=lock_path, tools=['pack']))
                self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()

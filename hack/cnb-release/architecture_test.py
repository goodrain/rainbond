"""Architecture discovery is strict for Noble and truthful for upstream PHP."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import inventory
from inventory_test import base_root, dep, write_pack, write_order
import release


# capability_id: rainbond.release.cnb-architectures
class ArchitectureTests(unittest.TestCase):
    def run_image(self, manifest, config=None, required=('amd64', 'arm64')):
        def run(command, **kwargs):
            if command[:2] == ['crane', 'digest']:
                return 'sha256:' + 'a' * 64
            if command[:2] == ['crane', 'manifest']:
                return json.dumps(manifest)
            if command[:2] == ['crane', 'config']:
                return json.dumps(config or {})
            raise AssertionError('unexpected registry command ' + str(command))
        with patch.object(release, 'run', run):
            image = release.pin_image('docker.io/paketobuildpacks/builder-jammy-full:0.3.725', required_architectures=required)
            return image, release.image_architectures(image)

    def test_single_manifest_php_requires_actual_linux_amd64_config(self):
        single = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json', 'config': {}, 'layers': []}
        image, architectures = self.run_image(single, {'os': 'linux', 'architecture': 'amd64'}, required=('amd64',))
        self.assertTrue(image.endswith('@sha256:' + 'a' * 64))
        self.assertEqual(architectures, ['amd64'])
        with self.assertRaisesRegex(ValueError, 'arm64|both'):
            self.run_image(single, {'os': 'linux', 'architecture': 'amd64'})
        for config in ({'architecture': 'amd64'}, {'os': 'windows', 'architecture': 'amd64'}, {'os': 'linux', 'architecture': 'arm64'}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.run_image(single, config, required=('amd64',))

    def test_index_does_not_invent_missing_architectures(self):
        index = {'manifests': [{'platform': {'os': 'linux', 'architecture': 'amd64'}},
                               {'platform': {'os': 'unknown', 'architecture': 'unknown'}}]}
        _, architectures = self.run_image(index, required=('amd64',))
        self.assertEqual(architectures, ['amd64'])
        with self.assertRaisesRegex(ValueError, 'arm64|both'):
            self.run_image(index)
        index['manifests'].append({'platform': {'os': 'linux', 'architecture': 'arm64'}})
        self.assertEqual(self.run_image(index)[1], ['amd64', 'arm64'])

    def test_latest_php_stays_latest_without_falling_back_to_old_dual_arch(self):
        single = {'schemaVersion': 2, 'config': {}, 'layers': []}
        def run(command, **kwargs):
            if command[:2] == ['crane', 'ls']:
                return '0.3.613\n0.3.725\n0.3.999-rc.1\nlatest'
            if command[:2] == ['crane', 'digest']:
                self.assertIn(':0.3.725', command[2])
                return 'sha256:' + 'a' * 64
            if command[:2] == ['crane', 'manifest']:
                return json.dumps(single)
            if command[:2] == ['crane', 'config']:
                return json.dumps({'os': 'linux', 'architecture': 'amd64'})
            raise AssertionError(str(command))
        with patch.object(release, 'run', run):
            selected = release.latest_image('docker.io/paketobuildpacks/builder-jammy-full', required_architectures=('amd64',))
        self.assertEqual(selected['version'], '0.3.725')
        self.assertEqual(selected['architectures'], ['amd64'])

    def test_summary_states_php_single_architecture_without_claiming_arm_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = {'release': 'v6.11.1-release', 'snapshot': 'a' * 16, 'nginx_buildpack_version': '1.3.8',
                        'languages': {'java': [{'version': '17', 'default': True}], 'php': [{'version': '8.3', 'default': True}]},
                        'language_architectures': {'java': ['amd64', 'arm64'], 'php': ['amd64']}}
            release.write_json(root / 'manifest.json', manifest)
            release.summary(SimpleNamespace(manifest=root / 'manifest.json', previous=None, output=root / 'summary.md'))
            text = (root / 'summary.md').read_text()
            self.assertIn('| php | amd64 |', text)
            self.assertIn('| java | amd64, arm64 |', text)
            self.assertNotIn('arm64 for Java, Go, Python, .NET, PHP', text)

    def test_php_copy_preserves_required_architecture_constraint(self):
        source = 'registry.example.com/php:1@sha256:' + 'a' * 64
        target = 'registry.example.com/php:2'
        def run(command, **kwargs):
            if command[:2] == ['crane', 'digest']:
                raise subprocess.CalledProcessError(1, command, output='', stderr='MANIFEST_UNKNOWN')
            return ''
        with patch.object(release, 'run', run), patch.object(release, 'pin_image', return_value=source) as pin:
            release.copy_image(source, target, required_architectures=('amd64',))
        self.assertEqual(set(pin.call_args.kwargs['required_architectures']), {'amd64'})

    def test_php_roots_scope_only_php_and_never_claim_arm64_php(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for arch in ('amd64', 'arm64'):
                base_root(root / arch, arch)
            php = root / 'php-amd64'
            write_pack(php, 'paketo-buildpacks/php-dist', '3.0', [dep('php', '8.3.11', arch='amd64', stack='io.buildpacks.stacks.jammy')])
            # Unrelated PHP-stack leaves must never contaminate Noble Java/Node catalogs.
            write_pack(php, 'paketo-buildpacks/node-engine', '0.1', [dep('node', '99.0.0', arch='amd64')])
            write_pack(php, 'paketo-buildpacks/php', '1.0', children=[
                ('paketo-buildpacks/php-dist', '3.0'), ('paketo-buildpacks/node-engine', '0.1')])
            write_order(php, [('paketo-buildpacks/php', '1.0')])
            result = inventory.inspect_roots({'amd64': root / 'amd64', 'arm64': root / 'arm64', 'amd64-php': php})
            self.assertEqual(result['language_architectures']['php'], ['amd64'])
            self.assertEqual(result['language_architectures']['nodejs'], ['amd64', 'arm64'])
            self.assertNotIn('99.0.0', [row['version'] for row in result['languages']['nodejs']])
            self.assertEqual([row['version'] for row in result['languages']['php']], ['8.3'])
            self.assertTrue(any(row['version'] == '99.0.0' for row in result['artifacts']))


if __name__ == '__main__':
    unittest.main()

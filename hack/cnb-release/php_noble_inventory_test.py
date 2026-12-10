"""PHP capabilities come from finished Noble order and runtime metadata, without images."""
from pathlib import Path
import tempfile
import unittest

import inventory
from inventory_test import append_order, base_root, dep, write_order, write_pack


# capability_id: rainbond.release.cnb-php-noble-inventory
class NoblePHPInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def php(self, root, arch='amd64', versions=('8.3.11', '8.4.1'), *, default='8.4.*', primary=True):
        write_pack(root, 'paketo-buildpacks/php-dist', '3.0.0',
                   [dep('php', version, arch=arch, stack='io.buildpacks.stacks.noble') for version in versions]
                   + [dep('php', '7.4.33', arch=arch, stack='io.buildpacks.stacks.jammy')])
        runtime = root / 'cnb/buildpacks/paketo-buildpacks_php-dist/3.0.0/buildpack.toml'
        with runtime.open('a') as stream:
            stream.write('\n[metadata.default-versions]\nphp = ' + repr(default) + '\n')
        write_pack(root, 'paketo-buildpacks/composer', '1.0.0',
                   [dep('composer', '2.8.4', arch='*', path='composer/2.8.4.phar')])
        write_pack(root, 'paketo-buildpacks/node-engine', '7.0.0', [dep('node', '18.20.8', arch=arch)])
        write_pack(root, 'paketo-buildpacks/php', '1.0.0', children=[
            ('paketo-buildpacks/php-dist', '3.0.0'), ('paketo-buildpacks/composer', '1.0.0'),
            ('paketo-buildpacks/node-engine', '7.0.0')])
        if primary:
            append_order(root, 'paketo-buildpacks/php', '1.0.0')

    def test_noble_primary_php_and_composer_share_builder_without_changing_node(self):
        roots = {}
        for arch in ('amd64', 'arm64'):
            root = self.root / arch
            base_root(root, arch)
            self.php(root, arch)
            roots[arch] = root
        result = inventory.inspect_roots(roots)
        self.assertEqual(result['languages']['php'], [{'version': '8.3', 'default': False}, {'version': '8.4', 'default': True}])
        self.assertEqual(result['language_architectures']['php'], ['amd64', 'arm64'])
        self.assertEqual([row['version'] for row in result['languages']['nodejs']], ['22.22.0', '24.13.0'])
        composer = [row for row in result['artifacts'] if row['id'] == 'composer']
        self.assertEqual(len(composer), 1)
        self.assertEqual(composer[0]['architectures'], ['amd64', 'arm64'])
        self.assertNotIn('7.4.33', result['raw_dependency_versions']['php'])

    def test_php_versions_intersect_actual_noble_runtime_architectures(self):
        roots = {}
        for arch, versions in [('amd64', ('8.3.11', '8.4.1')), ('arm64', ('8.3.11',))]:
            root = self.root / arch
            base_root(root, arch)
            self.php(root, arch, versions, default='8.3.*')
            roots[arch] = root
        result = inventory.inspect_roots(roots)
        self.assertEqual(result['languages']['php'], [{'version': '8.3', 'default': True}])
        self.assertEqual(result['raw_dependency_versions']['php'], ['8.3.11'])
        self.assertEqual(result['language_architectures']['php'], ['amd64', 'arm64'])

    def test_one_child_does_not_claim_php_from_other_child_or_run_architecture(self):
        for arch in ('amd64', 'arm64'):
            root = self.root / arch
            base_root(root, arch)
            self.php(root, 'amd64')
        result = inventory.inspect_roots({'arm64': self.root / 'arm64'})
        self.assertEqual(result['languages']['php'], [])
        self.assertEqual(result['language_architectures']['php'], [])
        combined = inventory.inspect_roots({arch: self.root / arch for arch in ('amd64', 'arm64')})
        self.assertEqual(combined['languages']['php'], [])

    def test_php_requires_primary_order_and_all_referenced_dependencies(self):
        base_root(self.root)
        self.php(self.root, primary=False)
        result = inventory.inspect_roots({'amd64': self.root})
        self.assertEqual(result['languages']['php'], [])
        append_order(self.root, 'paketo-buildpacks/php', '1.0.0')
        (self.root / 'cnb/buildpacks/paketo-buildpacks_composer/1.0.0/buildpack.toml').unlink()
        with self.assertRaisesRegex(ValueError, 'referenced buildpack is absent'):
            inventory.inspect_roots({'amd64': self.root})

    def test_reachable_php_runtime_without_primary_php_cannot_define_catalog(self):
        base_root(self.root)
        self.php(self.root, primary=False)
        append_order(self.root, 'paketo-buildpacks/php-dist', '3.0.0')
        with self.assertRaisesRegex(ValueError, 'primary php composite is absent'):
            inventory.inspect_roots({'amd64': self.root})

    def test_php_composite_target_is_required_even_when_leaf_matches(self):
        base_root(self.root, 'arm64')
        self.php(self.root, 'arm64')
        composite = self.root / 'cnb/buildpacks/paketo-buildpacks_php/1.0.0/buildpack.toml'
        composite.write_text(composite.read_text().replace("[[targets]]\nos = 'linux'\narch = 'arm64'", ''))
        result = inventory.inspect_roots({'arm64': self.root})
        self.assertEqual(result['languages']['php'], [])
        self.assertEqual(result['language_architectures']['php'], [])

    def test_unavailable_metadata_default_does_not_select_another_php_major(self):
        base_root(self.root)
        self.php(self.root, default='9.*')
        result = inventory.inspect_roots({'amd64': self.root})
        self.assertEqual([row['version'] for row in result['languages']['php']], ['8.3', '8.4'])
        self.assertFalse(any(row['default'] for row in result['languages']['php']))

    def test_legacy_php_roots_are_explicit_compatibility_authority(self):
        base_root(self.root / 'noble')
        self.php(self.root / 'noble')
        legacy = self.root / 'legacy'
        write_pack(legacy, 'paketo-buildpacks/php-dist', '2.0.0',
                   [dep('php', '8.2.22', stack='io.buildpacks.stacks.jammy')])
        write_pack(legacy, 'paketo-buildpacks/php', '0.9.0', children=[('paketo-buildpacks/php-dist', '2.0.0')])
        write_order(legacy, [('paketo-buildpacks/php', '0.9.0')])
        result = inventory.inspect_roots({'amd64': self.root / 'noble', 'amd64-php': legacy})
        self.assertEqual([row['version'] for row in result['languages']['php']], ['8.2'])
        self.assertEqual(result['language_architectures']['php'], ['amd64'])


if __name__ == '__main__':
    unittest.main()

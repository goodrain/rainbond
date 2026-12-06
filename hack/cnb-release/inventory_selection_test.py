"""Fail-closed primary runtime selection; no network, Builder execution or policy mutation."""
from pathlib import Path
import tempfile
import unittest

import inventory
from inventory_test import write_pack, write_order, dep, base_root


class PrimaryRuntimeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def node(self, version, runtime):
        write_pack(self.root, 'paketo-buildpacks/node-engine', version,
                   [dep('node', runtime, path='node/' + runtime + '.tgz')])

    def test_missing_actual_root_order_is_rejected(self):
        self.node('8.13.0', '18.20.8')
        with self.assertRaisesRegex(ValueError, 'root order'):
            inventory.inspect_roots({'amd64': self.root})

    def test_empty_actual_root_order_is_rejected(self):
        self.node('8.13.0', '18.20.8')
        write_order(self.root, [])
        with self.assertRaisesRegex(ValueError, 'root order'):
            inventory.inspect_roots({'amd64': self.root})

    def test_auxiliary_node_without_primary_node_composite_is_rejected(self):
        self.node('8.12.3', '18.20.8')
        write_pack(self.root, 'paketo-buildpacks/dotnet-core', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.12.3')])
        write_order(self.root, [('paketo-buildpacks/dotnet-core', '1.0.0')])
        with self.assertRaisesRegex(ValueError, 'primary nodejs'):
            inventory.inspect_roots({'amd64': self.root})

    def test_nested_helper_composite_is_not_a_primary_root(self):
        self.node('8.13.0', '18.20.8')
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.13.0')])
        write_pack(self.root, 'paketo-buildpacks/dotnet-core', '1.0.0',
                   children=[('paketo-buildpacks/nodejs', '1.0.0')])
        write_order(self.root, [('paketo-buildpacks/dotnet-core', '1.0.0')])
        with self.assertRaisesRegex(ValueError, 'primary nodejs'):
            inventory.inspect_roots({'amd64': self.root})

    def test_alternative_node_engine_versions_are_rejected_instead_of_union(self):
        self.node('8.12.3', '18.20.8')
        self.node('8.13.0', '26.14.0')
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.12.3'),
                             ('paketo-buildpacks/node-engine', '8.13.0')])
        write_order(self.root, [('paketo-buildpacks/nodejs', '1.0.0')])
        with self.assertRaisesRegex(ValueError, 'multiple nodejs runtime providers'):
            inventory.inspect_roots({'amd64': self.root})

    def test_distinct_provider_revisions_require_proof_even_with_same_version_set(self):
        self.node('8.12.3', '24.23.0')
        self.node('8.13.0', '24.23.0')
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.12.3'),
                             ('paketo-buildpacks/node-engine', '8.13.0')])
        write_order(self.root, [('paketo-buildpacks/nodejs', '1.0.0')])
        with self.assertRaisesRegex(ValueError, 'multiple nodejs runtime providers'):
            inventory.inspect_roots({'amd64': self.root})

    def test_alternative_python_providers_are_not_unioned(self):
        for revision, runtime in [('1.19.1', '3.13.1'), ('1.19.2', '3.14.1')]:
            write_pack(self.root, 'paketo-buildpacks/cpython', revision,
                       [dep('python', runtime, path='python/' + runtime + '.tgz')])
        write_pack(self.root, 'paketo-buildpacks/python', '1.0.0',
                   children=[('paketo-buildpacks/cpython', '1.19.1'),
                             ('paketo-buildpacks/cpython', '1.19.2')])
        write_order(self.root, [('paketo-buildpacks/python', '1.0.0')])
        with self.assertRaisesRegex(ValueError, 'multiple python runtime providers'):
            inventory.inspect_roots({'amd64': self.root})

    def test_same_provider_reused_by_groups_keeps_node18(self):
        self.node('8.13.0', '18.20.8')
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.13.0'),
                             ('paketo-buildpacks/node-engine', '8.13.0')])
        write_order(self.root, [('paketo-buildpacks/nodejs', '1.0.0')])
        result = inventory.inspect_roots({'amd64': self.root})
        self.assertEqual([row['version'] for row in result['languages']['nodejs']], ['18.20.8'])

    def test_primary_node_excludes_a_different_auxiliary_provider(self):
        self.node('8.13.0', '26.14.0')
        self.node('8.12.3', '18.20.8')
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.13.0')])
        write_pack(self.root, 'paketo-buildpacks/dotnet-core', '1.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.12.3')])
        write_order(self.root, [('paketo-buildpacks/dotnet-core', '1.0.0'),
                               ('paketo-buildpacks/nodejs', '1.0.0')])
        result = inventory.inspect_roots({'amd64': self.root})
        self.assertEqual([row['version'] for row in result['languages']['nodejs']], ['26.14.0'])
        self.assertTrue(any(row['version'] == '18.20.8' for row in result['artifacts']))

    def test_mutually_exclusive_architecture_providers_are_still_valid(self):
        children = []
        for revision, arch in [('8.12.3', 'amd64'), ('8.13.0', 'arm64')]:
            write_pack(self.root, 'paketo-buildpacks/node-engine', revision,
                       [dep('node', '24.23.0', arch=arch)])
            children.append(('paketo-buildpacks/node-engine', revision))
        write_pack(self.root, 'paketo-buildpacks/nodejs', '1.0.0', children=children)
        write_order(self.root, [('paketo-buildpacks/nodejs', '1.0.0')])
        for arch in ['amd64', 'arm64']:
            with self.subTest(arch=arch):
                result = inventory.inspect_roots({arch: self.root})
                self.assertEqual([row['version'] for row in result['languages']['nodejs']], ['24.23.0'])
                self.assertEqual(result['language_architectures']['nodejs'], [arch])

    def test_unreachable_old_runtime_remains_only_a_resource(self):
        base_root(self.root)
        self.node('7.0.0', '16.20.0')
        result = inventory.inspect_roots({'amd64': self.root})
        self.assertNotIn('16.20.0', [row['version'] for row in result['languages']['nodejs']])
        self.assertTrue(any(row['version'] == '16.20.0' for row in result['artifacts']))

    def test_php_auxiliary_node_does_not_change_main_node_catalog(self):
        base_root(self.root)
        php = self.root / 'php'
        write_pack(php, 'paketo-buildpacks/php-dist', '1.0.0',
                   [dep('php', '8.3.11', stack='io.buildpacks.stacks.jammy')])
        write_pack(php, 'paketo-buildpacks/node-engine', '8.12.3', [dep('node', '18.20.8')])
        write_pack(php, 'paketo-buildpacks/php', '1.0.0',
                   children=[('paketo-buildpacks/php-dist', '1.0.0'),
                             ('paketo-buildpacks/node-engine', '8.12.3')])
        write_order(php, [('paketo-buildpacks/php', '1.0.0')])
        result = inventory.inspect_roots({'amd64': self.root, 'amd64-php': php})
        self.assertEqual([row['version'] for row in result['languages']['nodejs']], ['22.22.0', '24.13.0'])
        self.assertEqual(result['language_architectures']['php'], ['amd64'])


if __name__ == '__main__':
    unittest.main()

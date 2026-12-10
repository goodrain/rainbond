"""Archive the shared Noble pair once while retaining the legacy five-role contract."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import oci_archive as archive
import server_fixed_archive
import server_oci
import offline_bundle
import offline_bundle_test
import offline_test_fixtures
import platform_test_bundle
from oci_archive_test import fixture


def shared_fixture(layout):
    manifest, families, layer = fixture(layout)
    for alias, role in [('php_builder', 'builder'), ('php_run', 'run')]:
        manifest['images'][alias] = manifest['images'][role]
        manifest['image_architectures'][alias] = list(manifest['image_architectures'][role])
    root = json.loads((layout / 'index.json').read_bytes())
    root['manifests'] = [row for row in root['manifests'] if not any(
        name in row['annotations']['org.opencontainers.image.ref.name'] for name in ('/php_builder:', '/php_run:'))]
    (layout / 'index.json').write_bytes(archive.canonical(root))
    return manifest, families, layer


# capability_id: rainbond.release.cnb-php-noble-archive
class SharedNobleArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def manifest(self, value):
        path = self.root / 'manifest.json'
        path.write_bytes(archive.canonical(value))
        return path

    def test_shared_noble_php_uses_actual_builder_scope_in_five_role_manifest(self):
        manifest, _, _ = shared_fixture(self.root / 'oci')
        self.assertEqual(archive.read_manifest(self.manifest(manifest)), manifest)

    def test_partial_pair_alias_and_php_architectures_different_from_builder_are_rejected(self):
        manifest, _, _ = shared_fixture(self.root / 'oci')
        for field in ('builder-only', 'run-only', 'php-scope'):
            with self.subTest(field=field):
                invalid = copy.deepcopy(manifest)
                if field == 'builder-only':
                    invalid['images']['php_run'] = 'registry.example/php-run:test@sha256:' + 'a' * 64
                elif field == 'run-only':
                    invalid['images']['php_builder'] = 'registry.example/php:test@sha256:' + 'b' * 64
                    invalid['image_architectures']['php_builder'] = ['amd64']
                else:
                    invalid['image_architectures']['php_builder'] = ['amd64']
                with self.assertRaises(ValueError):
                    archive.read_manifest(self.manifest(invalid))

    def test_shared_roles_keep_complete_original_graph_and_all_logical_receipt_roles(self):
        layout = self.root / 'oci'
        manifest, families, _ = shared_fixture(layout)
        original = families['docker'][0]
        raw = (layout / 'blobs/sha256' / original['digest'].split(':')[1]).read_bytes()
        media, _ = archive.verify_layout(layout, manifest['images'], manifest['image_architectures'])
        self.assertEqual(set(media), set(archive.ROLES))
        self.assertEqual(media['builder'], media['php_builder'])
        self.assertEqual((layout / 'blobs/sha256' / original['digest'].split(':')[1]).read_bytes(), raw)
        rows = json.loads((layout / 'index.json').read_bytes())['manifests']
        self.assertEqual(len(rows), 3)
        self.assertEqual({row['annotations']['io.containerd.image.name'] for row in rows},
                         {image.split('@')[0] for image in manifest['images'].values()})

    def test_shared_pair_pulls_three_unique_references_and_preserves_config_architecture_verification(self):
        layout = self.root / 'fixture'
        manifest, _, _ = shared_fixture(layout)
        def pull(command, **kwargs):
            pins = command[5:-1]
            self.assertEqual(len(pins), 3)
            self.assertEqual(set(pins), set(manifest['images'].values()))
            shutil.copytree(layout, command[-1])
            return subprocess.CompletedProcess(command, 0, '', '')
        with patch.object(archive.subprocess, 'run', side_effect=pull):
            output = self.root / 'images.tar.gz'
            result = archive.make(self.manifest(manifest), output)
        self.assertEqual(result['images'], manifest['images'])
        self.assertEqual(set(result['media_types']), set(archive.ROLES))
        with tarfile.open(output, 'r:gz') as parsed:
            rows = json.load(parsed.extractfile('index.json'))['manifests']
        self.assertEqual(len(rows), 3)

    def test_shared_pair_cannot_invent_php_architecture_from_run(self):
        layout = self.root / 'oci'
        manifest, _, _ = shared_fixture(layout)
        manifest['image_architectures']['builder'] = ['amd64']
        manifest['image_architectures']['php_builder'] = ['amd64']
        with self.assertRaisesRegex(ValueError, 'architectures differ'):
            archive.verify_layout(layout, manifest['images'], manifest['image_architectures'])

    def test_unrelated_duplicate_roles_remain_invalid(self):
        manifest, _, _ = shared_fixture(self.root / 'oci')
        manifest['images']['buildkit'] = manifest['images']['builder']
        with patch.object(archive.subprocess, 'run') as command:
            with self.assertRaises(ValueError):
                archive.archive(manifest['images'], manifest['image_architectures'], self.root / 'images.tar.gz')
            command.assert_not_called()


    def test_fixed_helper_accepts_shared_pair_and_keeps_graph_validation(self):
        layout = self.root / 'oci'
        manifest, _, _ = shared_fixture(layout)
        self.assertEqual(server_fixed_archive.read_manifest(self.manifest(manifest)), manifest)
        media, _ = server_fixed_archive.verify_layout(layout, manifest['images'], manifest['image_architectures'])
        self.assertEqual(set(media), set(archive.ROLES))
        manifest['image_architectures']['php_builder'] = ['amd64']
        with self.assertRaises(ValueError):
            server_fixed_archive.read_manifest(self.manifest(manifest))

    def test_server_graph_plan_and_archive_keep_three_physical_roots_and_five_roles(self):
        layout = self.root / 'oci'
        manifest, _, _ = shared_fixture(layout)
        result = server_oci.plan(layout, manifest['images'], manifest['image_architectures'], self.root / 'cache')
        self.assertTrue(result['complete'])
        output = self.root / 'server.tar.gz'
        result = server_oci.assemble(layout, manifest['images'], manifest['image_architectures'],
                                     self.root / 'cache', self.root / 'work', output)
        self.assertEqual(set(result['media_types']), set(archive.ROLES))
        self.assertFalse(result['image_execution'])
        with tarfile.open(output, 'r:gz') as parsed:
            rows = json.load(parsed.extractfile('index.json'))['manifests']
        self.assertEqual(len(rows), 3)

    def test_platform_consumer_gate_accepts_aliases_but_keeps_native_smoke_requirements(self):
        published, cnb = offline_test_fixtures.contract()
        for alias, role in [('php_builder', 'builder'), ('php_run', 'run')]:
            cnb['images'][alias] = cnb['images'][role]
            cnb['image_architectures'][alias] = list(cnb['image_architectures'][role])
        self.assertEqual(platform_test_bundle.verify_contract(published, cnb, '3' * 64), published['tag'])
        cnb['smoke_architectures'] = ['amd64']
        with self.assertRaisesRegex(ValueError, 'native smoke gates'):
            platform_test_bundle.verify_contract(published, cnb, '3' * 64)

    def test_all_inventory_readers_reject_partial_aliases_conflicting_pins_and_unproven_php_scope(self):
        manifest, _, _ = shared_fixture(self.root / 'oci')
        for case in ('partial', 'digest', 'php-scope', 'unrelated', 'missing'):
            invalid = copy.deepcopy(manifest)
            if case == 'partial':
                invalid['images']['php_run'] = 'registry.example/php-run:test@sha256:' + 'c' * 64
            elif case == 'digest':
                invalid['images']['php_builder'] = invalid['images']['builder'].split('@')[0] + '@sha256:' + 'c' * 64
            elif case == 'php-scope':
                invalid['image_architectures']['php_builder'] = ['amd64']
            elif case == 'unrelated':
                invalid['images']['buildkit'] = invalid['images']['builder']
            else:
                del invalid['images']['buildkit']
            for reader in (archive.validate_image_inventory, server_fixed_archive.validate_image_inventory, server_oci.inventory):
                with self.subTest(case=case, reader=reader.__module__), self.assertRaises(ValueError):
                    reader(invalid['images'], invalid['image_architectures'])

    def test_signed_offline_source_rechecks_shared_pair_and_original_projection(self):
        with patch.object(offline_bundle_test.oci_archive_test, 'fixture', side_effect=shared_fixture):
            args, _, _, projected, _ = offline_bundle_test.OfflineBundleTests().fixture(self.root)
        result = offline_bundle.prepare(**args)
        self.assertEqual(result['images'], projected['images'])
        self.assertEqual(result['images']['builder'], result['images']['php_builder'])
        rows = json.loads((Path(result['source']) / 'images/index.json').read_bytes())['manifests']
        self.assertEqual(len(rows), 3)
        self.assertFalse(result['platform_deployed'])


if __name__ == '__main__':
    unittest.main()

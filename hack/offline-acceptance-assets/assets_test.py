import copy
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import sys
import types
import unittest
from unittest import mock

import assets


def ref(raw=b'{}'):
    return {'kind': 'github_artifact', 'repository': 'goodrain/rainbond', 'run_id': 10,
            'attempt': 1, 'artifact_id': 20, 'name': 'original', 'file': 'receipt.json',
            'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}


class AssetTests(unittest.TestCase):
    # capability_id: rainbond.offline.acceptance-assets
    def test_canonical_upgrade_policy_uses_fixed_source_not_bare_release_import(self):
        policy = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker',
                  'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond'}
        poisoned = types.SimpleNamespace(UPGRADE_COMPONENTS={'rbd-mq': 'rbd-mq'})
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            hack = Path(directory) / 'hack'; root = hack / 'offline-acceptance-assets'; root.mkdir(parents=True)
            release = hack / 'release'; release.mkdir()
            (release / 'release.py').write_text('UPGRADE_COMPONENTS = ' + repr(policy) + '\n')
            with mock.patch.object(assets, 'ROOT', root), mock.patch.dict(sys.modules, {'release': poisoned}):
                actual = assets.platform_upgrade_components()
            self.assertEqual(actual, policy)
            self.assertEqual(poisoned.UPGRADE_COMPONENTS, {'rbd-mq': 'rbd-mq'})

    def test_old_five_component_policy_is_rejected_without_filtering_or_mutation(self):
        original = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker',
                    'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond', 'rbd-mq': 'rbd-mq'}
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            hack = Path(directory) / 'hack'; root = hack / 'offline-acceptance-assets'; root.mkdir(parents=True)
            release = hack / 'release'; release.mkdir()
            (release / 'release.py').write_text('from canonical_upgrade_policy_fixture import UPGRADE_COMPONENTS\n')
            for mapping in (original, {key: value for key, value in original.items() if key != 'rbd-worker'}):
                shared = copy.deepcopy(mapping)
                module = types.SimpleNamespace(UPGRADE_COMPONENTS=shared)
                with self.subTest(policy=mapping), mock.patch.object(assets, 'ROOT', root), \
                        mock.patch.dict(sys.modules, {'canonical_upgrade_policy_fixture': module}):
                    with self.assertRaises(ValueError):
                        assets.platform_upgrade_components()
                self.assertEqual(shared, mapping)

    def test_production_folder_keeps_existing_kind_but_requires_cold_assets(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            root = Path(directory)
            rows = []
            for name in assets.required_roi_names('amd64'):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(name.encode())
                rows.append({'name': name, 'sha256': assets.file_sha(target), 'bytes': target.stat().st_size})
            record = {'kind': 'rainbond-platform-test-bundle', 'input_contract_mode': 'production',
                      'test_only': False, 'architecture': 'amd64', 'platform_tag': 'v6.13.0-release',
                      'cnb_manifest_sha256': 'a' * 64, 'assets': rows}
            (root / 'test-bundle.json').write_text(json.dumps(record))
            assets.verify_folder(root, 'amd64', 'v6.13.0-release', 'a' * 64)
            (root / 'offline-packages/rke2-images.linux-amd64.tar.zst').unlink()
            with self.assertRaises(ValueError):
                assets.verify_folder(root, 'amd64', 'v6.13.0-release', 'a' * 64)

    def test_unsigned_archive_and_path_traversal_fail_before_extraction(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            root = Path(directory)
            for name in ('../escape', 'bundle.json'):
                archive = root / 'package.tar'
                with tarfile.open(archive, 'w') as output:
                    info = tarfile.TarInfo(name); info.size = 2
                    output.addfile(info, io.BytesIO(b'{}'))
                with self.assertRaises(ValueError):
                    assets.inspect_package(archive, 'build-environment', 'amd64')
                self.assertFalse((root.parent / 'escape').exists())

    def test_environment_pair_cannot_differ_only_by_package_name(self):
        base = {'images': {'builder': 'x@sha256:' + '1' * 64, 'run': 'y@sha256:' + '2' * 64,
                           'buildkit': 'z@sha256:' + '3' * 64},
                'languages': {'nodejs': [{'version': '22.0.0'}]}, 'lock_sha256': 'a' * 64,
                'runtime_probe': {'language': 'nodejs', 'command': ['node', '--version'], 'expected': 'v22.0.0'}}
        with self.assertRaises(ValueError):
            assets.verify_pair(base, copy.deepcopy(base))
        other = copy.deepcopy(base)
        other['images']['builder'] = 'x@sha256:' + '4' * 64
        other['images']['run'] = 'y@sha256:' + '5' * 64
        other['lock_sha256'] = 'b' * 64
        other['languages']['nodejs'][0]['version'] = '24.0.0'
        other['runtime_probe']['expected'] = 'v24.0.0'
        assets.verify_pair(base, other)
        other['runtime_probe']['command'] = ['sh', '-c', 'echo fake']
        with self.assertRaises(ValueError):
            assets.verify_pair(base, other)

    def test_large_binary_ref_has_upload_limit_not_metadata_limit(self):
        item = ref(); item['size'] = 9 * 1024**2
        assets.binary_ref(item)
        item['size'] = 41 * 1024**3
        with self.assertRaises(ValueError):
            assets.binary_ref(item)

    def test_original_ref_read_rechecks_full_hash_and_duplicate_json(self):
        raw = b'{"x":1,"x":2}'
        class Reader:
            def read(self, value): return raw
        with self.assertRaises(ValueError):
            assets.read_json(Reader(), ref(raw))
        with self.assertRaises(ValueError):
            assets.read_json(Reader(), ref(b'{"x":1}'))

    def test_fixture_producer_needs_actual_maven_closure_before_packing(self):
        import fixture_server
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            root = Path(directory)
            fixture_server.prepare(root / 'source')
            with self.assertRaises(ValueError):
                assets.pack_fixtures(root / 'source', root / 'fixtures.tar.gz')
            self.assertFalse((root / 'fixtures.tar.gz').exists())
            # This local archive test is not a Maven build receipt.
            fixture_server.write_lock(root / 'source', maven_ready=True)
            assets.pack_fixtures(root / 'source', root / 'fixtures.tar.gz')
            lock = fixture_server.verify(root / 'source')
            assets.unpack_fixture(root / 'fixtures.tar.gz', root / 'unpacked', lock)
            self.assertEqual(fixture_server.verify(root / 'unpacked'), lock)

    def test_bootstrap_overlay_preserves_original_customization_and_requires_explicit_claim(self):
        runner = 'internal.example/rbd-api@sha256:' + 'a' * 64
        value = {'Cluster': {'installVersion': 'v6.13.0-release'},
                 'offlineUpgrade': {'enabled': True, 'existingClaim': 'acceptance-offline', 'runnerImage': runner}}
        assets.validate_bootstrap_values(value, 'v6.13.0-release', runner)
        value['Cluster']['rainbondImageRepository'] = 'override-original'
        with self.assertRaises(ValueError):
            assets.validate_bootstrap_values(value, 'v6.13.0-release', runner)
        value['Cluster'].pop('rainbondImageRepository')
        value['offlineUpgrade']['existingClaim'] = ''
        with self.assertRaises(ValueError):
            assets.validate_bootstrap_values(value, 'v6.13.0-release', runner)


if __name__ == '__main__':
    unittest.main()

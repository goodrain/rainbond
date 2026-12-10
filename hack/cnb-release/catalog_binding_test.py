"""Bind generated runtime catalogs to the candidate they describe."""
import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import console_os_metadata
import platform_sync
from platform_sync_test import fixture
from orchestration_test import manifest_fixture
import release


# capability_id: rainbond.cnb-release.catalog-binding
class CatalogBindingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        self.console = self.root / 'console'
        self.manifest = fixture()
        self.source = self.console / 'console/utils/cnb_build.py'
        self.source.parent.mkdir(parents=True)
        self.source.write_text('# Console PR #2262 removed DEFAULT_*CNB_BUILDER_IMAGE constants\n')
        self.manifest['console_generated_files'] = {}
        self.generate_platform()

    def generate_platform(self):
        platform_sync.apply_manifest(self.manifest, self.repo)
        self.manifest['generated_files'] = {
            relative: hashlib.sha256(content.encode()).hexdigest()
            for relative, content in platform_sync.generate_files(self.manifest).items()}

    def test_accepts_exact_core_and_empty_console_catalog_without_writing_removed_constants(self):
        before = copy.deepcopy(self.manifest)
        self.assertEqual(release.console_files(self.manifest, self.console), {})
        release.verify_generated_catalogs(self.manifest, self.repo, self.console)
        self.assertEqual(before, self.manifest)

    def test_rejects_missing_or_unrelated_console_receipt(self):
        for receipt in (None, {'unrelated.py': hashlib.sha256(b'fixture').hexdigest()}):
            with self.subTest(receipt=receipt):
                self.manifest['console_generated_files'] = receipt
                self.generate_platform()
                with self.assertRaisesRegex(ValueError, 'console.*catalog|console.*defaults'):
                    release.verify_generated_catalogs(self.manifest, self.repo, self.console)

    def test_historical_console_manifest_remains_verified_and_rejects_stale_constants(self):
        self.source.write_text('DEFAULT_CNB_BUILDER_IMAGE = "old"\nDEFAULT_PHP_CNB_BUILDER_IMAGE = "old-php"\n')
        for relative, content in release._legacy_console_files(self.manifest, self.console).items():
            (self.console / relative).write_text(content)
        self.manifest['console_generated_files'] = {'console/utils/cnb_build.py': release.sha256(self.source)}
        self.generate_platform()
        release.verify_generated_catalogs(self.manifest, self.repo, self.console)
        self.source.write_text('DEFAULT_CNB_BUILDER_IMAGE = "old"\nDEFAULT_PHP_CNB_BUILDER_IMAGE = "old-php"\n')
        self.manifest['console_generated_files']['console/utils/cnb_build.py'] = release.sha256(self.source)
        self.generate_platform()
        with self.assertRaisesRegex(ValueError, 'console.*defaults|console.*catalog'):
            release.verify_generated_catalogs(self.manifest, self.repo, self.console)

    def test_requires_exact_platform_generated_file_contract(self):
        for receipt in ({}, {**self.manifest['generated_files'], 'unrelated.go': 'a' * 64}):
            with self.subTest(receipt=receipt):
                self.manifest['generated_files'] = receipt
                with self.assertRaisesRegex(ValueError, 'platform.*catalog'):
                    release.verify_generated_catalogs(self.manifest, self.repo)

    def test_rejects_partial_console_os_metadata_binding(self):
        relative = console_os_metadata.FILES[0]
        path = self.console / relative
        path.parent.mkdir(parents=True)
        path.write_text('fixture signed metadata')
        self.manifest['console_generated_files'][relative] = release.sha256(path)
        self.generate_platform()
        with self.assertRaisesRegex(ValueError, 'console.*catalog'):
            release.verify_generated_catalogs(self.manifest, self.repo, self.console)

    def test_accepts_complete_console_os_metadata_binding(self):
        for relative in console_os_metadata.FILES:
            path = self.console / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture signed metadata ' + relative)
            self.manifest['console_generated_files'][relative] = release.sha256(path)
        self.generate_platform()
        release.verify_generated_catalogs(self.manifest, self.repo, self.console)

    def test_prepared_gate_rejects_a_substituted_console_receipt_before_http(self):
        root = self.root / 'integration'
        manifest_path, _, _, _ = manifest_fixture(root)
        repo = root / 'repo'
        release.finalize(SimpleNamespace(manifest=manifest_path, repo=repo, console=self.console))
        import json
        manifest = json.loads(manifest_path.read_text())
        unrelated = self.console / 'unrelated.py'
        unrelated.write_text('not the generated runtime defaults')
        manifest['console_generated_files'] = {'unrelated.py': release.sha256(unrelated)}
        platform_sync.apply_manifest(manifest, repo)
        manifest['generated_files'] = {
            relative: hashlib.sha256(content.encode()).hexdigest()
            for relative, content in platform_sync.generate_files(manifest).items()}
        with patch('inventory._safe_open') as network:
            with self.assertRaisesRegex(ValueError, 'console.*catalog'):
                release.verify_prepared(manifest, repo, manifest['release'], self.console)
        network.assert_not_called()

    def test_rejects_symlink_in_console_catalog_path(self):
        relative = console_os_metadata.FILES[0]
        for item in console_os_metadata.FILES:
            path = self.console / item
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture signed metadata ' + item)
            self.manifest['console_generated_files'][item] = release.sha256(path)
        self.generate_platform()
        target = self.console / relative
        outside = self.root / 'outside.json'
        target.rename(outside)
        target.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'linked|symlink'):
            release.verify_generated_catalogs(self.manifest, self.repo, self.console)


if __name__ == '__main__':
    unittest.main()

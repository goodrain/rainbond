"""Release-to-platform generation tests; no network or third-party modules."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("release_platform", Path(__file__).with_name("platform_sync.py"))
platform = importlib.util.module_from_spec(spec)
spec.loader.exec_module(platform)


def fixture():
    return {
        "dependency_mirror": "https://buildpack.example.invalid/cnb/releases/v6.11.1-release",
        "schema_version": 1,
        "release": "v6.11.1-release",
        "images": {key: "registry.example.invalid/goodrain/" + key + ":1@sha256:" + "a" * 64
                   for key in ("builder", "run", "php_builder", "php_run", "buildkit")},
        "languages": {"java": [{"version": "17", "default": True}],
                      "nodejs": [{"version": "22.22.0", "default": True}],
                      "python": [{"version": "3.14", "default": True}],
                      "golang": [{"version": "1.25", "default": True}],
                      "dotnet": [{"version": "8.0", "default": True}],
                      "php": [{"version": "8.3", "default": True}]},
        "language_architectures": {language: (["amd64"] if language == "php" else ["amd64", "arm64"]) for language in platform.LANGUAGES},
        "image_architectures": {role: (["amd64"] if role == "php_builder" else ["amd64", "arm64"]) for role in platform.IMAGE_CONSTANTS},
        "nginx_buildpack_version": "1.3.8",
    }


# capability_id: rainbond.cnb-release.platform-generation
class PlatformReleaseTest(unittest.TestCase):
    def test_buildkit_default_is_generated_from_the_verified_image_inventory(self):
        manifest = fixture()
        image = 'docker.io/moby/buildkit:v0.35.1@sha256:' + 'b' * 64
        manifest['images']['buildkit'] = image
        manifest['image_architectures']['buildkit'] = ['amd64', 'arm64']
        source = platform.generate_files(manifest)[platform.GENERATED_PATH]
        self.assertRegex(source, r'CNBBuildKitImage\s*= "' + image + '"')

    def test_completed_release_cannot_omit_the_buildkit_default(self):
        manifest = fixture()
        manifest['images'].pop('buildkit', None)
        manifest['image_architectures'].pop('buildkit', None)
        with self.assertRaisesRegex(ValueError, 'buildkit'):
            platform.validate_manifest(manifest)

    def test_requires_complete_validated_capabilities(self):
        for language in fixture()["languages"]:
            for invalid in ([], [{"version": fixture()["languages"][language][0]["version"], "default": False}],
                            [{"version": '17"; panic("injected")', "default": True}]):
                with self.subTest(language=language, invalid=invalid):
                    manifest = fixture()
                    manifest["languages"][language] = invalid
                    with self.assertRaises(ValueError):
                        platform.validate_manifest(manifest)
        manifest = fixture()
        del manifest["languages"]["php"]
        with self.assertRaises(ValueError):
            platform.validate_manifest(manifest)

    def test_rejects_ambiguous_defaults_and_duplicate_versions(self):
        for entries in ([{"version": "17", "default": True}, {"version": "21", "default": True}],
                        [{"version": "17", "default": True}, {"version": "17", "default": False}],
                        [{"version": "17", "default": 1}]):
            manifest = fixture()
            manifest["languages"]["java"] = entries
            with self.assertRaises(ValueError):
                platform.validate_manifest(manifest)

    def test_rejects_unpinned_or_unsafe_images_and_release(self):
        for value in ("nginx:latest", "nginx@sha256:abc", "x@sha256:" + "a" * 64 + '\n',
                      "https://example.invalid/image@sha256:" + "a" * 64,
                      "registry/x:tag\"@sha256:" + "a" * 64):
            manifest = fixture()
            manifest["images"]["builder"] = value
            with self.assertRaises(ValueError):
                platform.validate_manifest(manifest)
        manifest = fixture()
        manifest["release"] = "../../evil"
        with self.assertRaises(ValueError):
            platform.validate_manifest(manifest)

    def test_generation_is_deterministic_and_leaves_input_untouched(self):
        manifest = fixture()
        manifest["inventory"] = {"opaque": [1, 2]}
        original = copy.deepcopy(manifest)
        files = platform.generate_files(manifest)
        self.assertEqual(manifest, original)
        shuffled = dict(reversed(list(manifest.items())))
        self.assertEqual(files, platform.generate_files(shuffled))
        go = files["util/constants/cnb_release_generated.go"]
        self.assertRegex(go, r'CNBReleaseVersion\s*= "v6.11.1-release"')
        self.assertIn('"java": {', go)
        self.assertIn('DefaultCNBVersion', go)
        self.assertIn('@sha256:', go)
        self.assertRegex(go, r'CNBNginxBuildpackVersion\s*= "1.3.8"')

    def test_catalog_identity_is_its_canonical_digest_unless_pinned(self):
        manifest = fixture()
        computed = platform.catalog_sha256(manifest)
        self.assertRegex(computed, r'^[0-9a-f]{64}$')
        self.assertEqual(computed, platform.catalog_sha256(dict(reversed(list(manifest.items())))))
        manifest["nginx_buildpack_version"] = "1.3.9"
        self.assertNotEqual(computed, platform.catalog_sha256(manifest))
        manifest["manifest_sha256"] = "c" * 64
        self.assertRegex(platform.generate_files(manifest)[platform.GENERATED_PATH],
                         r'CNBReleaseManifestSHA256\s*= "c{64}"')
        manifest["manifest_sha256"] = "not-a-digest"
        with self.assertRaisesRegex(ValueError, "manifest_sha256"):
            platform.validate_manifest(manifest)

    # capability_id: rainbond.cnb-release.catalog-regeneration
    def test_committed_catalog_regenerates_the_committed_go_constants(self):
        repo = Path(__file__).resolve().parents[2]
        catalog = platform.load_manifest(platform.CATALOG_PATH)
        self.assertEqual([], platform.apply_manifest(catalog, repo, check=True))
        generated = platform.generate_files(catalog)[platform.GENERATED_PATH]
        self.assertEqual(generated.encode(), (repo / platform.GENERATED_PATH).read_bytes())

    def test_rejects_non_snapshot_dependency_mirrors(self):
        for mirror in ("http://example.invalid/cnb", "https://user:password@example.invalid/cnb", "https://example.invalid/cnb?key=value", "file:///tmp/cnb", "https://example.invalid"):
            manifest = fixture()
            manifest["dependency_mirror"] = mirror
            with self.assertRaises(ValueError):
                platform.validate_manifest(manifest)

    def test_check_detects_drift_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                platform.apply_manifest(fixture(), root, check=True)
            platform.apply_manifest(fixture(), root)
            self.assertEqual([], platform.apply_manifest(fixture(), root, check=True))
            path = root / "util/constants/cnb_release_generated.go"
            path.write_text("drift", encoding="utf-8")
            with self.assertRaises(ValueError):
                platform.apply_manifest(fixture(), root, check=True)
            self.assertEqual("drift", path.read_text())

    def test_architectures_are_generated_from_actual_language_inventory(self):
        manifest = fixture()
        source = platform.generate_files(manifest)[platform.GENERATED_PATH]
        self.assertIn('CNBArchitectures(language string)', source)
        self.assertIn('SupportsCNBArchitecture(language, architecture string)', source)
        self.assertRegex(source, r'"php":\s*\{"amd64"\}')
        manifest["language_architectures"]["java"] = ["amd64"]
        source = platform.generate_files(manifest)[platform.GENERATED_PATH]
        self.assertRegex(source, r'"java":\s*\{"amd64"\}')

    def test_rejects_missing_ambiguous_or_unavailable_architecture_evidence(self):
        for change in ('missing', 'unknown', 'duplicate', 'unavailable', 'empty'):
            with self.subTest(change=change):
                manifest = fixture()
                if change == 'missing':
                    del manifest['language_architectures']
                elif change == 'unknown':
                    manifest['language_architectures']['java'] = ['riscv64']
                elif change == 'duplicate':
                    manifest['language_architectures']['java'] = ['amd64', 'amd64']
                elif change == 'empty':
                    manifest['language_architectures']['java'] = []
                else:
                    manifest['language_architectures']['php'] = ['amd64', 'arm64']
                with self.assertRaisesRegex(ValueError, 'architecture'):
                    platform.generate_files(manifest)

    def test_load_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "release.json"
            path.write_text('{"schema_version":1,"schema_version":2}')
            with self.assertRaises(ValueError):
                platform.load_manifest(path)


if __name__ == "__main__":
    unittest.main()

"""Small metadata-only packaging regressions; no production image downloads."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release


def raw(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(body):
    return 'sha256:' + hashlib.sha256(body).hexdigest()


# capability_id: rainbond.release.cnb-capability-labels
class CapabilityPackagingTests(unittest.TestCase):
    def fixture(self):
        config = {'os': 'linux', 'architecture': 'amd64', 'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + 'f' * 64]},
                  'unknown_future_config': {'retain': True},
                  'config': {'User': '1000', 'Env': ['CNB_USER_ID=1000'], 'Entrypoint': ['/cnb/lifecycle/launcher'],
                             'Labels': {'io.buildpacks.builder.metadata': '{"lifecycle":{"version":"fixture"}}',
                                        'io.buildpacks.buildpack.layers': '{"retain":"layer locators"}'}}}
        config_raw = raw(config) + b'\n'
        manifest = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'config': {'mediaType': 'application/vnd.oci.image.config.v1+json', 'digest': digest(config_raw), 'size': len(config_raw)},
                    'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip', 'digest': 'sha256:' + 'e' * 64, 'size': 8192}]}
        body = raw(manifest) + b'\n'
        value = {'schema_version': 1, 'release': 'v6.13.0-release', 'snapshot': 'a' * 16, 'architecture': 'amd64',
                 'languages': {'java': [{'version': '17', 'default': True}]}}
        return config, config_raw, manifest, body, value

    def test_raw_metadata_preserves_crlf_and_trailing_whitespace(self):
        import sys
        expected = b'{\r\n  \"schemaVersion\": 2\r\n}\r\n'
        actual = release.run([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(' + repr(expected) + ')'], raw=True)
        self.assertEqual(actual, expected)

    def test_metadata_only_push_preserves_config_layers_and_returns_final_digest(self):
        config, config_raw, manifest, body, value = self.fixture()
        source = 'registry.example.invalid/rainbond/builder:raw@' + digest(body)
        target = 'registry.example.invalid/rainbond/builder:final'
        calls = []; stored = {}
        def command(args, **kwargs):
            calls.append(args)
            if args[:2] == ['crane', 'manifest']:
                return body
            if args[:2] == ['crane', 'blob']:
                self.assertTrue(kwargs['raw'])
                self.assertEqual(args[-1], source.split('@')[0].rsplit(':', 1)[0] + '@' + digest(config_raw))
                return config_raw
            if args[:2] == ['crane', 'push']:
                layout = Path(args[2]); index = json.loads((layout / 'index.json').read_text())
                row = index['manifests'][0]; updated = json.loads((layout / 'blobs/sha256' / row['digest'][7:]).read_bytes())
                self.assertEqual(updated['layers'], manifest['layers'])
                self.assertFalse((layout / 'blobs/sha256' / ('e' * 64)).exists())
                changed = json.loads((layout / 'blobs/sha256' / updated['config']['digest'][7:]).read_bytes())
                expected = copy.deepcopy(config)
                expected['config']['Labels']['io.rainbond.cnb.capabilities'] = raw(value).decode()
                self.assertEqual(changed, expected)
                stored['digest'] = row['digest']; stored['config'] = changed
                return target + '@' + row['digest']
            raise AssertionError(args)
        with tempfile.TemporaryDirectory() as folder, patch.object(release, 'run', command), \
                patch.object(release, 'require_new_image'), \
                patch.object(release, 'platform_image', side_effect=lambda ref, arch: ref):
            def pin(ref, **kwargs):
                return ref + '@' + stored['digest']
            with patch.object(release, 'pin_image', pin):
                result = release.write_builder_capabilities(source, target, value, Path(folder).resolve() / 'metadata')
        self.assertEqual(result, target + '@' + stored['digest'])
        self.assertNotEqual(stored['digest'], digest(body))
        self.assertEqual([c[1] for c in calls], ['manifest', 'blob', 'push'])

    def test_wrong_metadata_digest_or_registry_prevents_mutation(self):
        _, config_raw, _, body, value = self.fixture()
        source = 'registry.example.invalid/rainbond/builder:raw@' + digest(body)
        for invalid in ('manifest', 'config', 'repository'):
            calls = []
            def command(args, **kwargs):
                calls.append(args)
                return (body + b' ' if invalid == 'manifest' else body) if args[1] == 'manifest' else config_raw + b' '
            target = 'other.example.invalid/builder:final' if invalid == 'repository' else source.split('@')[0] + '-final'
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as folder, \
                    patch.object(release, 'run', command), patch.object(release, 'require_new_image'), \
                    self.assertRaises(ValueError):
                release.write_builder_capabilities(source, target, value, Path(folder).resolve() / 'metadata')
            self.assertFalse(any(c[1] == 'push' for c in calls))

    def test_each_actual_builder_child_is_labeled_before_index_and_final_manifest(self):
        images = {'builder': 'registry.example.invalid/main:raw-unlabeled@sha256:' + 'b' * 64,
                  'php_builder': 'registry.example.invalid/php:raw-unlabeled@sha256:' + 'c' * 64,
                  'run': 'registry.example.invalid/run:raw@sha256:' + 'a' * 64,
                  'php_run': 'registry.example.invalid/php-run:raw@sha256:' + 'a' * 64}
        manifest = {'images': copy.deepcopy(images), 'release': 'v6.13.0-release', 'snapshot': 'a' * 16,
                    'image_architectures': {'builder': ['amd64', 'arm64'], 'php_builder': ['amd64']},
                    'languages': {'java': [{'version': '17', 'default': True}], 'php': [{'version': '8.3', 'default': True}]}}
        roots = {k: Path('/fixture') / k for k in ('amd64', 'arm64', 'amd64-php')}
        events = []; finals = {}
        def generate(key, root, identity, defaults, **kwargs):
            events.append(('generate', key)); self.assertEqual(defaults, {'java': '17', 'php': '8.3'})
            self.assertEqual(kwargs, {})
            return {'schema_version': 3, 'snapshot': manifest['snapshot'],
                    'architecture': key.removesuffix('-php'), 'root': key}
        def write(source, target, value, work):
            events.append(('label', value['root']))
            final = target + '@sha256:' + ('d' if value['architecture'] == 'amd64' else 'e') * 64
            finals[value['root']] = final
            return final
        def index(children, target):
            events.append(('index', tuple(children)))
            self.assertEqual(children, {arch: finals[arch] for arch in ('amd64', 'arm64')})
            return target + '@sha256:' + 'f' * 64
        with tempfile.TemporaryDirectory() as folder, patch.object(release.capabilities, 'generate', generate), \
                patch.object(release.capabilities, 'image_provenance', return_value={}, create=True), \
                patch.object(release, 'write_builder_capabilities', write), \
                patch.object(release, 'require_new_image'), \
                patch.object(release, 'platform_image', side_effect=lambda image, arch: image), \
                patch.object(release, 'builder_index', index):
            release.label_builder_images(manifest, roots, Path(folder), lock={})
        self.assertNotEqual(manifest['images']['builder'], images['builder'])
        self.assertEqual(manifest['images']['php_builder'], finals['amd64-php'])
        self.assertLess(events.index(('label', 'arm64')), next(i for i, event in enumerate(events) if event[0] == 'index'))
        self.assertNotIn(('generate', 'arm64-php'), events)

    def test_final_role_tags_keep_one_normal_candidate_build_identity(self):
        import online
        from online_candidate_test import fixture
        manifest, lock, lock_hash, _, _ = fixture()
        build_id = 'r' * 40
        for role, image in manifest['images'].items():
            tag, checksum = image.split('@')
            tag = tag.removesuffix('500.1') + build_id
            if role in ('builder', 'php_builder'):
                tag += '-unlabeled'
            manifest['images'][role] = tag + '@' + checksum
        roots = {key: Path('/fixture') for key in ('amd64', 'arm64', 'amd64-php')}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(release.capabilities, 'generate', side_effect=lambda key, *a, **kw: {'architecture': key.removesuffix('-php')}), \
                patch.object(release, 'platform_image', side_effect=lambda image, arch: image), \
                patch.object(release.capabilities, 'image_provenance', return_value={}, create=True), \
                patch.object(release, 'require_new_image'), \
                patch.object(release, 'write_builder_capabilities', side_effect=lambda source, target, *a: target + '@sha256:' + 'd' * 64), \
                patch.object(release, 'builder_index', side_effect=lambda children, target: target + '@sha256:' + 'e' * 64):
            release.label_builder_images(manifest, roots, Path(folder), lock=lock)
        self.assertEqual(online.candidate_inputs(manifest, lock, lock_hash)['build_id'], build_id)

    # capability_id: rainbond.release.cnb-image-provenance
    def test_run_copy_preserves_the_upstream_digest_without_mutating_its_config(self):
        source = 'docker.io/upstream/run:latest@sha256:' + 'a' * 64
        target = 'registry.example.invalid/rainbond/run:producer.1'
        calls = []
        def command(args, **kwargs):
            calls.append(args)
            if args[:2] == ['crane', 'digest']:
                import subprocess
                raise subprocess.CalledProcessError(1, args, stderr='MANIFEST_UNKNOWN')
            return ''
        with patch.object(release, 'run', command), \
                patch.object(release, 'pin_image', return_value=target + '@sha256:' + 'a' * 64):
            fixed = release.copy_image(source, target)
        self.assertEqual(fixed.rsplit('@', 1)[1], source.rsplit('@', 1)[1])
        self.assertEqual([args[1] for args in calls], ['digest', 'copy'])

    def test_repaired_php_is_verified_and_never_mutated_after_its_scan(self):
        _, _, _, _, value = self.fixture(); value['languages'] = {'php': [{'version': '8.3', 'default': True}]}
        image = 'registry.example.invalid/php:raw-unlabeled@sha256:' + 'c' * 64
        manifest = {'images': {'php_builder': image, 'php_run': 'registry.example.invalid/php-run:raw@sha256:' + 'a' * 64}, 'image_architectures': {'php_builder': ['amd64']},
                    'languages': value['languages'], 'release': value['release'], 'snapshot': value['snapshot'], 'php_repair': {'image': image}}
        config = {'os': 'linux', 'architecture': 'amd64', 'config': {'Labels': {'io.rainbond.cnb.capabilities': raw(value).decode()}}}
        for invalid in (False, True):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as folder, \
                    patch.object(release.capabilities, 'generate', return_value=value), \
                    patch.object(release.capabilities, 'image_provenance', return_value={}, create=True), \
                    patch.object(release, 'write_builder_capabilities') as write, \
                    patch.object(release, 'platform_image', return_value=image), \
                    patch.object(release, 'run', return_value=json.dumps({} if invalid else config)):
                if invalid:
                    with self.assertRaises(ValueError): release.label_builder_images(manifest, {'amd64-php': Path('/fixture')}, Path(folder), lock={})
                else:
                    release.label_builder_images(manifest, {'amd64-php': Path('/fixture')}, Path(folder), lock={})
                    self.assertEqual(manifest['images']['php_builder'], image)
                write.assert_not_called()


if __name__ == '__main__': unittest.main()

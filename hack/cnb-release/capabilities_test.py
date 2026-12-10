"""Small actual metadata and metadata-only OCI checks for Builder capabilities."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capabilities
from inventory_test import base_root, dep, write_order, write_pack

IDENTITY = {'release': 'v6.13.0', 'snapshot': '0123456789abcdef'}
DEFAULTS = {'java': '17', 'nodejs': '24.13.0'}
OCI_IMAGE = 'application/vnd.oci.image.manifest.v1+json'
OCI_CONFIG = 'application/vnd.oci.image.config.v1+json'
DOCKER_IMAGE = 'application/vnd.docker.distribution.manifest.v2+json'
DOCKER_CONFIG = 'application/vnd.docker.container.image.v1+json'


def value(architecture='amd64'):
    return {'schema_version': 1, **IDENTITY, 'architecture': architecture,
            'languages': {'java': [{'version': '17', 'default': True}]}}


def image_config(architecture='amd64'):
    return {'architecture': architecture, 'os': 'linux', 'created': '2026-12-10T00:00:00Z',
            'config': {'Labels': {'io.buildpacks.builder.metadata': '{"lifecycle":{}}',
                                  'io.buildpacks.buildpack.order': '[{"group":[]}]',
                                  'existing.label': 'preserved'},
                       'Env': ['CNB_USER_ID=1000'], 'User': '1000:1000',
                       'Entrypoint': ['/cnb/lifecycle/creator'], 'Cmd': ['--help'],
                       'WorkingDir': '/workspace', 'Volumes': {'/layers': {}}},
            'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + 'a' * 64]},
            'history': [{'created_by': 'tiny public fixture'}]}


def blob(layout, document, media_type):
    raw = document if isinstance(document, bytes) else capabilities.canonical(document)
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    (layout / 'blobs/sha256' / digest[7:]).write_bytes(raw)
    return {'mediaType': media_type, 'digest': digest, 'size': len(raw)}


def fixture(layout, architecture='amd64', docker=False):
    (layout / 'blobs/sha256').mkdir(parents=True)
    config = image_config(architecture)
    config_descriptor = blob(layout, config, DOCKER_CONFIG if docker else OCI_CONFIG)
    # The layer is deliberately absent. Labeling/reading metadata must not open it.
    layer = {'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
             'digest': 'sha256:' + 'b' * 64, 'size': 104857600}
    manifest = {'schemaVersion': 2, 'mediaType': DOCKER_IMAGE if docker else OCI_IMAGE,
                'config': config_descriptor, 'layers': [layer],
                'annotations': {'preserved.manifest': 'yes'}}
    descriptor = blob(layout, manifest, manifest['mediaType'])
    descriptor.update(platform={'os': 'linux', 'architecture': architecture},
                      annotations={'org.opencontainers.image.ref.name': 'tiny:fixture'})
    index = {'schemaVersion': 2, 'manifests': [descriptor],
             'annotations': {'preserved.index': 'yes'}}
    (layout / 'index.json').write_bytes(capabilities.canonical(index))
    (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    return config, manifest, index


# capability_id: rainbond.release.cnb-capability-labels
class CapabilitiesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_finished_metadata_generates_deterministic_sdk_versions_and_policy_defaults(self):
        root = self.root / 'metadata'
        base_root(root)
        first = capabilities.generate('amd64', root, IDENTITY, DEFAULTS)
        second = capabilities.generate('amd64', root, dict(reversed(list(IDENTITY.items()))),
                                       dict(reversed(list(DEFAULTS.items()))))
        self.assertEqual(capabilities.canonical(first), capabilities.canonical(second))
        self.assertEqual(first, {**value(), 'languages': {
            'java': [{'version': '17', 'default': True}],
            'nodejs': [{'version': '22.22.0', 'default': False},
                       {'version': '24.13.0', 'default': True}]}})
        self.assertNotIn('11.10.6', capabilities.canonical(first).decode())
        self.assertNotIn('8', [row['version'] for row in first['languages']['java']])

    def test_architecture_specific_versions_do_not_inherit_the_global_intersection(self):
        root = self.root / 'metadata'
        write_pack(root, 'paketo-buildpacks/node-engine', '8.13.0', [
            dep('node', '24.13.0', arch='amd64'), dep('node', '26.0.0', arch='amd64'),
            dep('node', '24.13.0', arch='arm64')])
        write_pack(root, 'paketo-buildpacks/nodejs', '10.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.13.0')])
        write_order(root, [('paketo-buildpacks/nodejs', '10.0.0')])
        x64 = capabilities.generate('amd64', root, IDENTITY, {'nodejs': '24.13.0'})
        arm = capabilities.generate('arm64', root, IDENTITY, {'nodejs': '24.13.0'})
        self.assertEqual([row['version'] for row in x64['languages']['nodejs']], ['24.13.0', '26.0.0'])
        self.assertEqual(arm['languages']['nodejs'], [{'version': '24.13.0', 'default': True}])
        self.assertEqual(arm['architecture'], 'arm64')

    def test_php_capabilities_follow_only_the_actual_jammy_builder_root(self):
        root = self.root / 'php'
        write_pack(root, 'paketo-buildpacks/php-dist', '3.1.0', [
            dep('php', '8.3.12', stack='io.buildpacks.stacks.jammy'),
            dep('php', '8.4.1', stack='io.buildpacks.stacks.noble'),
            dep('php', '8.5.0', arch='arm64', stack='io.buildpacks.stacks.jammy')])
        write_pack(root, 'paketo-buildpacks/php', '1.0.0',
                   children=[('paketo-buildpacks/php-dist', '3.1.0')])
        write_order(root, [('paketo-buildpacks/php', '1.0.0')])
        actual = capabilities.generate('amd64-php', root, IDENTITY, {'php': '8.3'})
        self.assertEqual(actual['languages'], {'php': [{'version': '8.3', 'default': True}]})
        with self.assertRaises(ValueError):
            capabilities.generate('arm64-php', root, IDENTITY, {'php': '8.3'})

    def test_missing_order_and_missing_or_unavailable_defaults_fail_closed(self):
        root = self.root / 'metadata'
        base_root(root)
        for defaults in ({}, {'java': '21', 'nodejs': '24.13.0'}, {'java': '17'}):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError):
                capabilities.generate('amd64', root, IDENTITY, defaults)
        (root / 'cnb/order.toml').unlink()
        with self.assertRaisesRegex(ValueError, 'order'):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS)

    def test_empty_or_auxiliary_metadata_cannot_define_capabilities(self):
        root = self.root / 'metadata'
        root.mkdir()
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS)
        write_pack(root, 'paketo-buildpacks/node-engine', '8.13.0', [dep('node', '24.13.0')])
        write_order(root, [('paketo-buildpacks/node-engine', '8.13.0')])
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, {'nodejs': '24.13.0'})

    def test_schema_rejects_invalid_identity_versions_defaults_and_architecture(self):
        edits = [lambda x: x.update(schema_version=True), lambda x: x.update(schema_version=2),
                 lambda x: x.update(snapshot='not-a-snapshot'), lambda x: x.update(release=''),
                 lambda x: x.update(architecture='x86_64'), lambda x: x.update(images={'builder': 'stale'}),
                 lambda x: x.update(languages={}), lambda x: x['languages'].update(unknown=[]),
                 lambda x: x['languages']['java'].append({'version': '17', 'default': False}),
                 lambda x: x['languages']['java'][0].update(version='17.0'),
                 lambda x: x['languages']['java'][0].update(default=False),
                 lambda x: x['languages']['java'][0].update(default=1),
                 lambda x: x['languages']['java'][0].update(extra='unsafe')]
        for edit in edits:
            invalid = value()
            edit(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        self.assertTrue(capabilities.validate(value(), identity=IDENTITY, architecture='amd64'))
        with self.assertRaises(ValueError):
            capabilities.validate(value(), identity={**IDENTITY, 'snapshot': 'f' * 16})
        with self.assertRaises(ValueError):
            capabilities.validate(value(), architecture='arm64')

    def test_config_only_read_round_trip_preserves_every_other_label_and_runtime_field(self):
        original = image_config()
        actual = capabilities.label_config(original, value())
        self.assertEqual(capabilities.read_config(actual, identity=IDENTITY, architecture='amd64'), value())
        self.assertEqual(original, image_config())
        self.assertEqual(actual['config']['Labels'][capabilities.LABEL], capabilities.canonical(value()).decode())
        del actual['config']['Labels'][capabilities.LABEL]
        self.assertEqual(actual, original)
        with self.assertRaises(ValueError):
            capabilities.label_config(image_config('arm64'), value())

    def test_missing_illegal_duplicate_or_platform_mismatched_config_labels_are_rejected(self):
        labels = [None, '', '{broken', '[]', 'null', json.dumps({**value(), 'architecture': 'arm64'}),
                  '{"schema_version":1,"schema_version":1}', json.dumps(value()) + ' extra']
        for label in labels:
            config = image_config()
            if label is not None:
                config['config']['Labels'][capabilities.LABEL] = label
            with self.subTest(label=label), self.assertRaises(ValueError):
                capabilities.read_config(config)
        for invalid in (None, [], {}, {'config': []}, {'os': 'windows', 'architecture': 'amd64', 'config': {}}):
            with self.subTest(config=invalid), self.assertRaises(ValueError):
                capabilities.label_config(invalid, value())

    def test_oci_and_docker_layout_final_digest_is_bound_to_the_labeled_config_without_layer_reads(self):
        for docker in (False, True):
            with self.subTest(docker=docker):
                layout = self.root / str(docker)
                old_config, old_manifest, old_index = fixture(layout, docker=docker)
                original_read = Path.read_bytes
                opened = []
                def read(path):
                    opened.append(path.name)
                    if path.name == 'b' * 64:
                        self.fail('filesystem layer was opened')
                    return original_read(path)
                with patch.object(Path, 'read_bytes', read):
                    final_digest = capabilities.label_layout(layout, value())
                index = json.loads((layout / 'index.json').read_bytes())
                descriptor = index['manifests'][0]
                manifest_raw = (layout / 'blobs/sha256' / final_digest[7:]).read_bytes()
                manifest = json.loads(manifest_raw)
                config_descriptor = manifest['config']
                config_raw = (layout / 'blobs/sha256' / config_descriptor['digest'][7:]).read_bytes()
                config = json.loads(config_raw)
                self.assertEqual(final_digest, descriptor['digest'])
                self.assertNotEqual(final_digest, old_index['manifests'][0]['digest'])
                self.assertEqual(final_digest, 'sha256:' + hashlib.sha256(manifest_raw).hexdigest())
                self.assertEqual(descriptor['size'], len(manifest_raw))
                self.assertEqual(config_descriptor['digest'], 'sha256:' + hashlib.sha256(config_raw).hexdigest())
                self.assertEqual(config_descriptor['size'], len(config_raw))
                self.assertEqual(capabilities.read_config(config), value())
                self.assertNotIn(final_digest, config['config']['Labels'][capabilities.LABEL])
                self.assertEqual(manifest['layers'], old_manifest['layers'])
                self.assertEqual(manifest['annotations'], old_manifest['annotations'])
                del config['config']['Labels'][capabilities.LABEL]
                self.assertEqual(config, old_config)
                comparable = copy.deepcopy(index)
                comparable['manifests'][0].update(digest=old_index['manifests'][0]['digest'],
                                                  size=old_index['manifests'][0]['size'])
                self.assertEqual(comparable, old_index)
                self.assertNotIn('b' * 64, opened)
                self.assertEqual(capabilities.label_layout(layout, value()), final_digest)

    def test_metadata_read_failures_and_atomic_root_failure_do_not_publish_a_partial_graph(self):
        layout = self.root / 'missing'
        fixture(layout)
        before = (layout / 'index.json').read_bytes()
        (layout / 'oci-layout').unlink()
        with self.assertRaises(ValueError):
            capabilities.label_layout(layout, value())
        self.assertEqual((layout / 'index.json').read_bytes(), before)
        layout = self.root / 'replace-failure'
        fixture(layout)
        before = (layout / 'index.json').read_bytes()
        with patch.object(capabilities.os, 'replace', side_effect=OSError('controlled write failure')):
            with self.assertRaises(OSError):
                capabilities.label_layout(layout, value())
        self.assertEqual((layout / 'index.json').read_bytes(), before)
        self.assertEqual(list(layout.glob('.capabilities-*')), [])

    def test_layout_rejects_corrupt_digest_size_platform_and_index_before_writing(self):
        for mode in ('manifest-digest', 'manifest-size', 'config-digest', 'config-size',
                     'platform', 'wrong-architecture', 'index', 'media-type', 'config-link'):
            with self.subTest(mode=mode):
                layout = self.root / mode
                config, manifest, index = fixture(layout)
                if mode == 'manifest-digest':
                    (layout / 'blobs/sha256' / index['manifests'][0]['digest'][7:]).write_text('{}')
                elif mode == 'manifest-size':
                    index['manifests'][0]['size'] += 1
                elif mode == 'config-digest':
                    (layout / 'blobs/sha256' / manifest['config']['digest'][7:]).write_text('{}')
                elif mode == 'config-size':
                    manifest['config']['size'] += 1
                    updated = blob(layout, manifest, OCI_IMAGE)
                    index['manifests'][0].update(updated)
                elif mode == 'platform':
                    index['manifests'][0]['platform']['architecture'] = 'arm64'
                elif mode == 'wrong-architecture':
                    config['architecture'] = 'arm64'
                    manifest['config'] = blob(layout, config, OCI_CONFIG)
                    index['manifests'][0].update(blob(layout, manifest, OCI_IMAGE))
                elif mode == 'index':
                    index['manifests'].append(copy.deepcopy(index['manifests'][0]))
                elif mode == 'media-type':
                    index['manifests'][0]['mediaType'] = 'application/vnd.oci.image.index.v1+json'
                elif mode == 'config-link':
                    path = layout / 'blobs/sha256' / manifest['config']['digest'][7:]
                    target = self.root / 'outside-config'
                    target.write_bytes(path.read_bytes())
                    path.unlink()
                    path.symlink_to(target)
                (layout / 'index.json').write_bytes(capabilities.canonical(index))
                before = (layout / 'index.json').read_bytes()
                with self.assertRaises(ValueError):
                    capabilities.label_layout(layout, value())
                self.assertEqual((layout / 'index.json').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()

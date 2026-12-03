"""Bind native BuildKit acceptance to its image and exact worker source files."""
import copy
import hashlib
from pathlib import Path
import tempfile
import unittest

import buildkit_proof


WORKER_FILES = ('builder/buildkit/command.go', 'builder/build/dockerfile_build.go',
                'builder/sources/image.go', 'config/configs/rbdcomponent/chaos_config.go')
CHECKS = ('container_run', 'cgroup_wrapper', 'local_cache', 'registry_cache',
          'push', 'vm_uncompressed', 'kubernetes_pod')
KIND_IMAGE = 'docker.io/kindest/node:v1.30.4@sha256:' + 'd' * 64
MODERN_KIND_IMAGE = 'docker.io/kindest/node:v1.37.0@sha256:' + 'e' * 64


def fixture():
    manifest = {'images': {'buildkit': 'docker.io/moby/buildkit:v0.35.1@sha256:' + 'a' * 64},
                'worker_sha256': {path: 'b' * 64 for path in WORKER_FILES},
                'smoke_architectures': ['amd64', 'arm64']}
    manifest['buildkit'] = {'image': manifest['images']['buildkit'], 'kind_image': KIND_IMAGE}
    manifest['buildkit_smoke'] = {arch: proof(manifest, arch) for arch in ('amd64', 'arm64')}
    return manifest


def proof(manifest, arch):
    return {'schema_version': 1, 'image': manifest['images']['buildkit'], 'architecture': arch,
            'kind_image': manifest['buildkit']['kind_image'],
            'worker_sha256': copy.deepcopy(manifest['worker_sha256']),
            'checks': {name: True for name in CHECKS}, 'kernel': '6.8.0-fixture', 'cgroup': 'v2'}


class BuildKitProofTests(unittest.TestCase):
    def test_repaired_image_requires_both_locked_native_provenance_records(self):
        manifest = fixture()
        manifest['snapshot'] = '1' * 16
        locked = copy.deepcopy(manifest['buildkit'])
        locked['repair'] = {'recipe_sha256': 'f' * 64, 'go_image': 'compiler@sha256:' + 'e' * 64}
        manifest['buildkit'].update(repair=copy.deepcopy(locked['repair']), upstream_image=locked['image'],
            image='registry.example.invalid/buildkit:candidate@sha256:' + 'c' * 64)
        manifest['images']['buildkit'] = manifest['buildkit']['image']
        children = {arch: 'registry.example.invalid/buildkit:candidate-' + arch + '@sha256:' + digit * 64
                    for arch, digit in [('amd64', 'a'), ('arm64', 'b')]}
        manifest['buildkit']['children'] = children
        manifest['buildkit']['native_images'] = {arch: {'image': child, 'architecture': arch,
            'snapshot': manifest['snapshot'], 'upstream_image': locked['image'], 'repair': copy.deepcopy(locked['repair']),
            'evidence_sha256': 'd' * 64} for arch, child in children.items()}
        self.assertTrue(buildkit_proof.verify_lock(locked, manifest))
        for invalid in ('missing', 'recipe', 'digest', 'arch', 'snapshot'):
            with self.subTest(invalid=invalid):
                changed = copy.deepcopy(manifest)
                record = changed['buildkit']['native_images']['arm64']
                if invalid == 'missing':
                    changed['buildkit']['native_images'].pop('arm64')
                elif invalid == 'recipe':
                    record['repair']['recipe_sha256'] = '0' * 64
                elif invalid == 'digest':
                    record['image'] = children['amd64']
                else:
                    record['architecture' if invalid == 'arch' else invalid] = 'wrong'
                with self.assertRaises(ValueError):
                    buildkit_proof.verify_lock(locked, changed)

    def test_source_hashes_cover_only_the_fixed_worker_contract_and_reject_stale_code(self):
        self.assertEqual(buildkit_proof.WORKER_FILES, WORKER_FILES)
        self.assertEqual(tuple(buildkit_proof.CHECKS), CHECKS)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            expected = {}
            for path in WORKER_FILES:
                data = ('fixture source ' + path).encode()
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                expected[path] = hashlib.sha256(data).hexdigest()
            self.assertEqual(buildkit_proof.source_hashes(root), expected)
            self.assertTrue(buildkit_proof.verify_sources(expected, root))
            (root / WORKER_FILES[0]).write_text('changed worker command')
            with self.assertRaisesRegex(ValueError, 'worker|source'):
                buildkit_proof.verify_sources(expected, root)

    def test_worker_hash_map_rejects_missing_extra_invalid_and_linked_sources(self):
        mapping = {path: 'a' * 64 for path in WORKER_FILES}
        for invalid in (None, {}, {key: value for key, value in mapping.items() if key != WORKER_FILES[0]},
                        {**mapping, '../outside': 'a' * 64}, {**mapping, WORKER_FILES[0]: 'not-a-hash'},
                        {**mapping, WORKER_FILES[0]: 'A' * 64}, {**mapping, WORKER_FILES[0]: True}):
            with self.subTest(mapping=invalid), self.assertRaises(ValueError):
                buildkit_proof.verify_sources(invalid, '/not-read-for-invalid-mapping')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path in WORKER_FILES:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('worker fixture')
            target = root / WORKER_FILES[0]
            target.unlink()
            outside = root / 'outside.go'
            outside.write_text('linked source')
            target.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'source|link'):
                buildkit_proof.source_hashes(root)
            target.unlink()
            with self.assertRaises(ValueError):
                buildkit_proof.source_hashes(root)

    def test_native_proofs_bind_both_architectures_without_mutating_the_manifest(self):
        manifest = fixture()
        original = copy.deepcopy(manifest)
        for arch in ('amd64', 'arm64'):
            self.assertTrue(buildkit_proof.validate_result(manifest, manifest['buildkit_smoke'][arch], arch))
        self.assertTrue(buildkit_proof.verify_ready(manifest))
        self.assertEqual(manifest, original)

    def test_native_proof_rejects_wrong_schema_image_architecture_and_worker_hashes(self):
        manifest = fixture()
        original = manifest['buildkit_smoke']['amd64']
        cases = []
        for key, value in [('schema_version', 0), ('schema_version', True), ('architecture', 'arm64'),
                           ('image', original['image'].replace('a' * 64, 'c' * 64)),
                           ('image', 'docker.io/moby/buildkit:latest')]:
            cases.append({**original, key: value})
        for value in (None, {}, {**original['worker_sha256'], WORKER_FILES[0]: 'c' * 64},
                      {**original['worker_sha256'], '../outside': 'd' * 64},
                      {**original['worker_sha256'], WORKER_FILES[0]: 'not-a-hash'}):
            cases.append({**original, 'worker_sha256': value})
        for invalid in (None, [], *cases):
            with self.subTest(proof=invalid), self.assertRaises(ValueError):
                buildkit_proof.validate_result(manifest, invalid, 'amd64')
        with self.assertRaises(ValueError):
            buildkit_proof.validate_result(manifest, original, '386')
        for invalid in ({}, {'images': manifest['images']},
                        {**manifest, 'worker_sha256': {}}, {**manifest, 'images': {}},
                        {**manifest, 'images': {'buildkit': 'docker.io/moby/buildkit:latest'}}):
            with self.subTest(manifest=invalid), self.assertRaises(ValueError):
                buildkit_proof.validate_result(invalid, original, 'amd64')

    def test_native_proof_requires_every_real_check_as_a_strict_boolean(self):
        manifest = fixture()
        original = manifest['buildkit_smoke']['amd64']
        checks = original['checks']
        cases = [None, {}, {**checks, 'extra': True}]
        for name in CHECKS:
            cases.append({key: value for key, value in checks.items() if key != name})
            for value in (False, 1, 'true'):
                cases.append({**checks, name: value})
        for invalid in cases:
            with self.subTest(checks=invalid), self.assertRaises(ValueError):
                buildkit_proof.validate_result(manifest, {**original, 'checks': invalid}, 'amd64')

    def test_kind_proof_requires_the_exact_locked_baseline_node_image(self):
        manifest = fixture()
        original = manifest['buildkit_smoke']['amd64']
        for invalid in (None, '', 'docker.io/kindest/node:v1.30.4', MODERN_KIND_IMAGE):
            with self.subTest(kind_image=invalid), self.assertRaisesRegex(ValueError, 'Kind|node|kind'):
                buildkit_proof.validate_result(manifest, {**original, 'kind_image': invalid}, 'amd64')
        legacy = {key: value for key, value in original.items() if key != 'kind_image'}
        with self.assertRaisesRegex(ValueError, 'Kind|node|kind'):
            buildkit_proof.validate_result(manifest, legacy, 'amd64')
        for metadata in (None, {}, {'image': manifest['images']['buildkit']},
                         {'image': manifest['images']['buildkit'], 'kind_image': 'kindest/node:latest'},
                         {'image': 'moby/buildkit:other@sha256:' + 'f' * 64, 'kind_image': KIND_IMAGE}):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                buildkit_proof.validate_result({**manifest, 'buildkit': metadata}, original, 'amd64')
        changed = copy.deepcopy(manifest)
        changed['buildkit_smoke']['arm64']['kind_image'] = MODERN_KIND_IMAGE
        with self.assertRaisesRegex(ValueError, 'Kind|node|kind'):
            buildkit_proof.verify_ready(changed)

    def test_native_proof_requires_observed_kernel_and_cgroup_strings(self):
        manifest = fixture()
        original = manifest['buildkit_smoke']['amd64']
        for key in ('kernel', 'cgroup'):
            for value in (None, '', ' \t\n', True, []):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    buildkit_proof.validate_result(manifest, {**original, key: value}, 'amd64')

    def test_ready_rejects_legacy_missing_or_cross_architecture_native_evidence(self):
        manifest = fixture()
        cases = [{key: value for key, value in manifest.items() if key != 'buildkit_smoke'},
                 {**manifest, 'buildkit_smoke': {}},
                 {**manifest, 'buildkit_smoke': {'amd64': manifest['buildkit_smoke']['amd64']}},
                 {**manifest, 'buildkit_smoke': {**manifest['buildkit_smoke'], '386': {}}},
                 {**manifest, 'buildkit_smoke': {**manifest['buildkit_smoke'],
                                               'arm64': manifest['buildkit_smoke']['amd64']}}]
        for arches in (None, ['amd64'], ['amd64', 'amd64'], ['amd64', 'arm64', '386'], [{}, []]):
            cases.append({**manifest, 'smoke_architectures': arches})
        for invalid in cases:
            with self.subTest(manifest=invalid), self.assertRaises(ValueError):
                buildkit_proof.verify_ready(invalid)


if __name__ == '__main__':
    unittest.main()

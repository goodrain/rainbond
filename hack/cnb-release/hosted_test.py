"""Real streaming archive checks; external reads/uploads are hermetic."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import hosted
import buildkit_proof
import inventory
import release

KIND_IMAGE = 'docker.io/kindest/node:v1.30.4@sha256:' + 'd' * 64


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(root):
    bodies = {'https://downloads.example.com/a-amd64.tgz': b'amd64 bytes',
              'https://downloads.example.com/b-arm64.tgz': b'arm64 bytes',
              'https://downloads.example.com/c-shared.tgz': b'shared upstream sha512 bytes'}
    artifacts = []
    for i, (url, data) in enumerate(bodies.items()):
        artifact = {'id': 'tool', 'version': '1.0', 'buildpack': 'paketo-buildpacks/tool@1.0',
                    'uri': url, 'path': url.rsplit('/', 1)[-1],
                    'architectures': [['amd64'], ['arm64'], ['amd64', 'arm64']][i],
                    'sha256': sha(data)}
        if i == 2:
            artifact['checksum'] = 'sha512:' + hashlib.sha512(data).hexdigest()
            artifact['sha256'] = ''
        artifacts.append(artifact)
    manifest = {'schema_version': 1, 'release': 'v6.11.1-release', 'snapshot': '123456789abcdef0',
                'buildpacks': [], 'artifacts': artifacts, 'languages': {},
                'nginx_buildpack_version': '1.3.8',
                'dependency_mirror': 'https://cdn.example.com/cnb/releases/123456789abcdef0/dependencies',
                'images': {name: 'registry.example.com/rainbond/' + name + ':1@sha256:' + 'a' * 64
                           for name in ('builder', 'run', 'php_builder', 'php_run', 'buildkit')},
                'worker_sha256': {name: 'b' * 64 for name in buildkit_proof.WORKER_FILES}}
    manifest['buildkit'] = {'image': manifest['images']['buildkit'], 'kind_image': KIND_IMAGE}
    path = root / 'base.json'
    release.write_json(path, manifest)
    return path, manifest, bodies


def native_result(manifest, arch):
    result = copy.deepcopy(manifest)
    result['smoke_architectures'] = [arch]
    result['buildkit_smoke'] = {arch: {
        'schema_version': 1, 'image': manifest['images']['buildkit'], 'architecture': arch,
        'kind_image': manifest['buildkit']['kind_image'],
        'worker_sha256': copy.deepcopy(manifest['worker_sha256']),
        'checks': {name: True for name in buildkit_proof.CHECKS},
        'kernel': '6.8.0-fixture', 'cgroup': 'v2'}}
    return result


# capability_id: rainbond.release.cnb-hosted
class HostedTests(unittest.TestCase):
    def run_package(self, root, path, bodies, kind, arch, uploads=None):
        work = root / (kind + '-' + arch)
        output = root / 'parts' / (kind + '-' + arch + '.json')
        args = SimpleNamespace(manifest=path, kind=kind, architecture=arch, work_dir=work,
                               output=output, tos_prefix='tos://release-bucket/cnb', tosutil='tosutil')
        uploaded = uploads if uploads is not None else []
        def upload(source, destination, tool):
            source = Path(source)
            uploaded.append((destination, source.read_bytes()))
            # Only one downloaded artifact may occupy the scratch resource cache.
            resources = work / 'resources'
            if '/dependencies/' in destination:
                self.assertEqual(sum(item.is_file() for item in resources.rglob('*')), 1)
        def open_public(request, **kwargs):
            if request.full_url in bodies:
                return io.BytesIO(bodies[request.full_url])
            if '/packages/' in request.full_url:
                package_path = work / 'packages' / request.full_url.rsplit('/', 1)[-1]
                return io.BytesIO(package_path.read_bytes())
            raise AssertionError('unexpected external read ' + request.full_url)
        with patch.object(inventory, '_safe_open', open_public), patch.object(release, 'upload_verified', upload), \
                patch.object(release, 'archive_images', side_effect=lambda images, destination: Path(destination).write_bytes(b'all image manifest blobs')):
            hosted.package(args)
        return output, work, uploaded

    def test_dependency_package_verifies_streams_deletes_and_records_real_sha256(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, base, bodies = fixture(root)
            output, work, uploads = self.run_package(root, path, bodies, 'dependencies', 'amd64')
            part = json.loads(output.read_text())
            self.assertEqual(part['base_manifest_sha256'], release.sha256(path))
            self.assertEqual({a['path'] for a in part['artifacts']}, {'a-amd64.tgz', 'c-shared.tgz'})
            self.assertTrue(all(a['sha256'] for a in part['artifacts']))
            self.assertEqual(sum(item.is_file() for item in (work / 'resources').rglob('*')), 0)
            package = part['package']
            package_path = work / 'packages' / package['name']
            self.assertEqual(release.sha256(package_path), package['sha256'])
            self.assertEqual(package_path.stat().st_size, package['size'])
            self.assertTrue(package['url'].endswith('/' + package['sha256'] + '/' + package['name']))
            with tarfile.open(package_path, 'r:gz') as archive:
                self.assertEqual(archive.getnames()[-1], 'manifest.json')
                bundled = json.load(archive.extractfile('manifest.json'))
                self.assertEqual({a['path'] for a in bundled['artifacts']}, {'a-amd64.tgz', 'c-shared.tgz'})
                for artifact in bundled['artifacts']:
                    self.assertEqual(sha(archive.extractfile(artifact['path']).read()), artifact['sha256'])
                    self.assertEqual(artifact['architectures'], ['amd64'])
            self.assertEqual(len(uploads), 3)
            # Repeating independently produces the same archive and content URL.
            again = root / 'again'
            again.mkdir()
            output2, _, _ = self.run_package(again, path, bodies, 'dependencies', 'amd64')
            self.assertEqual(part['package'], json.loads(output2.read_text())['package'])
            self.assertEqual(base['artifacts'][-1]['sha256'], '')

    def test_corrupted_upstream_never_uploads_or_records_that_artifact(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, bodies = fixture(root)
            bodies['https://downloads.example.com/a-amd64.tgz'] = b'corrupt bytes'
            uploads = []
            with self.assertRaisesRegex(ValueError, 'checksum'):
                self.run_package(root, path, bodies, 'dependencies', 'amd64', uploads)
            self.assertEqual(uploads, [])
            self.assertFalse((root / 'parts/dependencies-amd64.json').exists())

    def test_public_package_mismatch_cannot_emit_a_success_part(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, _ = fixture(root)
            work = root / 'images'
            output = root / 'part.json'
            args = SimpleNamespace(manifest=path, kind='images', architecture='all', work_dir=work,
                                   output=output, tos_prefix='tos://release-bucket/cnb', tosutil='tosutil')
            with (patch.object(release, 'upload_verified'),
                  patch.object(release, 'archive_images', side_effect=lambda images, destination: Path(destination).write_bytes(b'image index')),
                  patch.object(inventory, '_safe_open', return_value=io.BytesIO(b'wrong public bytes'))):
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    hosted.package(args)
            self.assertFalse(output.exists())

    def test_images_package_requires_the_buildkit_image_before_archiving_or_uploading(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, manifest, _ = fixture(root)
            manifest['images'].pop('buildkit')
            release.write_json(path, manifest)
            args = SimpleNamespace(manifest=path, kind='images', architecture='all', work_dir=root / 'work',
                                   output=root / 'part.json', tos_prefix='tos://release-bucket/cnb', tosutil='tosutil')
            with patch.object(release, 'archive_images') as archive, patch.object(release, 'upload_verified') as upload:
                with self.assertRaisesRegex(ValueError, 'image|BuildKit|buildkit'):
                    hosted.package(args)
            archive.assert_not_called()
            upload.assert_not_called()
            self.assertFalse(args.output.exists())

    def test_exact_three_parts_assemble_and_missing_or_conflicting_parts_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, bodies = fixture(root)
            for kind, arch in [('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')]:
                self.run_package(root, path, bodies, kind, arch)
            output = root / 'assembled.json'
            args = SimpleNamespace(manifest=path, parts_dir=root / 'parts', output=output)
            hosted.assemble(args)
            result = json.loads(output.read_text())
            self.assertEqual(len(result['packages']), 3)
            self.assertEqual(len(result['artifacts']), 3)
            self.assertTrue(all(a['sha256'] for a in result['artifacts']))
            part_path = root / 'parts/dependencies-arm64.json'
            part = json.loads(part_path.read_text())
            original = copy.deepcopy(part)
            part['artifacts'][-1]['sha256'] = 'c' * 64
            release.write_json(part_path, part)
            with self.assertRaisesRegex(ValueError, 'conflict|checksum|artifact'):
                hosted.assemble(args)
            part = copy.deepcopy(original)
            part['base_manifest_sha256'] = 'd' * 64
            release.write_json(part_path, part)
            with self.assertRaisesRegex(ValueError, 'base|snapshot'):
                hosted.assemble(args)
            part_path.unlink()
            with self.assertRaisesRegex(ValueError, 'three|3|parts'):
                hosted.assemble(args)

    def test_assemble_rejects_omitted_resources_and_duplicate_architecture(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, bodies = fixture(root)
            for kind, arch in [('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')]:
                self.run_package(root, path, bodies, kind, arch)
            args = SimpleNamespace(manifest=path, parts_dir=root / 'parts', output=root / 'assembled.json')
            part_path = root / 'parts/dependencies-arm64.json'
            original = json.loads(part_path.read_text())
            part = copy.deepcopy(original)
            part['artifacts'] = []
            release.write_json(part_path, part)
            with self.assertRaisesRegex(ValueError, 'artifact|resource|missing'):
                hosted.assemble(args)
            part = copy.deepcopy(original)
            part['package']['architecture'] = 'amd64'
            release.write_json(part_path, part)
            with self.assertRaisesRegex(ValueError, 'selector|architecture|duplicate'):
                hosted.assemble(args)

    def test_merge_smoke_requires_two_unmodified_architecture_results(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, base, _ = fixture(root)
            results = root / 'results'
            results.mkdir()
            for arch in ('amd64', 'arm64'):
                release.write_json(results / (arch + '.json'), native_result(base, arch))
            args = SimpleNamespace(manifest=path, results_dir=results, output=root / 'smoke.json')
            hosted.merge_smoke(args)
            merged = json.loads(args.output.read_text())
            self.assertEqual(merged['smoke_architectures'], ['amd64', 'arm64'])
            self.assertEqual(set(merged['buildkit_smoke']), {'amd64', 'arm64'})
            self.assertTrue(buildkit_proof.verify_ready(merged))
            changed = copy.deepcopy(base)
            changed['release'] = 'v9.9.9-release'
            changed['smoke_architectures'] = ['arm64']
            release.write_json(results / 'arm64.json', changed)
            with self.assertRaisesRegex(ValueError, 'changed|match|base'):
                hosted.merge_smoke(args)
            release.write_json(results / 'arm64.json', native_result(base, 'amd64'))
            with self.assertRaisesRegex(ValueError, 'architecture|both|duplicate'):
                hosted.merge_smoke(args)

    def test_merge_smoke_preserves_both_checked_all_version_receipts_and_rejects_mixed_coverage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, base, _ = fixture(root)
            results = root / 'results'; results.mkdir()
            for arch in ('amd64', 'arm64'):
                value = native_result(base, arch)
                value['all_version_smoke'] = {arch: {'checked': arch}}
                release.write_json(results / (arch + '.json'), value)
            args = SimpleNamespace(manifest=path, results_dir=results, output=root / 'merged.json')
            with patch('selectable_smoke.validate_receipt') as validate:
                merged = hosted.merge_smoke(args)
                self.assertEqual(validate.call_count, 2)
                self.assertEqual(set(merged['all_version_smoke']), {'amd64', 'arm64'})
                release.write_json(results / 'arm64.json', native_result(base, 'arm64'))
                with self.assertRaisesRegex(ValueError, 'both all-version'):
                    hosted.merge_smoke(args)

    def test_merge_smoke_rejects_legacy_wrong_image_architecture_and_stale_worker_proofs(self):
        for case in ('legacy', 'missing', 'extra', 'image', 'architecture', 'worker', 'kubernetes', 'kind-image', 'missing-kind'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                path, base, _ = fixture(root)
                results = root / 'results'
                results.mkdir()
                release.write_json(results / 'amd64.json', native_result(base, 'amd64'))
                result = native_result(base, 'arm64')
                if case == 'legacy':
                    result.pop('buildkit_smoke')
                elif case == 'missing':
                    result['buildkit_smoke'] = {}
                elif case == 'extra':
                    result['buildkit_smoke']['amd64'] = native_result(base, 'amd64')['buildkit_smoke']['amd64']
                elif case == 'image':
                    result['buildkit_smoke']['arm64']['image'] = base['images']['buildkit'].replace('a' * 64, 'c' * 64)
                elif case == 'architecture':
                    result['buildkit_smoke']['arm64']['architecture'] = 'amd64'
                elif case == 'worker':
                    result['buildkit_smoke']['arm64']['worker_sha256'][buildkit_proof.WORKER_FILES[0]] = 'c' * 64
                elif case == 'kind-image':
                    result['buildkit_smoke']['arm64']['kind_image'] = 'docker.io/kindest/node:v1.37.0@sha256:' + 'e' * 64
                elif case == 'missing-kind':
                    result['buildkit_smoke']['arm64'].pop('kind_image')
                else:
                    result['buildkit_smoke']['arm64']['checks']['kubernetes_pod'] = False
                release.write_json(results / 'arm64.json', result)
                args = SimpleNamespace(manifest=path, results_dir=results, output=root / 'smoke.json')
                with self.assertRaises(ValueError):
                    hosted.merge_smoke(args)
                self.assertFalse(args.output.exists())

    def test_merge_smoke_propagates_final_ready_validation_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, base, _ = fixture(root)
            results = root / 'results'
            results.mkdir()
            for arch in ('amd64', 'arm64'):
                release.write_json(results / (arch + '.json'), native_result(base, arch))
            args = SimpleNamespace(manifest=path, results_dir=results, output=root / 'smoke.json')
            with patch.object(buildkit_proof, 'verify_ready', side_effect=ValueError('ready gate rejected')):
                with self.assertRaisesRegex(ValueError, 'ready gate'):
                    hosted.merge_smoke(args)
            self.assertFalse(args.output.exists())

    def test_rejects_invalid_kind_architecture_before_external_actions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, bodies = fixture(root)
            with self.assertRaises(ValueError):
                self.run_package(root, path, bodies, 'images', 'amd64')


if __name__ == '__main__':
    unittest.main()

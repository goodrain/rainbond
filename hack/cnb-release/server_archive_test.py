"""Actual deterministic server SDK archives; providers and disk are local fixtures."""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

import inventory
import server_archive as archive


def sha(data): return hashlib.sha256(data).hexdigest()


def fixture():
    bodies = {'a/sdk.tgz': b'amd64 upstream bytes' * 32, 'b/sdk.tgz': b'arm64 upstream bytes' * 48,
              'shared/source.tgz': b'shared SHA512 source' * 64}
    artifacts = []
    for i, (path, body) in enumerate(bodies.items()):
        record = {'id': 'sdk', 'version': '1.0', 'buildpack': 'paketo-buildpacks/sdk@1.0',
                  'uri': 'https://downloads.example.com/' + path, 'path': path,
                  'architectures': [('amd64',), ('arm64',), ('amd64', 'arm64')][i], 'sha256': sha(body)}
        record['architectures'] = list(record['architectures'])
        if i == 2: record.update(sha256='', checksum='sha512:' + hashlib.sha512(body).hexdigest())
        artifacts.append(record)
    manifest = {'schema_version': 1, 'release': 'v6.12.3-release', 'snapshot': '0123456789abcdef',
                'dependency_mirror': 'https://buildpack.example.com/cnb/releases/0123456789abcdef/dependencies',
                'buildpacks': [{'id': 'sdk', 'version': '1', 'arch': arch} for arch in ('amd64', 'arm64')],
                'artifacts': artifacts, 'languages': {}, 'nginx_buildpack_version': '1.3.8'}
    return manifest, json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode() + b'\n', bodies


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.namespace = Path(self.temp.name).resolve(); self.namespace.chmod(0o700)
        self.manifest, self.raw, self.bodies = fixture(); self.provided = []; self.paths = []
    def output(self, label='first', arch='amd64'):
        parent = self.namespace / label; parent.mkdir(mode=0o700)
        return parent / ('cnb-packages-' + arch + '.tar.gz')
    def provider(self, original, expected_path):
        # All earlier resources have been consumed and released before the next call.
        self.assertTrue(all(not path.exists() for path in self.paths))
        expected_path.write_bytes(self.bodies[original['path']]); expected_path.chmod(0o600)
        self.provided.append(copy.deepcopy(original)); self.paths.append(expected_path)
        completed = {**original, 'sha256': sha(self.bodies[original['path']])}
        return completed, expected_path
    def run_archive(self, output, arch='amd64', provider=None, raw=None, checksum=None):
        raw = raw or self.raw
        with mock.patch.object(archive.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 16 * archive.GIB})()):
            with archive.pack_lock(self.namespace):
                return archive.archive_dependencies(raw, arch, output, manifest_sha256=checksum or sha(raw),
                                                    resource_provider=provider or self.provider, namespace_dir=self.namespace)
    def test_exact_selected_resources_pending_sha_completion_inner_manifest_and_part(self):
        before = copy.deepcopy(self.manifest); output = self.output()
        part = self.run_archive(output)
        self.assertEqual(self.manifest, before)
        self.assertEqual(part['base_manifest_sha256'], sha(self.raw))
        self.assertEqual(set(part), {'base_manifest_sha256', 'artifacts', 'package'})
        self.assertEqual([row['path'] for row in part['artifacts']], ['a/sdk.tgz', 'shared/source.tgz'])
        self.assertTrue(all(row['sha256'] == sha(self.bodies[row['path']]) for row in part['artifacts']))
        self.assertEqual(part['artifacts'][-1]['architectures'], ['amd64', 'arm64'])
        self.assertTrue(all(not path.exists() for path in self.paths))
        with tarfile.open(output, 'r:gz') as stream:
            self.assertEqual(stream.getnames(), ['a/sdk.tgz', 'shared/source.tgz', 'manifest.json'])
            for member in stream:
                self.assertEqual((member.uid, member.gid, member.mtime, member.mode), (0, 0, 0, 0o644))
            inner = json.load(stream.extractfile('manifest.json'))
            self.assertTrue(all(row['architectures'] == ['amd64'] for row in inner['artifacts']))
            self.assertEqual({row['arch'] for row in inner['buildpacks']}, {'amd64'})
            self.assertTrue(inventory.validate_manifest(inner, require_complete=True))
            for row in inner['artifacts']:
                self.assertEqual(stream.extractfile(row['path']).read(), self.bodies[row['path']])
        package = part['package']
        self.assertEqual(package, {'name': output.name, 'architecture': 'amd64', 'kind': 'dependencies',
                                  'sha256': sha(output.read_bytes()), 'size': output.stat().st_size,
                                  'url': 'https://buildpack.example.com/cnb/releases/0123456789abcdef/packages/' + sha(output.read_bytes()) + '/' + output.name})
        self.assertNotIn('smoke_architectures', part)
        self.assertEqual(list(output.parent.glob('.cnb-sdk-*')), [])
    def test_deterministic_gzip_bytes_across_fresh_paths_and_arm_scope(self):
        one = self.output('one'); two = self.output('two')
        self.run_archive(one); self.run_archive(two)
        self.assertEqual(one.read_bytes(), two.read_bytes())
        arm = self.output('arm', 'arm64'); self.run_archive(arm, 'arm64')
        with tarfile.open(arm, 'r:gz') as stream:
            self.assertEqual(stream.getnames(), ['b/sdk.tgz', 'shared/source.tgz', 'manifest.json'])
    def test_only_pending_sha256_may_complete_provider_metadata(self):
        for key in ('id', 'architectures', 'uri', 'extra', 'known-sha'):
            output = self.output(key)
            def changed(record, expected):
                completed, path = self.provider(record, expected)
                if key == 'known-sha': completed['sha256'] = 'f' * 64
                elif key == 'extra': completed['size'] = len(self.bodies[record['path']])
                else: completed[key] = 'changed'
                return completed, path
            with self.subTest(key=key), self.assertRaises(archive.ArchiveError): self.run_archive(output, provider=changed)
            self.assertFalse(output.exists())
    def test_all_upstream_hashes_rechecked_even_when_completed_sha_matches_file(self):
        bad = copy.deepcopy(self.manifest); bad['artifacts'][-1]['checksum'] = 'sha512:' + '0' * 128
        raw = json.dumps(bad).encode(); output = self.output()
        with self.assertRaises(archive.ArchiveError): self.run_archive(output, raw=raw)
        self.assertFalse(output.exists())
    def test_extra_symlink_hardlink_or_escaped_provider_paths_never_delete_shared_data(self):
        shared = self.namespace / 'shared-cache'; shared.write_bytes(b'outside cache remains')
        for mode in ('extra', 'symlink', 'hardlink', 'outside'):
            output = self.output(mode)
            def invalid(record, expected):
                completed = {**record, 'sha256': sha(self.bodies[record['path']])}
                if mode == 'outside': return completed, shared
                if mode == 'symlink': expected.symlink_to(shared)
                elif mode == 'hardlink': os.link(shared, expected)
                else:
                    expected.write_bytes(self.bodies[record['path']]); (expected.parent / 'unexpected').write_bytes(b'extra')
                return completed, expected
            with self.subTest(mode=mode), self.assertRaises(archive.ArchiveError): self.run_archive(output, provider=invalid)
            self.assertEqual(shared.read_bytes(), b'outside cache remains')
            self.assertFalse(output.exists())
    def test_wrong_binding_arch_output_conflict_and_path_escape_fail_before_provider(self):
        existing = self.output('existing'); existing.write_bytes(b'keep existing')
        cases = [(self.output('sha'), 'amd64', '0' * 64), (self.output('arch'), 'all', sha(self.raw)),
                 (existing, 'amd64', sha(self.raw)), (self.namespace / '..' / 'cnb-packages-amd64.tar.gz', 'amd64', sha(self.raw))]
        for output, arch, checksum in cases:
            with self.subTest(output=output), self.assertRaises(archive.ArchiveError): self.run_archive(output, arch, checksum=checksum)
        self.assertEqual(self.provided, [])
        self.assertEqual(existing.read_bytes(), b'keep existing')
    def test_low_space_aborts_without_output_and_archive_requires_held_global_lock(self):
        output = self.output()
        with self.assertRaises(archive.ArchiveError):
            archive.archive_dependencies(self.raw, 'amd64', output, manifest_sha256=sha(self.raw), resource_provider=self.provider, namespace_dir=self.namespace)
        with mock.patch.object(archive.shutil, 'disk_usage', return_value=type('Disk', (), {'free': archive.GIB - 1})()):
            with self.assertRaises(archive.ArchiveError):
                with archive.pack_lock(self.namespace): pass
        self.assertEqual(self.provided, [])
        self.assertFalse(output.exists())
    def test_space_exhausted_after_provider_or_final_hash_failure_removes_own_output(self):
        output = self.output('late-disk')
        calls = 0
        def disk(path):
            nonlocal calls
            calls += 1
            return type('Disk', (), {'free': 16 * archive.GIB if calls < 4 else archive.GIB})()
        with mock.patch.object(archive.shutil, 'disk_usage', side_effect=disk):
            with archive.pack_lock(self.namespace), self.assertRaises(archive.ArchiveError):
                archive.archive_dependencies(self.raw, 'amd64', output, manifest_sha256=sha(self.raw), resource_provider=self.provider, namespace_dir=self.namespace)
        self.assertFalse(output.exists())
        self.assertTrue(all(not path.exists() for path in self.paths))
        output = self.output('late-hash')
        with mock.patch.object(archive, '_file_hash', side_effect=OSError('PUBLIC-DO-NOT-ECHO-HASH')):
            with self.assertRaises(archive.ArchiveError): self.run_archive(output)
        self.assertFalse(output.exists())

    def test_provider_exception_is_fixed_and_cleans_only_owned_work(self):
        output = self.output()
        def fail(record, expected): raise RuntimeError('PUBLIC-DO-NOT-ECHO-PROVIDER')
        with self.assertRaises(archive.ArchiveError) as caught: self.run_archive(output, provider=fail)
        self.assertNotIn('PUBLIC-DO-NOT-ECHO-PROVIDER', str(caught.exception))
        self.assertFalse(output.exists()); self.assertEqual(list(output.parent.glob('.cnb-sdk-*')), [])


class LockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.namespace = Path(self.temp.name).resolve(); self.namespace.chmod(0o700)
    def test_one_fixed_cross_process_lock_blocks_other_arch_or_images_then_releases(self):
        module_dir = str(Path(archive.__file__).parent)
        script = 'import sys;sys.path.insert(0,sys.argv[1]);import server_archive as a\ntry:\n with a.pack_lock(sys.argv[2],timeout_seconds=.05):pass\nexcept a.ArchiveError:sys.exit(9)\n'
        with archive.pack_lock(self.namespace):
            result = subprocess.run([sys.executable, '-c', script, module_dir, str(self.namespace)], capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 9)
            with self.assertRaises(archive.ArchiveError):
                with archive.pack_lock(self.namespace, timeout_seconds=0): pass
        with archive.pack_lock(self.namespace, timeout_seconds=0): pass
        lock = self.namespace / '.cnb-pack.lock'
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600); self.assertEqual(lock.stat().st_nlink, 1)
    def test_namespace_or_lock_link_and_permissions_are_rejected(self):
        self.namespace.chmod(0o755)
        with self.assertRaises(archive.ArchiveError):
            with archive.pack_lock(self.namespace): pass
        self.namespace.chmod(0o700)
        outside = self.namespace / 'keep'; outside.write_bytes(b'keep')
        lock = self.namespace / '.cnb-pack.lock'; lock.symlink_to(outside)
        with self.assertRaises(archive.ArchiveError):
            with archive.pack_lock(self.namespace): pass
        self.assertEqual(outside.read_bytes(), b'keep')


if __name__ == '__main__': unittest.main()

"""Manifest-bound storage subjects and hermetic immutable upload checks."""
import base64
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import stat
import struct
import sys
import tempfile
import unittest
from unittest import mock

import buildkit_proof
import remote_storage as storage

PUBLIC_CONFIG = b'PUBLIC-TEST-ONLY-CONFIG\n'
PAYLOAD = b'public verified package bytes' * 16


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture():
    snapshot = '0123456789abcdef'
    public = 'https://buildpack.example.com/cnb'
    manifest = {'schema_version': 1, 'release': 'v6.12.3-release', 'snapshot': snapshot,
                'dependency_mirror': public + '/releases/' + snapshot + '/dependencies',
                'buildpacks': [], 'languages': {}, 'nginx_buildpack_version': '1.3.8',
                'artifacts': [{'id': 'sdk', 'version': '1.0.0', 'buildpack': 'paketo-buildpacks/sdk@1.0.0',
                               'path': 'vendor/sdk.tgz', 'uri': 'https://downloads.example.com/vendor/sdk.tgz',
                               'architectures': ['amd64', 'arm64'], 'sha256': sha(PAYLOAD)}],
                'packages': []}
    for kind, arch in [('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')]:
        name = 'cnb-' + ('packages' if kind == 'dependencies' else 'images') + '-' + arch + '.tar.gz'
        manifest['packages'].append({'kind': kind, 'architecture': arch, 'name': name,
                                     'sha256': sha(PAYLOAD), 'size': len(PAYLOAD),
                                     'url': public + '/releases/' + snapshot + '/packages/' + sha(PAYLOAD) + '/' + name})
    image = 'docker.io/rainbond/buildkit@sha256:' + 'a' * 64
    kind_image = 'docker.io/kindest/node:v1.30.4@sha256:' + 'b' * 64
    manifest.update(images={'buildkit': image}, buildkit={'image': image, 'kind_image': kind_image},
                    worker_sha256={path: 'c' * 64 for path in buildkit_proof.WORKER_FILES},
                    smoke_architectures=['amd64', 'arm64'])
    manifest['buildkit_smoke'] = {arch: {'schema_version': 1, 'image': image, 'kind_image': kind_image,
                                      'architecture': arch, 'worker_sha256': manifest['worker_sha256'],
                                      'checks': {key: True for key in buildkit_proof.CHECKS},
                                      'kernel': '6.8-fixture', 'cgroup': 'v2'} for arch in ('amd64', 'arm64')}
    raw = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    binding = {'release': manifest['release'], 'snapshot': snapshot, 'manifest_sha256': sha(raw),
               'tos_prefix': 'tos://release-bucket/cnb', 'public_base': public}
    return manifest, raw, binding


class SubjectTests(unittest.TestCase):
    def select(self, selector, *, manifest=None, binding=None, checksum=None, size=None):
        base, raw, expected = fixture()
        if manifest is not None:
            raw = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode() + b'\n'
            expected['manifest_sha256'] = sha(raw)
        return storage.select_subject(raw, binding or expected, selector,
                                      source_sha256=checksum or sha(PAYLOAD), source_size=size or len(PAYLOAD))
    def test_all_four_subject_kinds_derive_only_current_manifest_destinations(self):
        for selector in ({'kind': 'dependencies', 'architecture': 'amd64'},
                         {'kind': 'dependencies', 'architecture': 'arm64'}, {'kind': 'images', 'architecture': 'all'}):
            result = self.select(selector)
            self.assertEqual(result['destination'], 'tos://release-bucket/cnb/releases/0123456789abcdef/packages/' + sha(PAYLOAD) + '/' + result['name'])
            self.assertEqual(result['kind'], selector['kind'])
            self.assertEqual(result['architecture'], selector['architecture'])
        result = self.select({'kind': 'raw', 'path': 'vendor/sdk.tgz'})
        self.assertEqual(result['destination'], 'tos://release-bucket/cnb/releases/0123456789abcdef/dependencies/vendor/sdk.tgz')
        self.assertEqual(result['url'], 'https://buildpack.example.com/cnb/releases/0123456789abcdef/dependencies/vendor/sdk.tgz')
        manifest, raw, binding = fixture()
        result = storage.select_subject(raw, binding, {'kind': 'metadata', 'name': 'cnb-release.json'}, source_sha256=sha(raw), source_size=len(raw))
        self.assertEqual(result['destination'], 'tos://release-bucket/cnb/releases/0123456789abcdef/manifests/' + sha(raw) + '/cnb-release.json')
    def test_exact_finalize_sidecar_and_early_resource_receipt_paths(self):
        manifest, raw, binding = fixture()
        sidecar = (sha(raw) + '  cnb-release.json\n').encode('ascii')
        result = storage.select_subject(raw, binding, {'kind': 'metadata', 'name': 'cnb-release.json.sha256'},
                                        source_sha256=sha(sidecar), source_size=len(sidecar))
        self.assertEqual(result['destination'], binding['tos_prefix'] + '/releases/' + binding['snapshot'] + '/manifests/' + sha(raw) + '/cnb-release.json.sha256')
        for changed in (sidecar.replace(b'  ', b' '), sidecar.replace(b'cnb-release.json', b'other.json'), sidecar.rstrip(b'\n')):
            with self.subTest(changed=changed), self.assertRaises(storage.Failure):
                storage.select_subject(raw, binding, {'kind': 'metadata', 'name': 'cnb-release.json.sha256'},
                                       source_sha256=sha(changed), source_size=len(changed))
        manifest.pop('buildkit_smoke')
        raw = json.dumps(manifest).encode(); binding['manifest_sha256'] = sha(raw)
        receipt = b'public receipt body validated by production caller'
        result = storage.select_subject(raw, binding, {'kind': 'resource_receipt', 'name': 'raw-resources.json'},
                                        source_sha256=sha(receipt), source_size=len(receipt))
        self.assertEqual(result['destination'], binding['tos_prefix'] + '/releases/' + binding['snapshot'] + '/resources/' + sha(receipt) + '/raw-resources.json')
        with self.assertRaises(storage.Failure):
            storage.select_subject(raw, binding, {'kind': 'resource_receipt', 'name': 'arbitrary.json'},
                                   source_sha256=sha(receipt), source_size=len(receipt))

    def test_mismatched_manifest_release_snapshot_and_public_base_are_rejected(self):
        _, raw, binding = fixture()
        mutations = [('release', 'v9.9.9-release'), ('snapshot', 'f' * 16), ('manifest_sha256', '0' * 64),
                     ('public_base', 'https://other.example.com/cnb'), ('tos_prefix', 'tos://bucket/cnb/../legacy'),
                     ('tos_prefix', 'tos://bucket/cnb/*'), ('public_base', 'https://127.0.0.1/cnb')]
        for key, value in mutations:
            with self.subTest(key=key), self.assertRaises(storage.Failure):
                storage.select_subject(raw, {**binding, key: value}, {'kind': 'images', 'architecture': 'all'}, source_sha256=sha(PAYLOAD), source_size=len(PAYLOAD))
        with self.assertRaises(storage.Failure):
            storage.select_subject(raw + b' ', binding, {'kind': 'images', 'architecture': 'all'}, source_sha256=sha(PAYLOAD), source_size=len(PAYLOAD))
    def test_no_wildcards_arbitrary_destinations_wrong_architectures_or_names(self):
        bad = [{'kind': 'raw', 'path': '*'}, {'kind': 'raw', 'path': '../sdk.tgz'},
               {'kind': 'raw', 'path': 'vendor/%2e%2e/sdk.tgz'}, {'kind': 'raw', 'path': 'vendor/missing.tgz'},
               {'kind': 'images', 'architecture': 'arm64'}, {'kind': 'dependencies', 'architecture': 'all'},
               {'kind': 'metadata', 'name': 'latest.json'}, {'kind': 'images', 'architecture': 'all', 'destination': 'tos://bucket/legacy'}]
        for selector in bad:
            with self.subTest(selector=selector), self.assertRaises(storage.Failure): self.select(selector)
    def test_package_missing_duplicate_stale_or_wrong_record_never_selects(self):
        for mutation in ('missing', 'duplicate', 'sha', 'size', 'name', 'url'):
            manifest, _, _ = fixture(); row = manifest['packages'][-1]
            if mutation == 'missing': manifest['packages'].pop()
            elif mutation == 'duplicate': manifest['packages'].append(copy.deepcopy(row))
            elif mutation == 'sha': row['sha256'] = 'd' * 64
            elif mutation == 'size': row['size'] += 1
            elif mutation == 'name': row['name'] = 'other.tar.gz'
            else: row['url'] = 'https://other.example.com/wrong.tar.gz'
            with self.subTest(mutation=mutation), self.assertRaises(storage.Failure):
                self.select({'kind': 'images', 'architecture': 'all'}, manifest=manifest)
    def test_raw_requires_one_complete_current_artifact_and_exact_file_hash(self):
        for mutation in ('pending', 'duplicate', 'wrong-uri', 'wrong-arch', 'wrong-size'):
            manifest, _, _ = fixture(); row = manifest['artifacts'][0]
            if mutation == 'pending': row['sha256'] = ''; row['checksum'] = 'sha512:' + 'a' * 128
            elif mutation == 'duplicate': manifest['artifacts'].append(copy.deepcopy(row))
            elif mutation == 'wrong-uri': row['uri'] = 'https://downloads.example.com/different.tgz'
            elif mutation == 'wrong-arch': row['architectures'] = ['*']
            else: row['size'] = len(PAYLOAD) + 1
            with self.subTest(mutation=mutation), self.assertRaises(storage.Failure):
                self.select({'kind': 'raw', 'path': 'vendor/sdk.tgz'}, manifest=manifest)
        with self.assertRaises(storage.Failure): self.select({'kind': 'raw', 'path': 'vendor/sdk.tgz'}, checksum='f' * 64)
    def test_metadata_requires_exact_current_bytes_and_existing_ready_gate(self):
        manifest, raw, binding = fixture()
        for wrong_sha, wrong_size in [('f' * 64, len(raw)), (sha(raw), len(raw) + 1)]:
            with self.assertRaises(storage.Failure):
                storage.select_subject(raw, binding, {'kind': 'metadata', 'name': 'cnb-release.json'}, source_sha256=wrong_sha, source_size=wrong_size)
        manifest.pop('buildkit_smoke')
        raw = json.dumps(manifest).encode(); binding['manifest_sha256'] = sha(raw)
        with self.assertRaises(storage.Failure):
            storage.select_subject(raw, binding, {'kind': 'metadata', 'name': 'cnb-release.json'}, source_sha256=sha(raw), source_size=len(raw))


class FakeMemory:
    def __init__(self, value): self.closed = False
    def __enter__(self): return '/proc/%d/fd/9001' % os.getpid()
    def __exit__(self, *args): self.closed = True


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.source = self.root / 'cache-file'
        self.source.write_bytes(PAYLOAD); self.source.chmod(0o400)
        self.client = self.root / 'tosutil'; header = bytearray(64)
        header[:6] = b'\x7fELF\x02\x01'; struct.pack_into('<H', header, 18, 62)
        self.client.write_bytes(header); self.client.chmod(0o500)
        self.manifest, self.raw, self.binding = fixture()
        self.envelope = {'schema_version': 1, 'tos_config_b64': base64.b64encode(PUBLIC_CONFIG).decode(),
                         'tos_config_sha256': sha(PUBLIC_CONFIG), 'client_path': str(self.client), 'client_sha256': sha(header),
                         'source_path': str(self.source), 'source_sha256': sha(PAYLOAD), 'source_size': len(PAYLOAD),
                         'disk_budget_bytes': 4 * storage.GIB, 'binding': self.binding,
                         'subject': {'kind': 'images', 'architecture': 'all'}}
        self.calls = []; self.memory = None; self.download = PAYLOAD; self.public = PAYLOAD
        self.status = storage.Completed(6, b'', b'StatusCode=404 Code=NoSuchKey')
    def memory_factory(self, data): self.memory = FakeMemory(data); return self.memory
    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs)); self.assertNotIn(PUBLIC_CONFIG.decode().strip(), repr(argv) + repr(kwargs))
        if argv[1] == 'stat': return self.status
        if argv[2].startswith('tos://'): Path(argv[3]).write_bytes(self.download)
        return storage.Completed(0, b'ignored', b'ignored')
    def exercise(self, **kwargs):
        with mock.patch.object(storage, 'require_linux'), mock.patch.object(storage.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 4 * storage.GIB})()):
            return storage.upload(self.envelope, self.raw, verified_memfd_client_sha256=self.envelope['client_sha256'], runner=self.runner,
                                  public_open=lambda req, **kw: contextlib.closing(io.BytesIO(self.public)), memory_factory=self.memory_factory, **kwargs)
    def test_missing_and_existing_subjects_use_full_authenticated_and_public_readbacks(self):
        for missing in (True, False):
            self.calls.clear(); self.status = storage.Completed(6, b'', b'Http status [404]') if missing else storage.Completed(0, b'', b'')
            result = self.exercise()
            self.assertEqual(result['state'], 'created' if missing else 'reused')
            self.assertEqual(len(self.calls), 3 if missing else 2)
            self.assertEqual(result['binding'], self.binding)
            self.assertEqual(result['subject'], self.envelope['subject'])
            self.assertTrue(self.memory.closed)
            self.assertFalse(Path(self.calls[0][1]['cwd']).exists())
            self.assertNotIn('tos_config', json.dumps(result))
    def test_403_nosuchbucket_truncated_and_unlabelled_404_never_create(self):
        for status in (storage.Completed(6, PUBLIC_CONFIG, b'StatusCode=403 Code=AccessDenied'),
                       storage.Completed(6, b'', b'StatusCode=404 Code=NoSuchBucket'), storage.Completed(6, b'404', b''),
                       storage.Completed(6, b'StatusCode=404', b'', True)):
            self.calls.clear(); self.status = status
            with self.subTest(status=status), self.assertRaises(storage.Failure) as caught: self.exercise()
            self.assertEqual(caught.exception.stage, storage.Stage.STAT)
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn(PUBLIC_CONFIG.decode(), str(caught.exception))
    def test_conflicting_existing_bytes_and_bad_new_readback_or_public_fail(self):
        for mode in ('existing', 'new', 'public'):
            self.calls.clear(); self.status = storage.Completed(0, b'', b'') if mode == 'existing' else storage.Completed(6, b'', b'StatusCode=404')
            self.download = b'wrong' if mode != 'public' else PAYLOAD
            self.public = b'wrong' if mode == 'public' else PAYLOAD
            with self.subTest(mode=mode), self.assertRaises(storage.Failure): self.exercise()
            if mode == 'existing': self.assertEqual(len(self.calls), 2)
            self.assertTrue(self.memory.closed)
    def test_stale_subject_client_source_and_binding_fail_before_auth(self):
        original = copy.deepcopy(self.envelope)
        for field in ('manifest', 'source', 'client', 'release', 'destination'):
            self.envelope = copy.deepcopy(original)
            if field == 'manifest': self.envelope['binding']['manifest_sha256'] = '0' * 64
            elif field in ('source', 'client'): self.envelope[field + '_sha256'] = '0' * 64
            elif field == 'release': self.envelope['binding']['release'] = 'v9.9.9-release'
            else: self.envelope['destination'] = 'tos://bucket/legacy'
            with self.subTest(field=field), self.assertRaises(storage.Failure): self.exercise()
            self.assertEqual(self.calls, [])
        self.envelope = original
        with self.assertRaises(storage.Failure):
            storage.upload(self.envelope, self.raw, runner=self.runner)
        self.assertEqual(self.calls, [])
    def test_readonly_probe_selects_manifest_subject_and_never_claims_object_integrity(self):
        self.status = storage.Completed(0, b'', b'')
        with mock.patch.object(storage, 'require_linux'):
            result = storage.probe(self.envelope, self.raw, runner=self.runner, memory_factory=self.memory_factory)
        self.assertEqual(len(self.calls), 1); self.assertEqual(self.calls[0][0][1], 'stat')
        self.assertTrue(result['memfd_config_read_accepted']); self.assertFalse(result['object_integrity_verified'])
    def test_hangup_cleans_private_state_and_restores_handler(self):
        previous = signal.getsignal(signal.SIGHUP)
        def stop(*args, **kwargs): os.kill(os.getpid(), signal.SIGHUP)
        self.runner = stop
        with self.assertRaises(storage.Failure): self.exercise()
        self.assertTrue(self.memory.closed)
        self.assertEqual(list(self.root.glob('cnb-tos-readback-*')), [])
        self.assertEqual(signal.getsignal(signal.SIGHUP), previous)
    def test_wrong_source_size_corrupt_client_and_symlink_fail_before_auth(self):
        original = copy.deepcopy(self.envelope)
        original_client = self.client.read_bytes()
        for wrong in ('size', 'client-arch', 'symlink'):
            self.client.chmod(0o700); self.client.write_bytes(original_client); self.client.chmod(0o500)
            self.envelope = copy.deepcopy(original)
            if wrong == 'size': self.envelope['source_size'] += 1
            elif wrong == 'client-arch':
                header = bytearray(self.client.read_bytes()); struct.pack_into('<H', header, 18, 183)
                self.client.chmod(0o700); self.client.write_bytes(header); self.client.chmod(0o500)
                self.envelope['client_sha256'] = sha(header)
            else:
                link = self.root / 'source-link'; link.symlink_to(self.source)
                self.envelope['source_path'] = str(link)
            with self.subTest(wrong=wrong), self.assertRaises(storage.Failure): self.exercise()
            self.assertEqual(self.calls, [])
        self.envelope = original
    def test_raw_and_metadata_file_uploads_share_the_same_verified_transport(self):
        for kind in ('raw', 'metadata'):
            self.calls.clear()
            if kind == 'raw':
                self.envelope['subject'] = {'kind': 'raw', 'path': 'vendor/sdk.tgz'}
            else:
                self.envelope['subject'] = {'kind': 'metadata', 'name': 'cnb-release.json'}
                self.source.chmod(0o600); self.source.write_bytes(self.raw); self.source.chmod(0o400)
                self.envelope['source_sha256'] = sha(self.raw); self.envelope['source_size'] = len(self.raw)
                self.download = self.public = self.raw
            result = self.exercise()
            self.assertIn('/dependencies/' if kind == 'raw' else '/manifests/', result['destination'])
            self.assertEqual(result['subject']['kind'], kind)

    def test_full_budget_but_only_extra_readback_free_space_is_enough(self):
        self.envelope['disk_budget_bytes'] = 2 * len(PAYLOAD) + storage.GIB
        free = type('Disk', (), {'free': len(PAYLOAD) + storage.GIB})()
        with mock.patch.object(storage, 'require_linux'), mock.patch.object(storage.shutil, 'disk_usage', return_value=free):
            result = storage.upload(self.envelope, self.raw, verified_memfd_client_sha256=self.envelope['client_sha256'], runner=self.runner,
                                    public_open=lambda req, **kw: contextlib.closing(io.BytesIO(self.public)), memory_factory=self.memory_factory)
        self.assertEqual(result['state'], 'created')
    def test_same_source_path_changed_after_upload_cannot_make_a_receipt(self):
        original_runner = self.runner
        def mutate(argv, **kwargs):
            result = original_runner(argv, **kwargs)
            if argv[1] == 'cp' and not argv[2].startswith('tos://'):
                self.source.chmod(0o600); self.source.write_bytes(b'changed')
            return result
        self.runner = mutate
        with self.assertRaises(storage.Failure): self.exercise()
        self.assertTrue(self.memory.closed)


    def test_crosssnapshot_raw_uses_provider_side_copy_never_local_upload(self):
        self.envelope['subject']={'kind':'raw','path':'vendor/sdk.tgz'}
        source_url=self.binding['public_base']+'/releases/'+'1'*16+'/dependencies/vendor/sdk.tgz'
        calls=[]
        def runner(argv,**kwargs):
            calls.append(argv)
            if argv[1]=='stat':return self.status
            if argv[2].startswith('tos://')and not argv[3].startswith('tos://'):Path(argv[3]).write_bytes(PAYLOAD)
            elif argv[2].startswith('tos://')and argv[3].startswith('tos://'):pass
            else:self.fail('unchanged raw bytes must not be uploaded from local server file')
            return storage.Completed(0,b'',b'')
        with mock.patch.object(storage,'require_linux'),mock.patch.object(storage.shutil,'disk_usage',return_value=type('Disk',(),{'free':4*storage.GIB})()):
            result=storage.copy_verified(self.envelope,self.raw,source_url,verified_memfd_client_sha256=self.envelope['client_sha256'],runner=runner,
                public_open=lambda request,**kwargs:contextlib.closing(io.BytesIO(PAYLOAD)),memory_factory=self.memory_factory)
        self.assertTrue(result['server_side_copy']);self.assertTrue(result['authenticated_whole_source_verified'])
        copies=[argv for argv in calls if argv[1]=='cp'and argv[2].startswith('tos://')and argv[3].startswith('tos://')]
        self.assertEqual(len(copies),1);self.assertNotIn('-pipe',copies[0]);self.assertEqual(copies[0][2],'tos://release-bucket/cnb/releases/'+'1'*16+'/dependencies/vendor/sdk.tgz')
    def test_wrong_old_source_hash_or_forbidden_prefix_cannot_copy(self):
        self.envelope['subject']={'kind':'raw','path':'vendor/sdk.tgz'}
        source_url=self.binding['public_base']+'/releases/'+'1'*16+'/dependencies/vendor/sdk.tgz';copies=[]
        def runner(argv,**kwargs):
            if argv[1]=='stat':return self.status
            if argv[3].startswith('tos://'):copies.append(argv)
            else:Path(argv[3]).write_bytes(b'wrong old object')
            return storage.Completed(0,b'',b'')
        with mock.patch.object(storage,'require_linux'),mock.patch.object(storage.shutil,'disk_usage',return_value=type('Disk',(),{'free':4*storage.GIB})()),self.assertRaises(storage.Failure):
            storage.copy_verified(self.envelope,self.raw,source_url,verified_memfd_client_sha256=self.envelope['client_sha256'],runner=runner,
                public_open=lambda request,**kwargs:contextlib.closing(io.BytesIO(PAYLOAD)),memory_factory=self.memory_factory)
        self.assertEqual(copies,[])
        with self.assertRaises(storage.Failure):storage.copy_verified(self.envelope,self.raw,'https://other.example.com/cnb/vendor/sdk.tgz',verified_memfd_client_sha256=self.envelope['client_sha256'])


class PrimitiveTests(unittest.TestCase):
    # capability_id: rainbond.release.native-private-memfd
    def test_memfd_accepts_both_native_arches_without_enabling_arm_tool_driver(self):
        with mock.patch.object(storage.platform, 'system', return_value='Linux'), \
                mock.patch.object(storage.Path, 'is_dir', return_value=True), \
                mock.patch.object(storage.os, 'memfd_create', create=True):
            for architecture in ('x86_64', 'amd64', 'aarch64', 'arm64'):
                with self.subTest(architecture=architecture), mock.patch.object(storage.platform, 'machine', return_value=architecture):
                    storage.require_memory_platform()
                    if architecture in ('aarch64', 'arm64'):
                        with self.assertRaises(storage.Failure):
                            storage.require_linux()
                    else:
                        storage.require_linux()
            for system, architecture in [('Darwin', 'arm64'), ('Linux', 's390x')]:
                with mock.patch.object(storage.platform, 'system', return_value=system), \
                        mock.patch.object(storage.platform, 'machine', return_value=architecture), self.assertRaises(storage.Failure):
                    storage.require_memory_platform()

    def test_bounded_envelope_and_duplicate_keys_do_not_echo_input(self):
        for raw in (b'x' * (storage.MAX_ENVELOPE + 1), b'{"private":"PUBLIC-NEVER-ECHO","private":"again"}'):
            with self.subTest(size=len(raw)), self.assertRaises(storage.Failure) as caught:
                storage.read_envelope(io.BytesIO(raw))
            self.assertNotIn('PUBLIC-NEVER-ECHO', str(caught.exception))
    def test_process_timeout_output_capture_and_no_home_override(self):
        import subprocess
        original = subprocess.Popen
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(storage.subprocess, 'Popen', wraps=original) as popen:
            result = storage.ProcessRunner()([sys.executable, '-c', 'print("PUBLIC-CHILD-OUTPUT")'], timeout=3, cwd=directory)
            self.assertEqual(result.stdout.strip(), b'PUBLIC-CHILD-OUTPUT')
            self.assertNotIn('PUBLIC-CHILD-OUTPUT', repr(result))
            self.assertNotIn('HOME', popen.call_args.kwargs['env'])
            self.assertEqual(popen.call_args.kwargs['env']['TMPDIR'], directory)
        with self.assertRaises(storage.Failure) as caught:
            storage.ProcessRunner()([sys.executable, '-c', 'import time;time.sleep(30)'], timeout=.05, cwd=None)
        self.assertEqual(caught.exception.code, storage.Code.TIMEOUT)
    @unittest.skipUnless(sys.platform.startswith('linux') and hasattr(os, 'memfd_create'), 'actual Linux memfd/proc test; this host lacks memfd')
    def test_actual_linux_parent_memfd_is_private_readable_and_closed(self):
        with storage.MemoryConfig(PUBLIC_CONFIG) as path:
            descriptor = int(path.rsplit('/', 1)[1])
            self.assertEqual(stat.S_IMODE(os.fstat(descriptor).st_mode), 0o600)
            result = storage.ProcessRunner()([sys.executable, '-c', 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())', path], timeout=3, cwd=None)
            self.assertEqual(result.stdout.strip(), sha(PUBLIC_CONFIG).encode())
        with self.assertRaises(OSError): os.fstat(descriptor)



class PrivateChildUmaskTests(unittest.TestCase):
    def test_tos_child_files_remain_private_when_server_umask_is0002(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();previous=os.umask(0o002)
            try:
                result=storage.ProcessRunner()([sys.executable,'-c',"from pathlib import Path;Path('private-child-output').write_bytes(b'public fixture')"],timeout=10,cwd=root)
            finally:os.umask(previous)
            self.assertEqual(result.returncode,0);self.assertEqual((root/'private-child-output').stat().st_mode&0o777,0o600)

class Python38ChildTests(unittest.TestCase):
    def test_legacy_child_creation_keeps_private_mode_and_restores_parent_umask(self):
        import subprocess
        original=subprocess.Popen
        def legacy(*args,**kwargs):
            self.assertNotIn('umask',kwargs)
            return original(*args,**kwargs)
        with tempfile.TemporaryDirectory()as d,mock.patch.object(storage,'_CHILD_UMASK',False),mock.patch.object(storage.subprocess,'Popen',side_effect=legacy):
            previous=os.umask(0o002)
            try:
                done=storage.ProcessRunner()([sys.executable,'-c',"open('private','w').close()"],timeout=10,cwd=d)
                current=os.umask(0o002);self.assertEqual(current,0o002)
            finally:os.umask(previous)
            self.assertEqual(done.returncode,0);self.assertEqual((Path(d)/'private').stat().st_mode&0o777,0o600)

if __name__ == '__main__': unittest.main()

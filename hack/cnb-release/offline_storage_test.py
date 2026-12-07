"""Local fixtures for the three fixed test-offline-set storage subjects."""
import base64
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

import buildkit_proof
import platform_test_bundle as legacy
import offline_storage as storage

BODY = b'public fixture image or bootstrap bytes' * 8
CONFIG = b'PUBLIC-NONCREDENTIAL-CONFIG-FIXTURE\n'


def sha(value): return hashlib.sha256(value).hexdigest()
def serialize(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode() + b'\n'


def fixture():
    snapshot = '6d76cd1fd77dcac7'; tag = 'dev-cnb-' + snapshot + '-12345.1'
    images = {role: 'docker.io/rainbond/' + role + ':fixture@sha256:' + 'a' * 64 for role in ('builder', 'run', 'php_builder', 'php_run', 'buildkit')}
    kind = 'docker.io/kindest/node:v1.30.4@sha256:' + 'b' * 64
    workers = {path: 'c' * 64 for path in buildkit_proof.WORKER_FILES}
    cnb = {'schema_version': 1, 'release': 'v0.0.0-release', 'snapshot': snapshot,
           'images': images, 'image_architectures': {role: ['amd64'] if role == 'php_builder' else ['amd64', 'arm64'] for role in images},
           'buildkit': {'image': images['buildkit'], 'kind_image': kind}, 'worker_sha256': workers,
           'smoke_architectures': ['amd64', 'arm64'], 'packages': []}
    cnb['buildkit_smoke'] = {arch: {'schema_version': 1, 'image': images['buildkit'], 'kind_image': kind,
                                   'architecture': arch, 'worker_sha256': workers,
                                   'checks': {key: True for key in buildkit_proof.CHECKS}, 'kernel': 'fixture', 'cgroup': 'v2'} for arch in ('amd64', 'arm64')}
    for kind_name, arch in [('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')]:
        cnb['packages'].append({'kind': kind_name, 'architecture': arch, 'name': 'cnb-' + kind_name + '-' + arch + '.tar.gz', 'sha256': 'd' * 64})
    cnb_raw = serialize(cnb)
    sources = {name: str(index) * 40 for index, name in enumerate(('rainbond', 'rainbond-console', 'rainbond-ui', 'rainbond-operator', 'rainbond-chart', 'appstore-sdk-python'), 1)}
    from offline_test_fixtures import sdk_archive
    sources['appstore-sdk-python']=sdk_archive()
    published = {'schema_version': 1, 'test_only': True, 'cnb_snapshot': snapshot,
                 'cnb_manifest_sha256': sha(cnb_raw), 'tag': tag, 'sources': sources, 'images': {}}
    for name in sorted(legacy.FRESH):
        owner = 'rainbond-console' if name == 'rainbond' else 'rainbond-ui' if name == 'rainbond-ui' else 'rainbond-operator' if name == 'rainbond-operator' else 'rainbond'
        base = 'docker.io/rainbond/' + name + ':' + tag
        published['images'][name] = {'image': base + '@sha256:' + 'e' * 64,
                                     'source_commit': sources[owner], 'children': {arch: base + '-' + arch + '@sha256:' + 'f' * 64 for arch in ('amd64', 'arm64')}}
    pub_raw = serialize(published)
    document = {'schema_version': 1, 'kind': 'rainbond-platform-test-offline-set', 'test_only': True,
                'snapshot': snapshot, 'platform_tag': tag, 'cnb_manifest_sha256': sha(cnb_raw),
                'platform_provenance_sha256': sha(pub_raw), 'artifacts': {
                    'platform_images': {'name': 'rainbond-platform-images-all.tar.zst', 'sha256': sha(BODY), 'bytes': len(BODY), 'proof_sha256': '1' * 64},
                    'bootstraps': {arch: {'name': tag + '-' + arch + '-bootstrap.tar.gz', 'sha256': sha(BODY), 'bytes': len(BODY), 'proof_sha256': '2' * 64} for arch in ('amd64', 'arm64')}}}
    raw = serialize(document)
    binding = {'document_sha256': sha(raw), 'cnb_manifest_sha256': sha(cnb_raw), 'platform_provenance_sha256': sha(pub_raw), 'snapshot': snapshot, 'platform_tag': tag}
    return document, raw, cnb, cnb_raw, published, pub_raw, binding


class SubjectTests(unittest.TestCase):
    def select(self, selector, *, mutate=None, checksum=None, size=None):
        document, raw, cnb, cnb_raw, pub, pub_raw, binding = fixture()
        if mutate:
            mutate(document)
            raw = serialize(document); binding['document_sha256'] = sha(raw)
        return storage.select_subject(raw, cnb_raw, pub_raw, binding, selector, source_sha256=checksum or sha(BODY), source_size=size or len(BODY))
    def test_exact_platform_archive_native_bootstraps_and_metadata_targets(self):
        for selector in ({'kind': 'platform_images'}, {'kind': 'bootstrap', 'architecture': 'amd64'}, {'kind': 'bootstrap', 'architecture': 'arm64'}):
            result = self.select(selector)
            self.assertEqual(result['destination'], storage.PREFIX + '/' + sha(BODY) + '/' + result['name'])
            self.assertEqual(result['url'], storage.PUBLIC + '/' + sha(BODY) + '/' + result['name'])
        _, raw, _, cnb_raw, _, pub_raw, binding = fixture()
        result = storage.select_subject(raw, cnb_raw, pub_raw, binding, {'kind': 'offline_set'}, source_sha256=sha(raw), source_size=len(raw))
        self.assertEqual(result['name'], binding['platform_tag'] + '-offline-set.json')
        self.assertEqual(result['destination'], storage.PREFIX + '/' + sha(raw) + '/' + result['name'])
    def test_no_other_selector_arch_prefix_filename_or_document_artifact(self):
        for selector in ({'kind': 'raw'}, {'kind': 'bootstrap', 'architecture': 'all'}, {'kind': 'offline_set', 'name': 'ready.json'},
                         {'kind': 'platform_images', 'destination': 'tos://other/legacy'}):
            with self.subTest(selector=selector), self.assertRaises(storage.Failure): self.select(selector)
        for field, value in [('name', 'other.tar.zst'), ('proof_sha256', ''), ('bytes', True), ('sha256', 'f' * 64)]:
            with self.subTest(field=field), self.assertRaises(storage.Failure):
                self.select({'kind': 'platform_images'}, mutate=lambda doc: doc['artifacts']['platform_images'].update({field: value}))
        with self.assertRaises(storage.Failure):
            self.select({'kind': 'platform_images'}, mutate=lambda doc: doc['artifacts'].update(extra={'name': 'extra'}))
    def test_all_three_original_byte_hashes_and_fixed_tag_snapshot_are_bound(self):
        _, raw, _, cnb_raw, _, pub_raw, binding = fixture()
        for field in binding:
            wrong = {**binding, field: '0' * 64}
            with self.subTest(field=field), self.assertRaises(storage.Failure):
                storage.select_subject(raw, cnb_raw, pub_raw, wrong, {'kind': 'platform_images'}, source_sha256=sha(BODY), source_size=len(BODY))
        for first, second, third in ((raw+b' ', cnb_raw, pub_raw), (raw, cnb_raw+b' ', pub_raw), (raw, cnb_raw, pub_raw+b' ')):
            with self.assertRaises(storage.Failure):
                storage.select_subject(first, second, third, binding, {'kind': 'platform_images'}, source_sha256=sha(BODY), source_size=len(BODY))
    def test_original_published_and_ready_contract_cannot_be_replaced_by_flags(self):
        document, _, cnb, _, pub, _, binding = fixture()
        cnb.pop('buildkit_smoke'); cnb_raw = serialize(cnb); pub['cnb_manifest_sha256'] = sha(cnb_raw); pub_raw = serialize(pub)
        document['cnb_manifest_sha256'] = binding['cnb_manifest_sha256'] = sha(cnb_raw)
        document['platform_provenance_sha256'] = binding['platform_provenance_sha256'] = sha(pub_raw)
        raw = serialize(document); binding['document_sha256'] = sha(raw)
        with self.assertRaises(storage.Failure):
            storage.select_subject(raw, cnb_raw, pub_raw, binding, {'kind': 'platform_images'}, source_sha256=sha(BODY), source_size=len(BODY))
    def test_metadata_bytes_must_be_the_exact_bound_document(self):
        _, raw, _, cnb_raw, _, pub_raw, binding = fixture()
        for checksum, size in ((sha(BODY), len(BODY)), (sha(raw), len(raw)+1)):
            with self.assertRaises(storage.Failure):
                storage.select_subject(raw, cnb_raw, pub_raw, binding, {'kind': 'offline_set'}, source_sha256=checksum, source_size=size)
    def test_helper_sri_failure_is_fail_closed(self):
        with mock.patch.object(storage, 'PRIMITIVES_SHA256', '0' * 64), self.assertRaises(storage.Failure): self.select({'kind': 'platform_images'})


class FakeMemory:
    def __init__(self, value): self.closed = False
    def __enter__(self): return '/proc/%d/fd/9001' % os.getpid()
    def __exit__(self, *args): self.closed = True


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source'; self.source.write_bytes(BODY); self.source.chmod(0o400)
        self.client = self.root / 'tosutil'; header = bytearray(64); header[:6] = b'\x7fELF\x02\x01'; struct.pack_into('<H',header,18,62)
        self.client.write_bytes(header); self.client.chmod(0o500)
        _, self.raw, _, self.cnb_raw, _, self.pub_raw, binding = fixture()
        self.envelope = {'schema_version': 1, 'tos_config_b64': base64.b64encode(CONFIG).decode(), 'tos_config_sha256': sha(CONFIG),
                         'client_path': str(self.client), 'client_sha256': sha(header), 'source_path': str(self.source),
                         'source_sha256': sha(BODY), 'source_size': len(BODY), 'disk_budget_bytes': 4*storage.GIB,
                         'binding': binding, 'subject': {'kind': 'platform_images'}}
        self.calls=[]; self.memory=None; self.download=BODY; self.public=BODY
        self.status=storage.Completed(6,b'',b'StatusCode=404 Code=NoSuchKey')
    def memory_factory(self, value): self.memory=FakeMemory(value); return self.memory
    def runner(self, argv, **kwargs):
        self.calls.append(argv); self.assertNotIn(CONFIG.decode().strip(),repr(argv)+repr(kwargs))
        if argv[1]=='stat': return self.status
        if argv[2].startswith('tos://'): Path(argv[3]).write_bytes(self.download)
        return storage.Completed(0,b'ignored',b'ignored')
    def exercise(self):
        with mock.patch.object(storage,'require_linux'), mock.patch.object(storage.shutil,'disk_usage',return_value=type('Disk',(),{'free':4*storage.GIB})()):
            return storage.upload(self.envelope,self.raw,self.cnb_raw,self.pub_raw,verified_memfd_client_sha256=self.envelope['client_sha256'],
                runner=self.runner,public_open=lambda req,**kw:contextlib.closing(io.BytesIO(self.public)),memory_factory=self.memory_factory)
    def test_upload_and_reuse_verify_both_whole_readbacks_without_native_ready_claim(self):
        for missing in (True,False):
            self.calls.clear(); self.status=storage.Completed(6,b'',b'StatusCode=404') if missing else storage.Completed(0,b'',b'')
            result=self.exercise(); self.assertEqual(result['state'],'created' if missing else 'reused')
            self.assertEqual(len(self.calls),3 if missing else 2); self.assertTrue(self.memory.closed)
            self.assertTrue(result['test_only']); self.assertNotIn('ready',result); self.assertNotIn('native_pass',result)
    def test_auth_bucket_errors_existing_conflict_and_public_mismatch_never_succeed(self):
        for message in (b'StatusCode=403 Code=AccessDenied',b'StatusCode=404 Code=NoSuchBucket',b'404'):
            self.calls.clear(); self.status=storage.Completed(6,CONFIG,message)
            with self.subTest(message=message),self.assertRaises(storage.Failure):self.exercise()
            self.assertEqual(len(self.calls),1)
        self.status=storage.Completed(0,b'',b'');self.download=b'wrong';self.calls.clear()
        with self.assertRaises(storage.Failure):self.exercise()
        self.assertEqual(len(self.calls),2)
        self.download=BODY;self.public=b'wrong'
        with self.assertRaises(storage.Failure):self.exercise()
    def test_client_or_original_document_changed_fails_before_auth(self):
        for field in ('client','document'):
            self.calls.clear()
            if field=='client':self.envelope['client_sha256']='0'*64
            else:self.envelope['client_sha256']=sha(self.client.read_bytes());self.raw+=b' '
            with self.subTest(field=field),self.assertRaises(storage.Failure):self.exercise()
            self.assertEqual(self.calls,[])


if __name__=='__main__':unittest.main()

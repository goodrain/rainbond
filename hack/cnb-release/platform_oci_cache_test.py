"""Real 19-image Docker/OCI closure fixtures; no registry or image execution."""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

import offline_storage_test
import platform_oci_cache as cache


def sha(raw): return hashlib.sha256(raw).hexdigest()
def raw(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def graph_fixture(root, *, wrong_native_arch=False):
    _, _, cnb, cnb_raw, published, _, _ = offline_storage_test.fixture()
    cnb['dependency_mirror']='https://buildpack.rainbond.com/cnb/releases/'+cnb['snapshot']+'/dependencies'
    cnb_raw=raw(cnb)+b'\n';published['cnb_manifest_sha256']=sha(cnb_raw)
    blobs = {}; metadata = {}; indexes = {}; configs = {}
    def blob(body, kind):
        digest = 'sha256:' + sha(body); blobs[digest] = body
        if kind in (cache.INDEX_DOCKER, cache.IMAGE_DOCKER, cache.IMAGE_OCI, cache.ARTIFACT): metadata[digest] = body
        elif kind in ('application/vnd.docker.container.image.v1+json', 'application/vnd.oci.image.config.v1+json'): configs[digest] = body
        return {'mediaType': kind, 'digest': digest, 'size': len(body)}
    def index(name, baseline=False):
        children = {}; rows = []
        for arch in ('amd64', 'arm64'):
            payload = ('public layer ' + name + arch).encode()
            content = io.BytesIO()
            with tarfile.open(fileobj=content, mode='w', format=tarfile.USTAR_FORMAT) as filesystem:
                member = tarfile.TarInfo('fixture.txt'); member.size = len(payload); member.mode = 0o644
                filesystem.addfile(member, io.BytesIO(payload))
            uncompressed = content.getvalue()
            config = blob(raw({'architecture': 'arm64' if wrong_native_arch and not baseline and arch == 'amd64' else arch,
                               'os': 'linux', 'config': {}, 'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + sha(uncompressed)]}}),
                          'application/vnd.docker.container.image.v1+json')
            layer = blob(gzip.compress(uncompressed, mtime=0), 'application/vnd.docker.image.rootfs.diff.tar.gzip')
            desc = blob(raw({'schemaVersion': 2, 'mediaType': cache.IMAGE_DOCKER, 'config': config, 'layers': [layer]}), cache.IMAGE_DOCKER)
            desc['platform'] = {'os': 'linux', 'architecture': arch}; rows.append(desc); children[arch] = desc['digest']
        if baseline:
            config = blob(raw({'architecture': 'unknown', 'os': 'unknown', 'fixture': name}), 'application/vnd.oci.image.config.v1+json')
            attestation = blob(raw({'statement': 'retained original attestation', 'fixture': name}), 'application/vnd.in-toto+json')
            desc = blob(raw({'schemaVersion': 2, 'mediaType': cache.IMAGE_OCI, 'config': config, 'layers': [attestation], 'subject': {k: v for k, v in rows[0].items() if k != 'platform'}}), cache.IMAGE_OCI)
            desc['platform'] = {'os': 'unknown', 'architecture': 'unknown'}; rows.append(desc)
        desc = blob(raw({'schemaVersion': 2, 'mediaType': cache.INDEX_DOCKER, 'manifests': rows}), cache.INDEX_DOCKER)
        indexes[name] = desc
        return desc['digest'], children
    for name, row in published['images'].items():
        digest, children = index(name)
        reference = row['image'].split('@')[0]; row['image'] = reference + '@' + digest
        row['children'] = {arch: reference + '-' + arch + '@' + child for arch, child in children.items()}
    published['baseline_images'] = {}
    for number in range(11):
        name = 'baseline-' + str(number); digest, children = index(name, True)
        reference = 'docker.io/rainbond/' + name + ':fixed'
        published['baseline_images'][name] = {'image': reference + '@' + digest,
                                              'children': {arch: reference + '-' + arch + '@' + child for arch, child in children.items()}}
    pub_raw = raw(published) + b'\n'
    cnb_path = root / 'cnb.json'; cnb_path.write_bytes(cnb_raw)
    pub_path = root / 'published.json'; pub_path.write_bytes(pub_raw)
    return {'published': {'path': str(pub_path), 'sha256': sha(pub_raw)}, 'cnb': {'path': str(cnb_path), 'sha256': sha(cnb_raw)},
            'blobs': blobs, 'manifests': metadata, 'configs': configs, 'published_value': published, 'indexes': indexes}


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.fixture = graph_fixture(self.root)
        self.destination = self.root / 'metadata'; self.store = self.root / 'cache'; self.store.mkdir(mode=0o700)
        self.requests = []
    def fetch(self, kind, reference, limit):
        self.requests.append((kind, reference, limit)); digest = reference.rsplit('@', 1)[1]
        self.assertIn(kind, ('manifest', 'config'))
        return (self.fixture['manifests'] if kind == 'manifest' else self.fixture['configs'])[digest]
    def metadata(self):
        return cache.fetch_metadata(self.fixture['published'], self.fixture['cnb'], self.destination, self.fetch)
    def fill(self):
        folder = self.store / 'blobs/sha256'; folder.mkdir(parents=True, mode=0o700)
        for digest, body in self.fixture['blobs'].items(): (folder / digest.split(':')[1]).write_bytes(body)
    def test_metadata_only_fetch_retains_exact19_indexes_attestations_and_plan(self):
        self.metadata(); self.assertTrue(self.requests)
        plan = cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)
        self.assertEqual(plan['image_count'], 19)
        self.assertEqual({row['digest'] for row in plan['required']}, set(self.fixture['blobs']))
        self.assertEqual(plan['missing'], plan['required'])
        self.fill(); self.assertEqual(cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)['missing'], [])
        index = json.loads((self.destination / 'index.json').read_bytes())
        self.assertEqual(len(index['manifests']), 19)
        for desc in index['manifests']:
            self.assertEqual(desc['annotations']['io.containerd.image.name'], desc['annotations']['org.opencontainers.image.ref.name'])
            body = (self.destination / 'blobs/sha256' / desc['digest'].split(':')[1]).read_bytes()
            self.assertEqual(json.loads(body)['mediaType'], cache.INDEX_DOCKER)
        self.assertTrue(all(kind in ('manifest', 'config') for kind, _, _ in self.requests))
    @unittest.skipUnless(shutil.which('zstd'), 'local real zstd CLI is required for this compression fixture')
    def test_real_streamed_zstd_archive_passes_frozen_full_original19_verifier(self):
        self.metadata(); self.fill(); tool = Path(shutil.which('zstd')).resolve(); output = self.root / cache.NAME
        result = cache.make(self.destination, self.fixture['published'], self.fixture['cnb'], self.store, output,
                            compressor=tool, compressor_sha256=cache.file_sha(tool), max_output_bytes=1024**2, reserve_bytes=0)
        self.assertEqual(result['kind'], 'platform-oci-source'); self.assertEqual(result['architecture'], 'all')
        self.assertEqual(result['image_count'], 19); self.assertTrue(result['full_original_indexes'])
        self.assertEqual(result['artifact']['sha256'], cache.file_sha(output))
        self.assertEqual(result['images'], {**self.fixture['published_value']['images'], **self.fixture['published_value']['baseline_images']})
        self.assertNotIn('ready', result); self.assertNotIn('native_pass', result)
        # Shared CAS is preserved; no full copied OCI layout is built beside it.
        self.assertEqual(len(list((self.store / 'blobs/sha256').iterdir())), len(self.fixture['blobs']))
    def test_corrupt_missing_or_linked_required_blob_fails_without_proof(self):
        self.metadata(); self.fill(); digest = next(iter(self.fixture['blobs'])); path = self.store / 'blobs/sha256' / digest.split(':')[1]
        original = path.read_bytes(); path.write_bytes(b'corrupt')
        with self.assertRaises(cache.CacheError): cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)
        path.write_bytes(original); path.unlink()
        self.assertTrue(cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)['missing'])
        outside = self.root / 'outside'; outside.write_bytes(original); path.symlink_to(outside)
        with self.assertRaises(cache.CacheError): cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)
    def test_extra_metadata_or_wrong_root_ref_and_wrong_config_arch_are_rejected(self):
        self.metadata(); (self.destination / 'extra').write_bytes(b'extra')
        with self.assertRaises(cache.CacheError): cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)
        (self.destination / 'extra').unlink()
        root = json.loads((self.destination / 'index.json').read_bytes()); root['manifests'][0]['annotations']['io.containerd.image.name'] = 'docker.io/other/image:wrong'
        (self.destination / 'index.json').write_bytes(raw(root))
        with self.assertRaises(cache.CacheError): cache.plan(self.destination, self.fixture['published'], self.fixture['cnb'], self.store)
        # A self-consistent wrong native config must fail the actual arch check.
        other = self.root / 'wrong-meta'
        first = next(key for key, body in self.fixture['configs'].items() if json.loads(body).get('architecture') == 'amd64')
        def wrong(kind, reference, limit):
            if reference.endswith('@' + first): return raw({'os': 'linux', 'architecture': 'arm64'})
            return self.fetch(kind, reference, limit)
        with self.assertRaises(cache.CacheError): cache.fetch_metadata(self.fixture['published'], self.fixture['cnb'], other, wrong)
        self.assertFalse(other.exists())
    def test_self_consistent_merkle_tree_with_false_native_architecture_is_rejected(self):
        wrong_root = self.root / 'wrong-architecture'; wrong_root.mkdir(mode=0o700)
        self.fixture = graph_fixture(wrong_root, wrong_native_arch=True)
        with self.assertRaises(cache.CacheError): self.metadata()
        self.assertFalse(self.destination.exists())
    @unittest.skipUnless(shutil.which('zstd'), 'local real zstd CLI is required for this fixture')
    def test_nonzero_final_tool_exit_discards_output_even_with_valid_compressed_bytes(self):
        import subprocess
        self.metadata(); self.fill(); tool=Path(shutil.which('zstd')).resolve(); output=self.root/cache.NAME
        spawned=[]
        class ExitFailure:
            def __init__(self, process):self.process=process
            def __getattr__(self,name):return getattr(self.process,name)
            def wait(self,*args,**kwargs):return self.process.wait(*args,**kwargs)+1
        def popen(*args,**kwargs):
            process=subprocess.Popen(*args,**kwargs);spawned.append(process)
            return ExitFailure(process)
        with self.assertRaises(cache.CacheError):
            cache.make(self.destination,self.fixture['published'],self.fixture['cnb'],self.store,output,
                       compressor=tool,compressor_sha256=cache.file_sha(tool),max_output_bytes=1024**2,reserve_bytes=0,popen_factory=popen)
        self.assertFalse(output.exists())
        self.assertTrue(all(process.poll() is not None and process.stdin.closed for process in spawned))

    @unittest.skipUnless(shutil.which('zstd'), 'local real zstd CLI is required for this fixture')
    def test_wrong_compressor_or_low_space_or_output_cap_cannot_leave_complete_output(self):
        self.metadata(); self.fill(); tool = Path(shutil.which('zstd')).resolve(); output = self.root / cache.NAME
        with self.assertRaises(cache.CacheError):
            cache.make(self.destination, self.fixture['published'], self.fixture['cnb'], self.store, output, compressor=tool, compressor_sha256='0'*64, max_output_bytes=1024**2)
        with mock.patch.object(cache.shutil, 'disk_usage', return_value=type('Disk',(),{'free':1})()), self.assertRaises(cache.CacheError):
            cache.make(self.destination, self.fixture['published'], self.fixture['cnb'], self.store, output, compressor=tool, compressor_sha256=cache.file_sha(tool), max_output_bytes=1024**2)
        with self.assertRaises(cache.CacheError):
            cache.make(self.destination, self.fixture['published'], self.fixture['cnb'], self.store, output, compressor=tool, compressor_sha256=cache.file_sha(tool), max_output_bytes=100, reserve_bytes=0)
        self.assertFalse(output.exists())


if __name__ == '__main__': unittest.main()

import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import server_oci as server

HELPER=Path(__file__).parent/'oci_archive.py'
OCI='application/vnd.oci.image.manifest.v1+json'
OCI_INDEX='application/vnd.oci.image.index.v1+json'
DOCKER_INDEX='application/vnd.docker.distribution.manifest.list.v2+json'


def fixture(root,wrong_arch=False):
    layout=root/'full';(layout/'blobs/sha256').mkdir(parents=True)
    blobs={};kinds={}
    def put(body,media,kind):
        raw=body if isinstance(body,bytes)else server.canonical(body);digest='sha256:'+hashlib.sha256(raw).hexdigest();(layout/'blobs/sha256'/digest[7:]).write_bytes(raw);blobs[digest]=raw;kinds[digest]=kind
        return {'digest':digest,'size':len(raw),'mediaType':media}
    raw=io.BytesIO()
    with tarfile.open(fileobj=raw,mode='w')as archive:
        body=b'fixed public layer';member=tarfile.TarInfo('public-fixture');member.size=len(body);archive.addfile(member,io.BytesIO(body))
    layer=put(gzip.compress(raw.getvalue(),mtime=0),'application/vnd.oci.image.layer.v1.tar+gzip','data')
    attestation_layer=put(b'{"public-attestation":true}','application/vnd.in-toto+json','data')
    roots=[];images={};architectures={}
    for role in sorted(server.ROLES):
        arches=['amd64']if role=='php_builder'else['amd64','arm64'];architectures[role]=arches;children=[]
        for arch in arches:
            actual='arm64'if wrong_arch and role=='builder'and arch=='amd64'else arch
            config=put({'os':'linux','architecture':actual,'config':{'Labels':{'public-role':role}},'rootfs':{'type':'layers','diff_ids':['sha256:'+hashlib.sha256(raw.getvalue()).hexdigest()]}},'application/vnd.oci.image.config.v1+json','metadata')
            item=put({'schemaVersion':2,'mediaType':OCI,'config':config,'layers':[layer]},OCI,'metadata');item['platform']={'os':'linux','architecture':arch};children.append(item)
        if role=='php_builder':descriptor=children[0]
        else:
            config=put({'os':'unknown','architecture':'unknown'},'application/vnd.oci.image.config.v1+json','metadata')
            extra=put({'schemaVersion':2,'mediaType':OCI,'config':config,'layers':[attestation_layer]},OCI,'metadata');extra['platform']={'os':'unknown','architecture':'unknown'};children.append(extra)
            media=DOCKER_INDEX if role=='builder'else OCI_INDEX
            descriptor=put({'schemaVersion':2,'mediaType':media,'manifests':children},media,'metadata')
        images[role]='registry.invalid/public/'+role+':fixture@'+descriptor['digest'];roots.append(descriptor)
    (layout/'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    (layout/'index.json').write_bytes(server.canonical({'schemaVersion':2,'mediaType':OCI_INDEX,'manifests':roots}))
    manifest={'images':images,'image_architectures':architectures}
    return layout,manifest,blobs,kinds


def tar_from_layout(layout,output,mutation=None):
    with tarfile.open(output,'w:gz')as archive:
        for path in sorted(layout.rglob('*')):
            if not path.is_file():continue
            name=path.relative_to(layout).as_posix();body=path.read_bytes()
            if mutation=='blob'and name.startswith('blobs/'):
                body=b'x'+body[1:];mutation='applied'
            entry=tarfile.TarInfo(name);entry.size=len(body);archive.addfile(entry,io.BytesIO(body))
        if mutation in('symlink','hardlink','escape','extra','duplicate'):
            name='../outside'if mutation=='escape'else'index.json'if mutation=='duplicate'else'extra'
            entry=tarfile.TarInfo(name)
            if mutation in('symlink','hardlink'):entry.type=tarfile.SYMTYPE if mutation=='symlink'else tarfile.LNKTYPE;entry.linkname='outside';archive.addfile(entry)
            else:entry.size=1;archive.addfile(entry,io.BytesIO(b'x'))

class ServerOCITests(unittest.TestCase):
    def test_plan_exact_missing_map_and_shared_data_dedup(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as directory:
            root=Path(directory);layout,manifest,blobs,kinds=fixture(root);meta=root/'metadata';shutil.copytree(layout,meta)
            for digest,kind in kinds.items():
                if kind=='data':(meta/'blobs/sha256'/digest[7:]).unlink()
            result=server.plan(meta,manifest['images'],manifest['image_architectures'],root/'cache')
            self.assertFalse(result['complete']);self.assertEqual(result['required'],{d:len(b)for d,b in blobs.items()});self.assertEqual(result['missing'],{d:len(b)for d,b in blobs.items()if kinds[d]=='data'})
    def test_verified_seed_import_twice_reuses_cas_and_original_e3_pack_roundtrip(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as directory:
            root=Path(directory);layout,manifest,blobs,kinds=fixture(root);cache=root/'cache'
            seed=root/'seed.tar.gz';tar_from_layout(layout,seed);checksum=server.sha(seed)
            first=server.import_archive(seed,checksum,seed.stat().st_size,cache,manifest);second=server.import_archive(seed,checksum,seed.stat().st_size,cache,manifest)
            self.assertEqual(first['imported_blobs'],len(blobs));self.assertEqual(second['reused_blobs'],len(blobs));self.assertEqual(second['imported_blobs'],0)
            meta=root/'meta';shutil.copytree(layout,meta)
            for digest in blobs:(meta/'blobs/sha256'/digest[7:]).unlink()
            self.assertTrue(server.plan(meta,manifest['images'],manifest['image_architectures'],cache)['complete'])
            a=root/'a.tar.gz';b=root/'b.tar.gz'
            record=server.assemble(meta,manifest['images'],manifest['image_architectures'],cache,root/'work-a',a,HELPER)
            again=server.assemble(meta,manifest['images'],manifest['image_architectures'],cache,root/'work-b',b,HELPER)
            self.assertTrue(record['complete']);self.assertEqual(record['sha256'],again['sha256']);self.assertEqual(a.read_bytes(),b.read_bytes())
            self.assertEqual(record['media_types']['builder'],DOCKER_INDEX);self.assertFalse(record['uploaded']);self.assertFalse(record['image_execution'])
            with tarfile.open(a,'r:gz')as archive:
                index=json.load(archive.extractfile('index.json'))
                for row in index['manifests']:
                    self.assertIn(row['annotations']['io.containerd.image.name'],{v.split('@')[0]for v in manifest['images'].values()})
                    self.assertEqual(row['annotations']['io.containerd.image.name'],row['annotations']['org.opencontainers.image.ref.name'])
            imported=server.import_archive(a,record['sha256'],record['bytes'],root/'fresh-cache',manifest);self.assertTrue(imported['complete'])
            self.assertTrue(all((cache/'blobs/sha256'/d[7:]).exists()for d in blobs))
    def test_bad_whole_sha_size_and_tar_payload_links_escapes_extra_duplicate_rejected(self):
        for case in('whole-sha','whole-size','blob','symlink','hardlink','escape','extra','duplicate'):
            with self.subTest(case=case),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as directory:
                root=Path(directory);layout,manifest,_,_=fixture(root);seed=root/'bad.tar.gz';tar_from_layout(layout,seed,case)
                checksum='0'*64 if case=='whole-sha'else server.sha(seed);size=seed.stat().st_size+(1 if case=='whole-size'else 0)
                with self.assertRaises(ValueError):server.import_archive(seed,checksum,size,root/'cache',manifest)
                if case in('whole-sha','whole-size'):self.assertFalse((root/'cache').exists())
    def test_wrong_native_config_missing_metadata_corrupt_cache_and_links_fail_closed(self):
        for case in('arch','missing-meta','corrupt-cache','linked-meta','linked-cache'):
            with self.subTest(case=case),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as directory:
                root=Path(directory);layout,manifest,blobs,kinds=fixture(root,case=='arch');cache=root/'cache'
                if case=='missing-meta':(layout/'blobs/sha256'/next(d for d,k in kinds.items()if k=='metadata')[7:]).unlink()
                if case=='linked-meta':(layout/'unrelated').symlink_to(root/'outside')
                if case=='corrupt-cache':
                    digest=next(d for d,k in kinds.items()if k=='data');(layout/'blobs/sha256'/digest[7:]).unlink();(cache/'blobs/sha256').mkdir(parents=True);(cache/'blobs/sha256'/digest[7:]).write_bytes(b'wrong')
                if case=='linked-cache':
                    outside=root/'outside';outside.mkdir();cache.mkdir();(cache/'blobs').symlink_to(outside,target_is_directory=True)
                    seed=root/'seed.tar.gz';tar_from_layout(layout,seed)
                    with self.assertRaises(ValueError):server.import_archive(seed,server.sha(seed),seed.stat().st_size,cache,manifest)
                    self.assertFalse((outside/'sha256').exists());continue
                with self.assertRaises(ValueError):server.plan(layout,manifest['images'],manifest['image_architectures'],cache)
    def test_no_archive_before_missing_blobs_or_disk_space_gate(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as directory:
            root=Path(directory);layout,manifest,blobs,kinds=fixture(root)
            with patch.object(server.shutil,'disk_usage',return_value=SimpleNamespace(free=0)),self.assertRaises(ValueError):server.assemble(layout,manifest['images'],manifest['image_architectures'],root/'cache',root/'work',root/'out.tar.gz',HELPER)
            self.assertFalse((root/'work').exists());self.assertFalse((root/'out.tar.gz').exists())
            for digest,kind in kinds.items():
                if kind=='data':(layout/'blobs/sha256'/digest[7:]).unlink()
            with self.assertRaises(ValueError):server.assemble(layout,manifest['images'],manifest['image_architectures'],root/'cache',root/'work',root/'out.tar.gz',HELPER)
            self.assertFalse((root/'out.tar.gz').exists())

if __name__=='__main__':unittest.main()

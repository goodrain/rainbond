import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import oci_archive as archive

DOCKER_LIST='application/vnd.docker.distribution.manifest.list.v2+json'
DOCKER_IMAGE='application/vnd.docker.distribution.manifest.v2+json'
OCI_INDEX='application/vnd.oci.image.index.v1+json'
OCI_IMAGE='application/vnd.oci.image.manifest.v1+json'


def fixture(layout, wrong_arch=False):
    (layout/'blobs/sha256').mkdir(parents=True)
    def blob(raw,kind):
        if not isinstance(raw,bytes):raw=archive.canonical(raw)
        checksum=hashlib.sha256(raw).hexdigest();(layout/'blobs/sha256'/checksum).write_bytes(raw)
        return {'mediaType':kind,'digest':'sha256:'+checksum,'size':len(raw)}
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w') as out:
        data=b'public tiny fixture\n';member=tarfile.TarInfo('fixture.txt');member.size=len(data);out.addfile(member,io.BytesIO(data))
    layer=blob(gzip.compress(stream.getvalue(),mtime=0),'application/vnd.oci.image.layer.v1.tar+gzip')
    families={}
    for image_type,index_type,label in [(DOCKER_IMAGE,DOCKER_LIST,'docker'),(OCI_IMAGE,OCI_INDEX,'oci')]:
        children={};rows=[]
        for arch in archive.ARCHES:
            config=blob({'os':'linux','architecture':'arm64' if wrong_arch and arch=='amd64' else arch,
                         'rootfs':{'type':'layers','diff_ids':['sha256:'+hashlib.sha256(stream.getvalue()).hexdigest()]}},
                        'application/vnd.docker.container.image.v1+json' if label=='docker' else 'application/vnd.oci.image.config.v1+json')
            child=blob({'schemaVersion':2,'mediaType':image_type,'config':config,'layers':[layer]},image_type)
            children[arch]=child;rows.append({**child,'platform':{'os':'linux','architecture':arch}})
        att_config=blob({'os':'unknown','architecture':'unknown'},'application/vnd.oci.image.config.v1+json')
        att=blob({'schemaVersion':2,'mediaType':OCI_IMAGE,'config':att_config,'layers':[layer]},OCI_IMAGE)
        selected=blob({'schemaVersion':2,'mediaType':index_type,'manifests':rows+[{**att,'platform':{'os':'unknown','architecture':'unknown'}}]},index_type)
        families[label]=(selected,children)
    manifest={'schema_version':1,'images':{},'image_architectures':{},'fixture_only':True};rows=[]
    for role in archive.ROLES:
        family='docker' if role in ('builder','run') else 'oci';index,children=families[family]
        selected=children['amd64'] if role=='php_builder' else index
        ref='127.0.0.1:54321/cnb/'+role+':test'
        manifest['images'][role]=ref+'@'+selected['digest'];manifest['image_architectures'][role]=['amd64'] if role=='php_builder' else list(archive.ARCHES)
        rows.append({**selected,'annotations':{'org.opencontainers.image.ref.name':manifest['images'][role]}})
    (layout/'index.json').write_bytes(archive.canonical({'schemaVersion':2,'manifests':rows}))
    (layout/'oci-layout').write_bytes(archive.canonical({'imageLayoutVersion':'1.0.0'}))
    # The OCI branch creates one attestation config/layer shared with Docker; all
    # actual source blobs are reachable through the five roots, without extras.
    return manifest, families,layer


class ImageArchiveTests(unittest.TestCase):
    def test_docker_list_bytes_digest_and_every_original_native_attestation_are_preserved(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            layout=Path(directory)/'oci';manifest,families,layer=fixture(layout)
            desc=families['docker'][0];path=layout/'blobs/sha256'/desc['digest'].split(':')[1];before=path.read_bytes()
            media,blobs=archive.verify_layout(layout,manifest['images'],manifest['image_architectures'])
            self.assertEqual(media['builder'],DOCKER_LIST)
            self.assertEqual(media['php_builder'],OCI_IMAGE)
            self.assertEqual(manifest['image_architectures']['php_builder'],['amd64'])
            self.assertEqual(path.read_bytes(),before)
            self.assertEqual('sha256:'+hashlib.sha256(before).hexdigest(),desc['digest'])
            rows=json.loads((layout/'index.json').read_text())['manifests']
            self.assertEqual(len(rows),5)
            php=next(row for row in rows if row['annotations']['io.containerd.image.name'].endswith('/php_builder:test'))
            self.assertEqual(php['mediaType'],OCI_IMAGE)
            self.assertEqual(php['digest'],families['oci'][1]['amd64']['digest'])
            self.assertEqual({row['annotations']['io.containerd.image.name'] for row in rows},{value.split('@')[0] for value in manifest['images'].values()})
            self.assertTrue(all(row['annotations']['io.containerd.image.name']==row['annotations']['org.opencontainers.image.ref.name'] for row in rows))

    def test_corrupt_missing_extra_linked_and_wrong_actual_config_are_rejected(self):
        for mode in ('corrupt','missing','extra','unreferenced-blob','link','wrong-architecture'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
                layout=Path(directory)/'oci';manifest,families,layer=fixture(layout,wrong_arch=mode=='wrong-architecture')
                path=layout/'blobs/sha256'/layer['digest'].split(':')[1]
                if mode=='corrupt':path.write_bytes(b'changed layer')
                elif mode=='missing':path.unlink()
                elif mode=='extra':(layout/'unexpected.txt').write_text('public fixture')
                elif mode=='unreferenced-blob':
                    value=b'unreferenced public fixture';(layout/'blobs/sha256'/hashlib.sha256(value).hexdigest()).write_bytes(value)
                elif mode=='link':
                    other=Path(directory)/'other';other.write_bytes(path.read_bytes());path.unlink();path.symlink_to(other)
                with self.assertRaises(ValueError):archive.verify_layout(layout,manifest['images'],manifest['image_architectures'])

    def test_gzip_tar_is_deterministic_and_consumed_source_blobs_are_removed(self):
        contents=[]
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            root=Path(directory)
            for n in range(2):
                layout=root/str(n);manifest,families,layer=fixture(layout)
                media,blobs=archive.verify_layout(layout,manifest['images'],manifest['image_architectures'])
                output=root/(str(n)+'.tar.gz');archive.write_archive(layout,output,blobs);contents.append(output.read_bytes())
                self.assertFalse(any(p.is_file() for p in layout.rglob('*')))
                with tarfile.open(output,'r:gz') as parsed:
                    names=parsed.getnames();self.assertIn('index.json',names)
                    docker=families['docker'][0]
                    source=parsed.extractfile('blobs/sha256/'+docker['digest'].split(':')[1]).read()
                    self.assertEqual('sha256:'+hashlib.sha256(source).hexdigest(),docker['digest'])
                    self.assertTrue(all(m.uid==m.gid==m.mtime==0 and m.mode==0o644 for m in parsed.getmembers()))
            self.assertEqual(contents[0],contents[1])

    def test_controlled_registry_config_is_used_without_credential_environment_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();layout=root/'fixture';manifest,_,_=fixture(layout)
            auth=root/'controlled-auth';auth.mkdir();(auth/'config.json').write_text('{"auths":{}}')
            output=root/'images.tar.gz'
            def pull(command,**kwargs):
                self.assertEqual(kwargs['env']['DOCKER_CONFIG'],str(auth))
                for key in ('GH_TOKEN','GITHUB_TOKEN','CNB_REGISTRY_USERNAME','CNB_REGISTRY_PASSWORD',
                            'DOCKER_USERNAME','DOCKER_PASSWORD','TOS_ACCESS_KEY','TOS_SECRET_KEY'):
                    self.assertNotIn(key,kwargs['env'])
                shutil.copytree(layout,command[-1]);return subprocess.CompletedProcess(command,0,'','')
            environment={key:'fixture-only' for key in ('GH_TOKEN','GITHUB_TOKEN','DOCKER_PASSWORD','TOS_SECRET_KEY')}
            with patch.dict(archive.os.environ,environment),patch.object(archive.subprocess,'run',side_effect=pull):
                result=archive.archive(manifest['images'],manifest['image_architectures'],output,
                                       registry_environment={'DOCKER_CONFIG':str(auth)})
            self.assertTrue(result['complete'])

    def test_make_uses_only_full_index_crane_pull_and_keeps_existing_output_unchanged(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as directory:
            root=Path(directory);layout=root/'fixture';manifest,_,_=fixture(layout)
            path=root/'manifest.json';path.write_bytes(archive.canonical(manifest));output=root/'images.tar.gz'
            def pull(command,**kwargs):
                self.assertEqual(command[:5],['crane','pull','--format','oci','--annotate-ref'])
                self.assertNotIn('--platform',command)
                auth=Path(kwargs['env']['DOCKER_CONFIG'])/'config.json'
                self.assertEqual(json.loads(auth.read_text()),{'auths':{}})
                shutil.copytree(layout,command[-1]);return subprocess.CompletedProcess(command,0,'','')
            with patch.object(archive.subprocess,'run',side_effect=pull):result=archive.make(path,output)
            self.assertTrue(result['complete']);self.assertEqual(result['manifest_sha256'],archive.sha(path))
            before=output.read_bytes()
            with patch.object(archive.subprocess,'run') as command:
                with self.assertRaises(ValueError):archive.make(path,output)
                command.assert_not_called()
            self.assertEqual(output.read_bytes(),before)


if __name__=='__main__':unittest.main()

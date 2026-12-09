"""Small self-contained evidence fixtures for explicit image-graph associations."""
import copy,hashlib,json,shutil,tempfile,unittest
from pathlib import Path
import server_image_reuse as reuse
import server_oci,server_staged
from server_oci_test import fixture
from inventory_test import manifest

class ReuseTests(unittest.TestCase):
    def fixture(self,root):
        full,m,blobs,kinds=fixture(root);source=root/'source';source.mkdir(mode=0o700)
        metadata=source/'metadata';shutil.copytree(full,metadata)
        for d,k in kinds.items():
            if k=='data':(metadata/'blobs/sha256'/d[7:]).unlink()
        value=manifest();value.update(m,snapshot='1'*16,release='v0.0.1-release',dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies',sources={'fixture':True})
        original=json.dumps(value).encode();required=server_oci.plan(metadata,m['images'],m['image_architectures'],root/'empty')['required']
        layout=root/'pack';shutil.copytree(full,layout);helper=server_staged.fixed_helper();media,verified=helper.verify_layout(layout,m['images'],m['image_architectures']);archive=root/'archive.tar.gz';helper.write_archive(layout,archive,verified)
        digest=hashlib.sha256(archive.read_bytes()).hexdigest();record={'complete':True,'image_execution':False,'images':m['images'],'image_architectures':m['image_architectures'],'archive_helper_sha256':server_oci.HELPER_SHA,'sha256':digest,'bytes':archive.stat().st_size,'required_blob_count':len(required),'required_blob_bytes':sum(required.values())}
        package={'name':'cnb-images-all.tar.gz','architecture':'all','kind':'images','sha256':digest,'size':archive.stat().st_size,'url':'https://public.example.com/cnb/releases/'+'1'*16+'/packages/'+digest+'/cnb-images-all.tar.gz'}
        published=copy.deepcopy(value);published['packages']=[package];published_raw=json.dumps(published).encode()
        receipt={'ok':True,'authenticated_whole_object_verified':True,'public_whole_object_verified':True,'subject':{'kind':'images','architecture':'all'},'sha256':digest,'size':package['size'],'url':package['url'],'binding':{'manifest_sha256':hashlib.sha256(published_raw).hexdigest(),'snapshot':value['snapshot'],'release':value['release']}}
        rows=[{'path':p.relative_to(metadata).as_posix(),'sha256':hashlib.sha256(p.read_bytes()).hexdigest(),'size':p.stat().st_size}for p in metadata.rglob('*')if p.is_file()]
        files={'source-input-manifest.json':original,'source-publication-manifest.json':published_raw,
               'source-image-part.json':{'base_manifest_sha256':hashlib.sha256(original).hexdigest(),'artifacts':[],'package':package},
               'source-archive.json':record,'source-publication.json':receipt,
               'source-invocation.json':{'complete':True,'package':package,'publication':receipt,'ready':False,'gha_producer_success':False,'invocation':'unit-test-fixture'},
               'source-registry-producer.json':{'conclusion':'failure','fixture':True},
               'source-runtime.json':{'files':{'server_fixed_archive.py':server_oci.HELPER_SHA}},
               'source-state.json':{'manifest_sha256':hashlib.sha256(original).hexdigest(),'inventory':dict(m,required=required),'request':{'metadata':rows}}}
        for name,v in files.items():(source/name).write_bytes(v if isinstance(v,bytes)else json.dumps(v).encode())
        return source,original,package
    def test_metadata_change_has_explicit_binding_and_preserves_failed_producer(self):
        with tempfile.TemporaryDirectory()as d:
            source,original,package=self.fixture(Path(d).resolve());current=json.loads(original);current['sources']['review']='new metadata';raw=json.dumps(current).encode();result=reuse.associate(raw,source)
            self.assertEqual(result['current_manifest_sha256'],hashlib.sha256(raw).hexdigest());self.assertEqual(result['source_manifest_sha256'],hashlib.sha256(original).hexdigest());self.assertNotIn('base_manifest_sha256',result)
            self.assertEqual(result['changed_fields'],['sources']);self.assertEqual(result['archive'],package);self.assertEqual(result['source_registry_producer']['conclusion'],'failure')
            self.assertFalse(result['ready']);self.assertFalse(result['security_accepted']);self.assertFalse(result['gha_production_proof'])
    def test_changed_pins_architecture_import_names_and_unapproved_fields_fail(self):
        with tempfile.TemporaryDirectory()as d:
            source,raw,package=self.fixture(Path(d).resolve());original=json.loads(raw)
            for case in ('pin','arch','tag','field','snapshot'):
                current=copy.deepcopy(original)
                if case=='pin':current['images']['builder']=current['images']['builder'].split('@')[0]+'@sha256:'+'f'*64
                elif case=='tag':
                    ref,digest=current['images']['builder'].split('@');current['images']['builder']=ref.rsplit(':',1)[0]+':different-tag@'+digest
                elif case=='arch':current['image_architectures']['builder']=['amd64']
                elif case=='snapshot':current['snapshot']='f'*16
                else:current['nginx_buildpack_version']='changed'
                with self.subTest(case=case),self.assertRaises(ValueError):reuse.associate(json.dumps(current).encode(),source)
    def test_original_evidence_immutable_and_bad_dual_readback_fails(self):
        with tempfile.TemporaryDirectory()as d:
            source,raw,_=self.fixture(Path(d).resolve());before={p.relative_to(source).as_posix():p.read_bytes()for p in source.rglob('*')if p.is_file()}
            reuse.associate(raw,source);self.assertEqual(before,{p.relative_to(source).as_posix():p.read_bytes()for p in source.rglob('*')if p.is_file()})
            path=source/'source-publication.json';value=json.loads(path.read_bytes());value['public_whole_object_verified']=False;path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):reuse.associate(raw,source)

if __name__=='__main__':unittest.main()

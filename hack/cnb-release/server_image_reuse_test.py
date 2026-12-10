"""Small self-contained evidence fixtures for explicit image-graph associations."""
import copy,hashlib,json,shutil,tempfile,unittest
from pathlib import Path
import server_image_reuse as reuse
import server_oci,server_staged
from server_oci_test import fixture
from inventory_test import manifest

class ReuseTests(unittest.TestCase):
    def fixture(self,root,shared=False):
        full,m,blobs,kinds=fixture(root)
        if shared:
            removed={m['images'][role].split('@')[1] for role in ('php_builder','php_run')}
            for alias,role in (('php_builder','builder'),('php_run','run')):
                m['images'][alias]=m['images'][role]
                m['image_architectures'][alias]=list(m['image_architectures'][role])
            index=json.loads((full/'index.json').read_bytes())
            index['manifests']=[row for row in index['manifests'] if row['digest'] not in removed]
            (full/'index.json').write_bytes(server_oci.canonical(index))
            required=server_oci.graph(index,m['images'],m['image_architectures'],
                lambda digest,size:full/'blobs/sha256'/digest[7:])['required']
            for digest in set(blobs)-set(required):
                (full/'blobs/sha256'/digest[7:]).unlink();del blobs[digest];del kinds[digest]
        source=root/'source';source.mkdir(mode=0o700)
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

    # capability_id: rainbond.release.cnb-php-noble-reuse
    def test_audited_legacy_helper_identity_is_preserved_and_graph_is_revalidated(self):
        with tempfile.TemporaryDirectory()as d:
            source,raw,package=self.fixture(Path(d).resolve())
            prior='e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6'
            for name in ('source-archive.json','source-runtime.json'):
                path=source/name;value=json.loads(path.read_bytes())
                if name=='source-archive.json':value['archive_helper_sha256']=prior
                else:value['files']['server_fixed_archive.py']=prior
                path.write_text(json.dumps(value))
            before={p.relative_to(source).as_posix():p.read_bytes()for p in source.rglob('*')if p.is_file()}
            result=reuse.associate(raw,source)
            self.assertEqual(result['archive'],package)
            self.assertTrue(result['original_receipts_preserved']);self.assertFalse(result['security_accepted'])
            self.assertEqual(before,{p.relative_to(source).as_posix():p.read_bytes()for p in source.rglob('*')if p.is_file()})
            path=source/'source-state.json';value=json.loads(path.read_bytes())
            value['inventory']['required'][next(iter(value['inventory']['required']))]+=1
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError,'complete graph differs'):reuse.associate(raw,source)

    # capability_id: rainbond.release.cnb-php-noble-reuse
    def test_shared_noble_requires_current_helper_and_archive_runtime_hashes_agree(self):
        with tempfile.TemporaryDirectory()as d:
            source,raw,_=self.fixture(Path(d).resolve(),shared=True)
            self.assertTrue(reuse.associate(raw,source)['original_receipts_preserved'])
            prior='e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6'
            for name in ('source-archive.json','source-runtime.json'):
                path=source/name;value=json.loads(path.read_bytes())
                if name=='source-archive.json':value['archive_helper_sha256']=prior
                else:value['files']['server_fixed_archive.py']=prior
                path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):reuse.associate(raw,source)

    # capability_id: rainbond.release.cnb-php-noble-reuse
    def test_legacy_archive_and_runtime_cannot_mix_old_current_or_unknown_helper_hashes(self):
        with tempfile.TemporaryDirectory()as d:
            source,raw,_=self.fixture(Path(d).resolve())
            archive=source/'source-archive.json';runtime=source/'source-runtime.json'
            for archive_sha,runtime_sha in [('e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6',server_oci.HELPER_SHA),
                    (server_oci.HELPER_SHA,'e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6'),('f'*64,'f'*64)]:
                a=json.loads(archive.read_bytes());a['archive_helper_sha256']=archive_sha;archive.write_text(json.dumps(a))
                r=json.loads(runtime.read_bytes());r['files']['server_fixed_archive.py']=runtime_sha;runtime.write_text(json.dumps(r))
                with self.subTest(archive=archive_sha,runtime=runtime_sha),self.assertRaises(ValueError):reuse.associate(raw,source)

if __name__=='__main__':unittest.main()

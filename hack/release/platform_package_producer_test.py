"""Source-only platform publisher tests; no signing key or registry is used."""
import base64
import contextlib
import copy
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

import platform_package_producer as package

# Public key from the published RFC 8032 test vectors, copied without any
# private seed. Zero encodings are not a reliable forged-signature fixture.
PUBLIC_FIXTURE_KEY=bytes.fromhex('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')

# External fixtures are an explicit local pre-integration test seam. The
# default checkout must contain its real owner module and virtual ZIP fixtures;
# missing source never falls back to another Git object or skips these tests.
METADATA_SOURCE_COMMIT='e135dcdf8ed3dd16a08c13a5390a037bd45c0bed'
METADATA_SOURCE_FILES={
    'artifact_metadata.py':'99b3181ddf521d5f51829ff0147053bd371c675897a8271816e683889392024a',
    'artifact_metadata_test.py':'f7176f885957666fa9506bba9e18a91e147bf0b220d91ccfa2296abd3048b6bd',
}


def canonical_metadata_source(root):
    root=Path(root)/'metadata-source';directory=root/'hack/offline-acceptance-assets'
    directory.mkdir(parents=True)
    external=os.environ.get('PLATFORM_METADATA_TEST_SOURCE_DIR')
    source=Path(external)if external else Path(__file__).resolve().parents[1]/'offline-acceptance-assets'
    for filename,checksum in METADATA_SOURCE_FILES.items():
        raw=package.regular(source/filename).read_bytes()
        if external and package.sha(raw)!=checksum:raise ValueError('explicit frozen metadata fixture source bytes differ')
        (directory/filename).write_bytes(raw)
    return root


def fixed_module(source,filename):
    path=source/'hack/offline-acceptance-assets'/filename
    spec=importlib.util.spec_from_file_location('_platform_test_'+path.stem,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def actual_assets():
    """Load actual checkout assets with its sibling imports and isolated cache."""
    directory=Path(__file__).resolve().parents[1]/'offline-acceptance-assets'
    path=directory/'assets.py'
    with patch.dict(sys.modules),patch.object(sys,'path',sys.path.copy()):
        for name in('assets','artifact_metadata'):sys.modules.pop(name,None)
        sys.path.insert(0,str(directory))
        spec=importlib.util.spec_from_file_location('_platform_actual_assets_contract',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        sibling=sys.modules.get('artifact_metadata')
        if sibling is not None and Path(sibling.__file__).resolve()!=(directory/'artifact_metadata.py').resolve():
            raise AssertionError('assets imported another candidate metadata reader')
    return module


class PlatformPackageProducerTests(unittest.TestCase):
    # capability_id: rainbond.release.platform-package-producer
    def mock_publisher(self,work,*,fail=False,wrong_hash=False):
        """Stand in for Go's signing/self-inspection; never consume a private key."""
        def run(argv,**kwargs):
            self.assertNotIn('GITHUB_TOKEN',kwargs['env']);self.assertNotIn('GH_TOKEN',kwargs['env'])
            self.assertEqual(argv[1:5],['-source',str(work/'payload'),'-manifest',str(work/'bundle-config.json')])
            if fail:return SimpleNamespace(returncode=1,stdout=b'')
            value=json.loads((work/'bundle-config.json').read_bytes());files=package.inventory(work/'payload');value['files']=files
            # Different raw JSON whitespace is intentional: the receipt must
            # retain the original bundle.json bytes, never a reconstructed hash.
            raw=json.dumps(value,sort_keys=True,indent=1).encode()
            with tarfile.open(work/'archive.tar','w')as archive:
                entries={'bundle.json':raw,'bundle.sig':base64.b64encode(bytes(64)),
                         **{name:(work/'payload'/name).read_bytes()for name in files}}
                for name,body in entries.items():
                    row=tarfile.TarInfo(name);row.size=len(body);archive.addfile(row,io.BytesIO(body))
            result={'sha256':package.file_sha(work/'archive.tar'),'size':(work/'archive.tar').stat().st_size,'files':len(files)}
            if wrong_hash:result['sha256']='f'*64
            return SimpleNamespace(returncode=0,stdout=json.dumps(result).encode())
        return run

    def mock_verifier(self,work,*,fail=False,mutate=None):
        def run(argv,**kwargs):
            self.assertIn('-public-trust-sha256',argv);self.assertNotIn('-key',argv)
            self.assertNotIn('GITHUB_TOKEN',kwargs['env']);self.assertNotIn('GH_TOKEN',kwargs['env'])
            if fail:return SimpleNamespace(returncode=1,stdout=b'')
            manifest,bundle_sha,count=package.archive_contents(work/'archive.tar')
            value={'schema_version':1,'kind':'rainbond-platform-package-verification','verified':True,
                'archive_sha256':package.file_sha(work/'archive.tar'),'archive_size':(work/'archive.tar').stat().st_size,
                'files':count,'bundle_manifest_sha256':bundle_sha,'public_trust_sha256':package.file_sha(work/'public-trust.json'),
                **{key:manifest[key]for key in('version','key_id','platform_range','architectures','components')}}
            if mutate:mutate(value)
            return SimpleNamespace(returncode=0,stdout=package.canonical(value))
        return run

    def mock_tools(self,work,*,fail=False,wrong_hash=False,verifier_fail=False,mutate=None):
        publish=self.mock_publisher(work,fail=fail,wrong_hash=wrong_hash)
        verify=self.mock_verifier(work,fail=verifier_fail,mutate=mutate)
        return lambda argv,**kwargs:verify(argv,**kwargs)if'-public-trust'in argv else publish(argv,**kwargs)

    def pack_fixture(self,root,f,architectures='amd64,arm64'):
        work=root/'prepared';self.prepare(work,f,architectures=architectures)
        publisher=root/'existing-publisher';publisher.write_bytes(b'not executed by tests');publisher.chmod(0o700)
        verifier=root/'existing-verifier';verifier.write_bytes(b'not executed by tests');verifier.chmod(0o700)
        key=root/'existing-owner-only-file';key.touch(mode=0o600)
        package.pack(work,publisher,key,verifier,environment={**f.environment,'GITHUB_TOKEN':'$GITHUB_TOKEN'},runner=self.mock_tools(work))
        return work,publisher,key

    def fixture(self,root):
        root=Path(root);root.mkdir(parents=True,exist_ok=True)
        objects={};images={};roles={}
        def blob(value):
            raw=package.canonical(value);digest='sha256:'+package.sha(raw);objects[digest]=raw
            return {'mediaType':value.get('mediaType','application/vnd.oci.image.config.v1+json'),'digest':digest,'size':len(raw)}
        for component,role in package.COMPONENTS.items():
            children=[];configs={};refs={}
            for arch in package.ARCHES:
                config=blob({'os':'linux','architecture':arch,'config':{'Labels':{'fixture':role}}})
                layer=b'authored fixture '+role.encode()+arch.encode();checksum='sha256:'+package.sha(layer);objects[checksum]=layer
                native=blob({'schemaVersion':2,'mediaType':package.oci.IMAGE_TYPES.copy().pop(),'config':config,
                             'layers':[{'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip','digest':checksum,'size':len(layer)}]})
                children.append({**native,'platform':{'os':'linux','architecture':arch}})
                configs[arch]=config['digest'];refs[arch]=native['digest']
            index=blob({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':children})
            image='docker.io/rainbond/'+role+':v6.13.0-release@'+index['digest']
            index['annotations']={'io.containerd.image.name':image.split('@')[0]}
            images[role]={'image':image,'children':{a:image.split('@')[0]+'@'+d for a,d in refs.items()},'configs':configs}
            roles[role]=index
        archive=io.BytesIO()
        with tarfile.open(fileobj=archive,mode='w')as tar:
            files={'oci-layout':package.canonical({'imageLayoutVersion':'1.0.0'}),
                   'index.json':package.canonical({'schemaVersion':2,'manifests':list(roles.values())}),
                   **{'blobs/sha256/'+key[7:]:value for key,value in objects.items()}}
            for name,raw in files.items():
                row=tarfile.TarInfo(name);row.size=len(raw);tar.addfile(row,io.BytesIO(raw))
        raw_archive=archive.getvalue()
        identity={'repository':'goodrain/rainbond','run_id':100,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
        proof={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':False,'tag':'v6.13.0-release',
               'producer':identity,'images':images,'cnb_manifest_sha256':'b'*64,'lock_sha256':'c'*64,
               'source_origins':{'rainbond':{'kind':'git','repository':'https://github.com/goodrain/rainbond','commit':'a'*40}}}
        reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':'100','run_attempt':1,'workflow_source':'a'*40,
                   'version':proof['tag'],'file_sha256':package.sha(package.canonical(proof)),
                   'offline_inputs':{'platform':{'provenance':{'kind':'github_artifact','repository':'goodrain/rainbond','run_id':100,
                       'attempt':1,'artifact_id':1,'name':'producer','file':'release-provenance.json','sha256':package.sha(package.canonical(proof)),'size':len(package.canonical(proof))}}}}
        descriptor={'release':proof['tag'],'platform_tag':proof['tag'],'original_online_manifest_sha256':'b'*64,
                    'original_lock_sha256':'c'*64,'original_platform_producer':identity,'platform_provenance_sha256':reference['file_sha256'],
                    'platform_artifacts':[{'architecture':a,'url':'https://buildpack.rainbond.com/fixed/platform.tar.zst',
                        'sha256':package.sha(raw_archive),'bytes':len(raw_archive),'name':'platform.tar.zst'}for a in package.ARCHES]}
        values={}
        def ref(name,value):
            raw=package.canonical(value);row={'kind':'https','url':'https://buildpack.rainbond.com/fixed/'+name,
                                           'sha256':package.sha(raw),'size':len(raw)};values[row['sha256']]=raw;return row
        descriptor_ref=ref('descriptor.json',descriptor)
        result={'schema_version':2,'kind':'rainbond-offline-continuation-result','ready':True,'state':'verified','customer_deployed':False,
                'offline_descriptor':descriptor_ref,'original_platform_producer':identity,
                'original_platform_provenance':reference['offline_inputs']['platform']['provenance']}
        result_ref=ref('result.json',result)
        trust_ref=ref('trust.json',{'release-fixture':base64.b64encode(PUBLIC_FIXTURE_KEY).decode()})
        caller='.github/workflows/offline-platform-package.yml'
        environment={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'200','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,
                     'GITHUB_WORKFLOW_SHA':'a'*40,'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch','RUNNER_NAME':'fixture-runner',
                     'GITHUB_WORKFLOW_REF':'goodrain/rainbond/'+caller+'@refs/heads/main',
                     'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256':trust_ref['sha256'],'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS':caller}
        live_identity={**identity,'run_id':200,'workflow_path':caller}
        live={'run':{'id':200,'run_attempt':1,'head_sha':'a'*40,'head_branch':'main','event':'workflow_dispatch','path':caller,
                     'status':'in_progress','conclusion':None,'repository':{'full_name':'goodrain/rainbond'}},
              'jobs':[{'id':201,'name':'signed-offline-bundle','run_id':200,'run_attempt':1,'status':'in_progress',
                       'conclusion':None,'runner_name':'fixture-runner','head_sha':'a'*40}]}
        class Reader:
            def read(self,reference):return values[reference['sha256']]
            def records(self,identity):return live
            def api(self,path):return {'id':999,'name':'signed-platform-200.1','expired':False,
                'digest':'sha256:'+'f'*64,'workflow_run':{'id':200,'head_sha':'a'*40}}
        def fetch(encoded,version,destination,**kwargs):
            self.assertTrue(kwargs['producer_only']);self.assertNotIn('preparation_only',kwargs)
            path=Path(destination);path.mkdir();(path/'release-provenance.json').write_bytes(package.canonical(proof));return proof
        def download(row,destination):
            self.assertEqual(row['sha256'],package.sha(raw_archive));Path(destination).write_bytes(raw_archive)
        bundle=SimpleNamespace(accepted=lambda *args: (b'original-cnb',{}),download_package=download,
                               verified_package=lambda path,row: self.assertEqual(package.file_sha(path),row['sha256']))
        return SimpleNamespace(proof=proof,reference=reference,result_ref=result_ref,trust_ref=trust_ref,environment=environment,
            reader=Reader(),live=live,identity=live_identity,caller=caller,raw_archive=raw_archive,fetch=fetch,bundle=bundle,values=values,
            source_root=canonical_metadata_source(root))

    def prepare(self,root,fixture,**kwargs):
        @contextlib.contextmanager
        def decompressed(path):yield io.BytesIO(fixture.raw_archive)
        kwargs.setdefault('source_root',fixture.source_root)
        with patch.object(package,'bundle_module',return_value=fixture.bundle),patch.object(package,'decompressed',decompressed):
            return package.prepare(package.producer.encode(fixture.reference),package.wire.encode_ref(fixture.result_ref),
                package.wire.encode_ref(fixture.trust_ref),'release-fixture','>=6.12.0 <6.14.0',root,fixture.caller,
                environment=fixture.environment,reader=fixture.reader,fetch_producer=fixture.fetch,**kwargs)

    def test_prepare_routes_top_level_and_accepted_reads_through_actual_canonical_reader(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures')
            source=canonical_metadata_source(root);module=fixed_module(source,'artifact_metadata.py')
            descriptor=json.loads(f.values[f.result_ref['sha256']])['offline_descriptor']
            def accepted(*args):
                resolver=args[4]
                self.assertIsNot(resolver,f.reader)
                self.assertIs(resolver.records(f.identity),f.live)
                self.assertEqual(resolver.api('/original-api'),f.reader.api('/original-api'))
                self.assertEqual(resolver.read(f.result_ref),f.values[f.result_ref['sha256']])
                self.assertEqual(resolver.read(descriptor),f.values[descriptor['sha256']])
                return b'original-cnb',{}
            f.bundle.accepted=accepted
            with patch.object(package,'metadata_module',return_value=module,create=True),patch.object(module,'read',wraps=module.read)as read:
                self.prepare(root/'prepared',f)
            self.assertTrue(all(call.args[0]is f.reader for call in read.call_args_list))
            refs=[call.args[1]for call in read.call_args_list]
            self.assertEqual(refs.count(f.trust_ref),1)
            self.assertEqual(refs.count(f.result_ref),2)
            self.assertEqual(refs.count(descriptor),2)

    def test_proxy_reads_virtual_large_coartifact_with_bounded_canonical_ranges(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();source=canonical_metadata_source(root)
            # Reuse the owner's fixed virtual ZIP fixtures without copying its
            # reader, bounds, or transport logic into the platform producer.
            assets=actual_assets()
            with patch.dict(sys.modules,{'assets':assets}):fixtures=fixed_module(source,'artifact_metadata_test.py')
            for size in(70*1024**2,(1<<32)+4096):
                with self.subTest(virtual_zip_bytes=size):
                    archive=fixtures.VirtualZip(huge=size);api=fixtures.Api(archive);transport=fixtures.Transport(archive)
                    resolver=package.offline_inputs.Resolver(root/str(size),{},api=api,
                        public=lambda *args:self.fail('large ZIP used legacy whole-archive read'))
                    proxy=package.MetadataReader(resolver,source)
                    self.assertIs(proxy.root,resolver.root);self.assertIs(proxy.environment,resolver.environment)
                    with patch.object(proxy._metadata,'storage_open',transport):
                        self.assertEqual(proxy.read(fixtures.reference()),fixtures.RAW)
                        ref={**fixtures.reference(),'sha256':'0'*64}
                        with self.assertRaises(ValueError):proxy.read(ref)
                        with self.assertRaises(TypeError):proxy.read(fixtures.reference(),file_limit=1)
                    self.assertEqual(list(resolver.root.iterdir()),[])
                    self.assertLess(sum(end-start+1 for start,end in archive.requests),2*1024**2)
                    self.assertTrue(transport.requests)
                    self.assertTrue(all(request.get_header('Authorization')is None for request in transport.requests))

    def test_bad_metadata_or_missing_candidate_reader_cannot_emit_success(self):
        for stage in('trust','result','descriptor','accepted','missing-source','changed-external-fixture'):
            with self.subTest(stage=stage),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');kwargs={}
                if stage=='changed-external-fixture':
                    external=root/'changed-fixture';external.mkdir()
                    (external/'artifact_metadata.py').write_bytes(b'changed')
                    with patch.dict(os.environ,{'PLATFORM_METADATA_TEST_SOURCE_DIR':str(external)}):
                        with self.assertRaisesRegex(ValueError,'source bytes differ'):
                            canonical_metadata_source(root/'rejected-fixture')
                    continue
                if stage=='missing-source':kwargs['source_root']=root/'missing-candidate-source'
                elif stage=='accepted':
                    raw=b'{"native_consumer":"original receipt"}'
                    ref={'kind':'https','url':'https://buildpack.rainbond.com/fixed/native-receipt.json',
                         'sha256':package.sha(raw),'size':len(raw)}
                    f.values[ref['sha256']]=b'changed'
                    f.bundle.accepted=lambda *args:args[4].read(ref)
                else:
                    ref=f.trust_ref if stage=='trust'else f.result_ref
                    if stage=='descriptor':ref=json.loads(f.values[f.result_ref['sha256']])['offline_descriptor']
                    f.values[ref['sha256']]=b'changed'
                with patch.object(f.bundle,'download_package',wraps=f.bundle.download_package)as download:
                    with self.assertRaises(ValueError):self.prepare(root/'prepared',f,**kwargs)
                    download.assert_not_called()
                self.assertFalse((root/'prepared').exists())
                for filename in('source-receipt.json','publisher-result.json','archive-receipt.json'):
                    self.assertFalse((root/'prepared'/filename).exists())

    def test_prepare_materializes_only_canonical_four_roots_and_original_source_binding(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared'
            source=self.prepare(work,f)
            self.assertEqual(set(source['components']),set(package.COMPONENTS));self.assertNotIn('rbd-mq',source['components'])
            manifest=json.loads((work/'bundle-config.json').read_bytes())
            self.assertEqual(manifest['kind'],'platform');self.assertEqual(set(manifest['required_components']),set(package.COMPONENTS))
            self.assertFalse(source['public_downloads_verified']);self.assertFalse(source['platform_deployed'])
            self.assertEqual(source['normal_producer_ref'],f.reference)
            package.oci.verify_layout(work/'payload/images',source['images'],source['image_architectures'])

    def test_missing_or_unapproved_trust_and_wrong_candidate_fail_before_source_download(self):
        for key,value in [('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256',''),('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS','')]:
            with self.subTest(key=key),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');f.environment[key]=value
                with self.assertRaises(ValueError):self.prepare(root/'prepared',f)
                self.assertFalse((root/'prepared').exists())
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');f.proof['test_only']=True
            with self.assertRaises(ValueError):self.prepare(root/'prepared',f)
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures')
            f.environment['GITHUB_WORKFLOW_REF']='goodrain/rainbond/.github/workflows/unapproved.yml@refs/heads/main'
            with self.assertRaises(ValueError):self.prepare(root/'prepared',f)

    def test_projection_rejects_missing_original_root_and_bad_blob_without_receipt(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures')
            @contextlib.contextmanager
            def decompressed(path):yield io.BytesIO(f.raw_archive)
            with patch.object(package,'decompressed',decompressed):original=package.extract_oci(root/'source.tar.zst',root/'original')
            images,arches,_=package.component_inputs(f.proof);missing=dict(images)
            missing['rbd-api']='docker.io/rainbond/rbd-api:v6.13.0-release@sha256:'+'f'*64
            with self.assertRaises(ValueError):package.project_oci(original,root/'missing-root',missing,arches)
            next((original/'blobs/sha256').iterdir()).write_bytes(b'corrupt original blob')
            with self.assertRaises(ValueError):package.project_oci(original,root/'bad-blob',images,arches)
            self.assertFalse((root/'archive-receipt.json').exists())

    def test_help_contract_does_not_need_signer_or_offline_source_module(self):
        with contextlib.redirect_stdout(io.StringIO()),self.assertRaises(SystemExit)as result:
            package.main(['prepare','--help'])
        self.assertEqual(result.exception.code,0)

    def test_existing_go_publisher_result_actual_job_and_uploaded_three_refs_close_without_self_reference(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work,_,key=self.pack_fixture(root,f)
            self.assertEqual(key.stat().st_size,0)  # No test or production key was generated.
            source=json.loads((work/'source-receipt.json').read_bytes());self.assertTrue(source['public_downloads_verified'])
            receipt=package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
            self.assertEqual(receipt['producer'],f.identity);self.assertEqual(receipt['job_id'],201)
            self.assertEqual(receipt['publisher_workflow_path'],f.caller);self.assertFalse(receipt['producer_final_success_verified'])
            self.assertEqual(receipt['bundle_kind'],'platform');self.assertFalse(receipt['platform_deployed'])
            manifest,raw_sha,_=package.archive_contents(work/'archive.tar')
            self.assertEqual(receipt['archive']['bundle_manifest_sha256'],raw_sha)
            self.assertNotEqual(raw_sha,package.sha(package.canonical(manifest)))
            row=package.artifact_refs(work,999,'signed-platform-200.1',environment=f.environment,reader=f.reader)
            for field in('archive_ref','source_receipt_ref','archive_receipt_ref'):
                self.assertEqual(row[field]['artifact_id'],999);self.assertEqual(row[field]['run_id'],200)
                self.assertEqual(row[field]['sha256'],package.file_sha(work/row[field]['file']))
            self.assertEqual(receipt['source_receipt_sha256'],row['source_receipt_ref']['sha256'])
            with tarfile.open(work/'archive.tar')as archive:
                self.assertNotIn('archive-receipt.json',archive.getnames());self.assertNotIn('source-receipt.json',archive.getnames())
            self.assertNotIn('archive_receipt_ref',receipt)

    def test_publisher_failure_or_bad_result_cannot_create_a_green_receipt(self):
        for failure in('exit','hash'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared';self.prepare(work,f)
                publisher=root/'publisher';publisher.touch(mode=0o700);key=root/'existing-key-file';key.touch(mode=0o600)
                verifier=root/'verifier';verifier.touch(mode=0o700)
                with self.assertRaises(ValueError):
                    package.pack(work,publisher,key,verifier,environment=f.environment,runner=self.mock_tools(work,fail=failure=='exit',wrong_hash=failure=='hash'))
                self.assertFalse((work/'publisher-result.json').exists());self.assertFalse((work/'archive-receipt.json').exists())
                self.assertFalse(json.loads((work/'source-receipt.json').read_bytes())['public_downloads_verified'])

    def test_external_verifier_failure_or_unbound_summary_cannot_write_success(self):
        changes={
            'process-failed':None,
            'archive':lambda v:v.update(archive_sha256='f'*64),
            'raw-bundle':lambda v:v.update(bundle_manifest_sha256='f'*64),
            'trust':lambda v:v.update(public_trust_sha256='f'*64),
            'unverified':lambda v:v.update(verified=False),
            'key-id':lambda v:v.update(key_id='unapproved'),
            'version':lambda v:v.update(version='v6.12.0-release'),
            'range':lambda v:v.update(platform_range='*'),
            'architecture':lambda v:v.update(architectures=['amd64']),
            'component':lambda v:v['components'].pop('rbd-api'),
        }
        for name,mutate in changes.items():
            with self.subTest(case=name),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared';self.prepare(work,f)
                publisher=root/'publisher';publisher.touch(mode=0o700);verifier=root/'verifier';verifier.touch(mode=0o700)
                key=root/'existing-key-file';key.touch(mode=0o600)
                with self.assertRaises(ValueError):package.pack(work,publisher,key,verifier,environment=f.environment,
                    runner=self.mock_tools(work,verifier_fail=name=='process-failed',mutate=mutate))
                for filename in('publisher-result.json','verification-result.json','pack-result.json','archive-receipt.json'):
                    self.assertFalse((work/filename).exists())
                self.assertFalse(json.loads((work/'source-receipt.json').read_bytes())['public_downloads_verified'])

    def test_single_architecture_is_bound_before_signing_without_rewriting_original_oci(self):
        for selection in('amd64','arm64','amd64,arm64'):
            with self.subTest(selection=selection),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');work,_,_=self.pack_fixture(root,f,selection)
                source=json.loads((work/'source-receipt.json').read_bytes());manifest=json.loads((work/'bundle-config.json').read_bytes())
                chosen=selection.split(',')
                self.assertEqual(source['bundle_architectures'],chosen);self.assertEqual(manifest['architectures'],chosen)
                self.assertTrue(all(row['architectures']==chosen for row in manifest['components'].values()))
                self.assertTrue(all(arches==list(package.ARCHES)for arches in source['image_architectures'].values()))
                self.assertEqual(source['images'],{role:row['image']for role,row in f.proof['images'].items()})
                package.oci.verify_layout(work/'payload/images',source['images'],source['image_architectures'])
                package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
                result=json.loads((work/'verification-result.json').read_bytes())
                self.assertEqual(result['architectures'],chosen)
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared';self.prepare(work,f,architectures='arm64')
            path=work/'source-receipt.json';source=json.loads(path.read_bytes());source['bundle_architectures']=['amd64'];path.write_bytes(package.canonical(source))
            with self.assertRaises(ValueError):package.prepared(work,f.environment)

    def test_unsupported_architecture_selection_fails_before_preparation(self):
        for selection in('', 'arm64,amd64', 'amd64,amd64','ppc64le','amd64,ppc64le'):
            with self.subTest(selection=selection),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures')
                with self.assertRaises(ValueError):self.prepare(root/'prepared',f,architectures=selection)
                self.assertFalse((root/'prepared').exists())

    def test_missing_pack_result_tampered_archive_or_wrong_actual_job_blocks_finalization(self):
        for failure in('no-pack','archive','source','job','runner','workflow','trust','verification'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures')
                if failure=='no-pack':
                    work=root/'prepared';self.prepare(work,f)
                    with self.assertRaises((ValueError,OSError)):package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
                else:
                    work,_,_=self.pack_fixture(root,f)
                    if failure=='archive':
                        with(work/'archive.tar').open('ab')as output:output.write(b'altered')
                    elif failure=='source':
                        path=work/'source-receipt.json';value=json.loads(path.read_bytes());value['lock_sha256']='f'*64;path.write_bytes(package.canonical(value))
                    elif failure=='job':f.live['jobs'][0]['conclusion']='failure'
                    elif failure=='runner':f.live['jobs'][0]['runner_name']='other-runner'
                    elif failure=='workflow':f.live['run']['path']='.github/workflows/unapproved.yml'
                    elif failure=='trust':f.environment['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256']='f'*64
                    elif failure=='verification':
                        path=work/'verification-result.json';value=json.loads(path.read_bytes());value['verified']=False;path.write_bytes(package.canonical(value))
                    with self.assertRaises(ValueError):package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
                self.assertFalse((work/'archive-receipt.json').exists())

    def test_signer_must_be_existing_owner_only_outside_payload_and_payload_must_be_unchanged(self):
        for failure in('permission','inside','payload'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared';self.prepare(work,f)
                publisher=root/'publisher';publisher.touch(mode=0o700)
                verifier=root/'verifier';verifier.touch(mode=0o700)
                key=(work/'payload/existing-file')if failure=='inside'else(root/'existing-key-file');key.touch(mode=0o600)
                if failure=='permission':key.chmod(0o644)
                if failure=='payload':(work/'payload/images/oci-layout').write_bytes(b'changed')
                with patch.object(package.subprocess,'run')as run:
                    with self.assertRaises(ValueError):package.pack(work,publisher,key,verifier,environment=f.environment,runner=run)
                    run.assert_not_called()

    def test_uploaded_refs_require_the_actual_artifact_identity(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work,_,_=self.pack_fixture(root,f)
            package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
            with self.assertRaises(ValueError):package.artifact_refs(work,998,'signed-platform-200.1',environment=f.environment,reader=f.reader)
            self.assertFalse((work/'platform-input.json').exists())

    def test_same_artifact_row_matches_the_actual_assets_receipt_contract_only_after_final_success(self):
        assets=actual_assets()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work,_,_=self.pack_fixture(root,f)
            package.finalize(work,'signed-offline-bundle',environment=f.environment,reader=f.reader)
            row=package.artifact_refs(work,999,'signed-platform-200.1',environment=f.environment,reader=f.reader)
            # The actual owner reader first inspects API artifact size/digest,
            # then delegates a small ZIP to the unchanged original Resolver.
            # Supply a real co-artifact ZIP rather than bypassing those checks
            # with a dictionary-only read(ref) fixture.
            archive=io.BytesIO()
            with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_STORED)as output:
                for field in('archive_ref','source_receipt_ref','archive_receipt_ref'):
                    name=row[field]['file'];output.writestr(name,(work/name).read_bytes())
            original=archive.getvalue();payload=[original]
            item={'id':999,'name':'signed-platform-200.1','expired':False,
                  'size_in_bytes':len(original),'digest':'sha256:'+package.sha(original),
                  'workflow_run':{'id':200,'head_sha':'a'*40}}
            artifact='/repos/goodrain/rainbond/actions/artifacts/999'
            attempt='/repos/goodrain/rainbond/actions/runs/200/attempts/1'
            storage='https://fixture.blob.core.windows.net/signed-platform-small.zip'
            def api(path):
                if path==artifact:return copy.deepcopy(item)
                if path==artifact+'/zip':return {'redirect':storage}
                if path==attempt:return copy.deepcopy(f.live['run'])
                if path==attempt+'/jobs?per_page=100&page=1':return {'jobs':copy.deepcopy(f.live['jobs'])}
                raise AssertionError('unexpected small artifact API fixture path')
            def public(url,limit):
                self.assertEqual(url,storage);self.assertEqual(limit,len(original));return payload[0]
            reader=package.offline_inputs.Resolver(root/'original-small-zip',{},api=api,public=public)
            with patch.dict(os.environ,{'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS':f.caller},clear=True):
                with self.assertRaises(ValueError):assets.signed_job(row,reader)
                f.live['run'].update(status='completed',conclusion='success')
                f.live['jobs'][0].update(status='completed',conclusion='success')
                receipt=assets.signed_job(row,reader)
                self.assertEqual(assets.read_json(reader,row['source_receipt_ref']),
                                 json.loads((work/'source-receipt.json').read_bytes()))
                self.assertEqual(receipt['bundle_kind'],'platform')
                self.assertEqual(receipt['source_receipt_sha256'],row['source_receipt_ref']['sha256'])
                manifest,_=assets.inspect_package(work/'archive.tar','platform','arm64',
                    manifest_sha256=receipt['archive']['bundle_manifest_sha256'])
                self.assertEqual(set(manifest['components']),set(package.COMPONENTS))
                # Metadata success must still depend on the original whole-ZIP
                # API digest when this small-artifact transport is re-read.
                payload[0]=original[:-1]+bytes([original[-1]^1]);reader.artifacts.clear()
                with self.assertRaises(ValueError):assets.signed_job(row,reader)

    def test_payload_inventory_cannot_include_unrelated_files(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared';self.prepare(work,f)
            (work/'payload/unrelated-input.json').write_text('{}\n')
            with self.assertRaises(ValueError):package.inventory(work/'payload')

    def test_non_string_or_missing_primary_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(Path(directory).resolve()/'fixtures')
            for change in(lambda p:p['images']['rbd-api'].update(image=None),
                          lambda p:p['images']['rbd-api'].update(children=None),
                          lambda p:p.update(tag='v0-placeholder')):
                value=copy.deepcopy(f.proof);change(value)
                with self.assertRaises(ValueError):package.component_inputs(value)

    def test_archive_size_limit_fails_in_prepare_before_any_signer_is_used(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures')
            with patch.object(package,'MAX_ARCHIVE',len(f.raw_archive)+1),self.assertRaises(ValueError):
                self.prepare(root/'prepared',f)
            self.assertFalse((root/'prepared').exists())

    def test_original_oci_extraction_rejects_escape_links_duplicates_and_corrupt_blob_names(self):
        for kind in('escape','link','duplicate','hash'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory()as directory:
                body=io.BytesIO()
                with tarfile.open(fileobj=body,mode='w')as archive:
                    name='../../outside'if kind=='escape'else'blobs/sha256/'+'f'*64 if kind=='hash'else'index.json'
                    row=tarfile.TarInfo(name);row.size=2
                    if kind=='link':row.type=tarfile.SYMTYPE;row.linkname='/outside';row.size=0
                    archive.addfile(row,io.BytesIO(b'{}')if row.isfile()else None)
                    if kind=='duplicate':archive.addfile(row,io.BytesIO(b'{}'))
                @contextlib.contextmanager
                def decompressed(path):yield io.BytesIO(body.getvalue())
                with patch.object(package,'decompressed',decompressed),self.assertRaises(ValueError):
                    package.extract_oci(Path(directory).resolve()/'original.tar.zst',Path(directory).resolve()/'extracted')

    def test_four_cli_stages_emit_the_existing_typed_reference_output_names(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();f=self.fixture(root/'fixtures');work=root/'prepared'
            env={**f.environment,'GITHUB_OUTPUT':str(root/'github-output')}
            @contextlib.contextmanager
            def decompressed(path):yield io.BytesIO(f.raw_archive)
            real_pack=package.pack;real_prepare=package.prepare
            def pack(work,publisher,key_file,verifier):
                return real_pack(work,publisher,key_file,verifier,runner=self.mock_tools(Path(work)))
            publisher=root/'publisher';publisher.touch(mode=0o700);key=root/'existing-key-file';key.touch(mode=0o600)
            verifier=root/'verifier';verifier.touch(mode=0o700)
            with patch.dict(os.environ,env,clear=True),patch.object(package,'bundle_module',return_value=f.bundle),\
                 patch.object(package,'decompressed',decompressed),patch.object(package.producer,'fetch_reference',side_effect=f.fetch),\
                 patch.object(package.offline_inputs,'Resolver',return_value=f.reader),patch.object(package,'pack',side_effect=pack),\
                 patch.object(package,'prepare',side_effect=lambda *args,**kwargs:real_prepare(*args,source_root=f.source_root,**kwargs)),\
                 contextlib.redirect_stdout(io.StringIO()):
                package.main(['prepare','--producer-ref-ap',package.producer.encode(f.reference),
                    '--offline-set-ref-ap',package.wire.encode_ref(f.result_ref),'--public-trust-ref-ap',package.wire.encode_ref(f.trust_ref),
                    '--key-id','release-fixture','--platform-range','>=6.12.0 <6.14.0','--caller-workflow-path',f.caller,
                    '--architectures','arm64','--work-dir',str(work)])
                package.main(['pack','--work-dir',str(work),'--publisher',str(publisher),'--key-file',str(key),'--verifier',str(verifier)])
                package.main(['finalize','--work-dir',str(work),'--job-name','signed-offline-bundle'])
                package.main(['artifact-ref','--work-dir',str(work),'--artifact-id','999','--artifact-name','signed-platform-200.1'])
            outputs=dict(line.split('=',1)for line in(root/'github-output').read_text().splitlines())
            self.assertEqual(set(outputs),{'bundle_ref','source_receipt_ref','archive_receipt_ref','platform_input_ap'})
            self.assertEqual(package.wire.decode_ref(outputs['bundle_ref'])['file'],'archive.tar')
            self.assertEqual(json.loads(package.wire.decode_bytes(outputs['platform_input_ap'])),json.loads((work/'platform-input.json').read_bytes()))


def real_verifier_negative_cases(binary):
    """Explicit integration entrypoint after compiling the fixed-source verifier.

    Uses only the published RFC 8032 public-key fixture and authored fake archive;
    it never generates a key, reads a private seed, or calls a signing operation.
    """
    binary=Path(binary).resolve();test=PlatformPackageProducerTests();rows=[]
    cases={'forged-signature':'bundle signature verification failed',
           'unknown-key':'bundle publisher is not trusted',
           'external-trust-mismatch':'external public trust SHA256 differs',
           'invalid-public-key':'external Ed25519 public key must contain 32 bytes',
           'single-amd64':'bundle signature verification failed',
           'single-arm64':'bundle signature verification failed',
           'strict-unknown-field':'invalid strict platform manifest configuration',
           'strict-extra-document':'one platform manifest JSON document required',
           'wrong-component-architecture':'exact four-component platform and declared architecture scope required'}
    for name,expected_error in cases.items():
        with tempfile.TemporaryDirectory(prefix='platform-external-trust-negative-')as directory:
            root=Path(directory).resolve().resolve();fixture=test.fixture(root/'fixture');work=root/'prepared'
            selection=name.removeprefix('single-')if name.startswith('single-')else'amd64,arm64'
            test.prepare(work,fixture,architectures=selection)
            test.mock_publisher(work)(['authored-fixture-not-executed','-source',str(work/'payload'),'-manifest',str(work/'bundle-config.json')],env={})
            trust=work/'public-trust.json';expected_sha=package.file_sha(trust)
            configuration=work/'bundle-config.json'
            if name=='unknown-key':
                trust.write_text(json.dumps({'another-fixture-id':base64.b64encode(PUBLIC_FIXTURE_KEY).decode()}));expected_sha=package.file_sha(trust)
            elif name=='external-trust-mismatch':
                with trust.open('ab')as output:output.write(b'\n')
            elif name=='invalid-public-key':
                trust.write_text(json.dumps({'release-fixture':base64.b64encode(PUBLIC_FIXTURE_KEY[:-1]).decode()}));expected_sha=package.file_sha(trust)
            elif name=='strict-unknown-field':
                value=json.loads(configuration.read_bytes());value['unknown_fixture_field']=True;configuration.write_bytes(package.canonical(value))
            elif name=='strict-extra-document':
                with configuration.open('ab')as output:output.write(b'{}\n')
            elif name=='wrong-component-architecture':
                value=json.loads(configuration.read_bytes());value['components']['rbd-api']['architectures']=['arm64'];configuration.write_bytes(package.canonical(value))
            safe={key:os.environ[key]for key in('PATH','LANG','LC_ALL','TMPDIR')if key in os.environ}
            result=subprocess.run([str(binary),'-archive',str(work/'archive.tar'),'-public-trust',str(trust),
                '-public-trust-sha256',expected_sha,'-manifest',str(configuration)],capture_output=True,text=True,env=safe,timeout=30)
            test.assertEqual(result.returncode,1,result.stderr);test.assertFalse(result.stdout)
            test.assertIn(expected_error,result.stderr)
            rows.append({'case':name,'exit_code':result.returncode,'stdout_empty':True,'reason':expected_error})
    return {'public_fixture':'RFC 8032 test vector 1 public key only','cases':rows,
            'private_key_created_or_read':False,'real_signing_executed':False}


def real_verifier_positive_case(binary,fixture_directory):
    """Inspect a dedicated public fixture exported by existing writeBundle@8ceb.

    The separately authorized library test retains its ephemeral private key only
    in memory. This function receives and reads public test artifacts exclusively.
    """
    root=Path(fixture_directory).resolve();binary=Path(binary).resolve();test=PlatformPackageProducerTests()
    scope=json.loads((root/'fixture-scope.json').read_bytes())
    test.assertTrue(scope.get('test_only'));test.assertFalse(scope.get('private_key_persisted'))
    test.assertTrue(root.name.startswith('platform-unit-test-only-'))
    archive=root/'archive.tar';trust=root/'public-trust.json';configuration=root/'bundle-config.json'
    trust_sha=package.file_sha(trust);config=json.loads(configuration.read_bytes())
    safe={key:os.environ[key]for key in('PATH','LANG','LC_ALL','TMPDIR')if key in os.environ}
    def run(path,checksum):
        return subprocess.run([str(binary),'-archive',str(archive),'-public-trust',str(path),
            '-public-trust-sha256',checksum,'-manifest',str(configuration)],capture_output=True,text=True,env=safe,timeout=30)
    result=run(trust,trust_sha);test.assertEqual(result.returncode,0,result.stderr)
    summary=json.loads(result.stdout);_,raw_sha,count=package.archive_contents(archive)
    actual={'sha256':package.file_sha(archive),'size':archive.stat().st_size,'files':count,'bundle_manifest_sha256':raw_sha}
    package.check_verification(summary,{'public_trust_sha256':trust_sha},config,actual)
    test.assertTrue(summary['verified'])
    wrong=root/'wrong-public-trust.json'
    with wrong.open('xb')as output:
        output.write(package.canonical({config['key_id']:base64.b64encode(PUBLIC_FIXTURE_KEY).decode()}))
    rejected=run(wrong,package.file_sha(wrong))
    test.assertEqual(rejected.returncode,1);test.assertFalse(rejected.stdout)
    test.assertIn('bundle signature verification failed',rejected.stderr)
    test.assertEqual(package.file_sha(archive),actual['sha256'])
    return {'fixture_scope':'unit_test_only','existing_helper':'writeBundle@8ceb','actual_cli_and_inspect':True,
            'positive':{'exit_code':0,'verified':True,'archive_sha256':actual['sha256'],
                        'bundle_manifest_sha256':raw_sha,'public_trust_sha256':trust_sha},
            'same_archive_wrong_external_trust':{'exit_code':1,'stdout_empty':True,'reason':'bundle signature verification failed'},
            'private_key_exported_or_read_by_verifier':False,'production_signing_executed':False}


if __name__=='__main__':unittest.main()

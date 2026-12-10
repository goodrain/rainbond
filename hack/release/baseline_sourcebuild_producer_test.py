"""Lightweight original-OCI capture and reviewed-policy tests; no network/Go."""
import hashlib
import copy
import contextlib
import gzip
import io
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import reviewed_policy


class ReviewedPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name).resolve();self.relative='hack/release/policies/sourcebuild.json'
        self.path=self.root/self.relative;self.path.parent.mkdir(parents=True)
        self.path.write_text('{"namespace":"rbd-system","release":"rainbond","pvc":"existing-pvc"}\n')
        self.git('init','-b','main');self.git('config','user.name','Unit Fixture');self.git('config','user.email','unit@example.invalid')
        self.git('add','--',self.relative);self.git('commit','-m','test: original reviewed policy')
        self.source=self.git('rev-parse','HEAD').strip();self.raw=self.path.read_bytes();self.sha=hashlib.sha256(self.raw).hexdigest()

    def git(self,*arguments):
        result=subprocess.run(['git','-C',str(self.root),*arguments],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr);return result.stdout

    def load(self,**overrides):
        return reviewed_policy.load_reviewed_json(self.root,overrides.get('path',self.relative),
            overrides.get('sha',self.sha),overrides.get('source',self.source))

    # capability_id: rainbond.release.reviewed-nonsecret-json-policy
    def test_original_working_bytes_and_raw_git_blob_and_sha_are_all_bound(self):
        value,raw,origin=self.load()
        self.assertEqual(value['pvc'],'existing-pvc');self.assertEqual(raw,self.raw)
        self.assertEqual(origin,{'commit':self.source,'path':self.relative,'sha256':self.sha,
                               'git_blob':self.git('rev-parse',self.source+':'+self.relative).strip()})
        self.path.write_bytes(self.raw+b' ')
        with self.assertRaises(ValueError):self.load(sha=hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_wrong_source_hash_escape_untracked_and_links_are_rejected(self):
        for change in({'source':'f'*40},{'sha':'f'*64},{'path':'../policy.json'},{'path':str(self.path)}):
            with self.subTest(change=change),self.assertRaises(ValueError):self.load(**change)
        other=self.root/'untracked.json';other.write_text('{}')
        with self.assertRaises(ValueError):self.load(path='untracked.json',sha=hashlib.sha256(other.read_bytes()).hexdigest())
        self.path.unlink();self.path.symlink_to(other)
        with self.assertRaises(ValueError):self.load()

    def test_duplicates_nonfinite_credentials_and_authenticated_urls_fail_without_echo(self):
        for raw in(b'{"pvc":"one","pvc":"two"}',b'{"number":NaN}',b'{"number":1e999}',
                   b'{"password":"$POLICY_PASSWORD"}',b'{"url":"https://fixture@public.invalid/file"}',
                   b'{"url":"https://public.invalid/file?token=$POLICY_TOKEN"}'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw);self.git('add','--',self.relative);self.git('commit','-m','test: invalid reviewed input')
                source=self.git('rev-parse','HEAD').strip()
                with self.assertRaises(ValueError):self.load(source=source,sha=hashlib.sha256(raw).hexdigest())

    def test_reviewed_public_github_json_is_allowed_but_internal_secret_locations_are_not(self):
        relative='.github/policies/public.json';path=self.root/relative;path.parent.mkdir(parents=True);path.write_text('{"namespace":"rbd-system"}')
        self.git('add','--',relative);self.git('commit','-m','test: reviewed public policy location')
        source=self.git('rev-parse','HEAD').strip()
        value,_,_=self.load(path=relative,source=source,sha=hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(value['namespace'],'rbd-system')
        for relative in('.git/config.json','.aws/credentials.json','.ssh/key.json'):
            with self.assertRaises(ValueError):self.load(path=relative,source=source)


class BaselineCaptureTests(unittest.TestCase):
    def fixture(self,directory):
        import baseline_sourcebuild_producer as capture
        root=Path(directory).resolve();root.mkdir(parents=True);source=root/'source';source.mkdir();objects={};images={};scopes={}
        def blob(value,kind):
            raw=capture.canonical(value);digest='sha256:'+capture.sha(raw);objects[digest]=raw
            return {'mediaType':kind,'digest':digest,'size':len(raw)}
        for role,reference in(('buildkit',capture.BUILDKIT),('app-base','registry.example/python:unit-only')):
            native={};configs={};rows=[]
            for arch in capture.ARCHES:
                config=blob({'os':'linux','architecture':arch},'application/vnd.oci.image.config.v1+json')
                layer=(role+'-'+arch).encode();checksum='sha256:'+capture.sha(layer);objects[checksum]=layer
                child=blob({'schemaVersion':2,'mediaType':capture.IMAGE,'config':config,
                    'layers':[{'mediaType':'application/vnd.oci.image.layer.v1.tar','digest':checksum,'size':len(layer)}]},capture.IMAGE)
                rows.append({**child,'platform':{'os':'linux','architecture':arch}});native[arch]=child['digest'];configs[arch]=config['digest']
            index=blob({'schemaVersion':2,'mediaType':capture.INDEX,'manifests':rows},capture.INDEX)
            images[role]={'reference':reference+'@'+index['digest'],'natives':native,'configs':configs}
            scopes[role]=list(capture.ARCHES)
        policy={'schema_version':1,'kind':'rainbond-official612-sourcebuild-policy','core_commit':capture.BASELINE,'architectures':{}}
        for arch in capture.ARCHES:
            policy['architectures'][arch]={role:{'reference':row['reference'],'native_manifest_digest':row['natives'][arch],
                'config_digest':row['configs'][arch],**({'configured_reference':capture.BUILDKIT}if role=='buildkit'else{})}for role,row in images.items()}
        relative='hack/release/policies/old612.json';path=source/relative;path.parent.mkdir(parents=True);path.write_bytes(capture.canonical(policy))
        template=source/capture.TEMPLATE_PATH;template.parent.mkdir(parents=True)
        template.write_bytes(b'FROM @@APP_BASE@@\nENTRYPOINT []\nWORKDIR /app\nCOPY app.py /app/controlled612.py\nEXPOSE 8080\nCMD ["python","/app/controlled612.py"]\n')
        def git(*args):
            done=subprocess.run(['git','-C',str(source),*args],capture_output=True,text=True);self.assertEqual(done.returncode,0,done.stderr);return done.stdout.strip()
        git('init','-b','main');git('config','user.name','Unit Fixture');git('config','user.email','unit@example.invalid')
        git('add','--',relative,capture.TEMPLATE_PATH);git('commit','-m','test: reviewed sourcebuild policy and recipe');sha=git('rev-parse','HEAD')
        caller='.github/workflows/offline-platform-package.yml'
        env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_SHA':sha,'GITHUB_WORKFLOW_SHA':sha,'GITHUB_REF':'refs/heads/main',
             'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'1','RUNNER_NAME':'unit-runner',
             'GITHUB_WORKFLOW_REF':'goodrain/rainbond/'+caller+'@refs/heads/main','OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS':caller}
        identity={'repository':'goodrain/rainbond','source_sha':sha,'workflow_path':caller,'run_id':100,'attempt':1}
        live={'run':{'repository':{'full_name':'goodrain/rainbond'},'id':100,'run_attempt':1,'head_sha':sha,'head_branch':'main',
                     'event':'workflow_dispatch','path':caller,'status':'in_progress','conclusion':None},
              'jobs':[{'id':201,'run_id':100,'run_attempt':1,'head_sha':sha,'name':'signed-offline-bundle',
                       'runner_name':'unit-runner','status':'in_progress','conclusion':None}]}
        class Reader:
            def records(self,producer):return live
            def api(self,path):
                number=int(path.rsplit('/',1)[1]);return {'id':number,'name':{1000:'unit-old612-archives',1001:'unit-old612-profile'}[number],
                    'expired':False,'digest':'sha256:'+'e'*64,'workflow_run':{'id':100,'head_sha':sha}}
        calls=[];exported=[]
        def fetch(kind,reference,limit):
            calls.append((kind,reference));return objects[reference.rsplit('@',1)[1]]
        def export(roots,architectures,output,crane):
            self.assertEqual(architectures,scopes);layout=root/('export-'+str(len(exported)));(layout/'blobs/sha256').mkdir(parents=True)
            descriptors=[]
            for role,reference in roots.items():
                digest=reference.rsplit('@',1)[1];raw=objects[digest]
                descriptors.append({'mediaType':capture.INDEX,'digest':digest,'size':len(raw)})
            (layout/'index.json').write_bytes(capture.canonical({'schemaVersion':2,'manifests':descriptors}))
            (layout/'oci-layout').write_bytes(capture.canonical({'imageLayoutVersion':'1.0.0'}))
            for digest,raw in objects.items():(layout/'blobs/sha256'/digest[7:]).write_bytes(raw)
            _,blobs=capture.oci.verify_layout(layout,roots,architectures);capture.oci.write_archive(layout,Path(output),blobs)
            exported.append(Path(output).read_bytes());return {'schema_version':1,'complete':True,'images':roots,
                'image_architectures':architectures,'sha256':capture.file_sha(output),'bytes':Path(output).stat().st_size}
        tools=root/'tools';tools.mkdir();crane=tools/'crane';crane.write_bytes(b'not executed by unit tests');crane.chmod(0o700)
        return type('Fixture',(),{'root':root,'source':source,'path':relative,'sha':capture.sha(path.read_bytes()),'policy':policy,
            'env':env,'identity':identity,'live':live,'reader':Reader(),'fetch':staticmethod(fetch),'export':staticmethod(export),
            'crane':crane,'calls':calls,'exported':exported,'git':staticmethod(git)})()

    def capture(self,f,architecture='amd64'):
        import baseline_sourcebuild_producer as capture
        with patch.object(capture,'official_source',return_value=b'fs.StringVar(&cc.BuildKitImage, "buildkit-image", "registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0", "description")\n'):
            return capture.capture(f.path,f.sha,architecture,f.crane,f.root/'captured',environment=f.env,
                source_root=f.source,fetch_factory=lambda *args:f.fetch,archive_runner=f.export)

    # capability_id: rainbond.release.official612-sourcebuild-producer
    def test_capture_uses_locked_public_graph_and_bit_preserving_plain_tar(self):
        import baseline_sourcebuild_producer as capture
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(Path(directory)/'fixture');state=self.capture(f,'arm64')
            archive=f.root/'captured'/state['archives'][0]['file']
            self.assertEqual(archive.read_bytes(),gzip.decompress(f.exported[0]))
            self.assertEqual(state['images'],f.policy['architectures']['arm64']);self.assertEqual(state['recipe']['template_sha256'],capture.TEMPLATE_SHA)
            self.assertTrue(f.calls);self.assertTrue(all('@sha256:'in ref for _,ref in f.calls))

    def test_two_uploads_create_exact_profile_without_self_reference_or_future_success(self):
        import baseline_sourcebuild_producer as capture
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(Path(directory)/'fixture');self.capture(f)
            work=f.root/'captured';output=work/'profile.json'
            profile=capture.bind_profile(work,'signed-offline-bundle',1000,'unit-old612-archives',output,environment=f.env,reader=f.reader,source_root=f.source)
            self.assertEqual(set(profile),capture.PROFILE_FIELDS);self.assertIsNone(profile['sdk_inventory_sha256'])
            self.assertEqual(profile['producer'],f.identity);self.assertEqual(profile['job_id'],201)
            row=profile['archives'][0];self.assertEqual(row['archive_ref']['artifact_id'],1000)
            self.assertEqual(profile['folder_inventory_sha256'],capture.sha(capture.canonical({row['archive_ref']['file']:{'sha256':row['sha256'],'size':row['size']}})))
            ref=capture.bind_ref(work,1001,'unit-old612-profile',work/'profile-ref.json',environment=f.env,reader=f.reader,source_root=f.source)
            self.assertEqual(ref['artifact_id'],1001);self.assertEqual(ref['sha256'],capture.file_sha(output))
            self.assertNotEqual(ref['artifact_id'],row['archive_ref']['artifact_id'])

    def test_invalid_policy_or_observed_native_bytes_fail_before_archive(self):
        import baseline_sourcebuild_producer as capture
        for failure in('sha','recipe','policy','observed'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(Path(directory)/'fixture')
                if failure=='sha':f.sha='f'*64
                elif failure=='recipe':(f.source/capture.TEMPLATE_PATH).write_bytes(b'FROM @@APP_BASE@@\n')
                elif failure=='policy':f.env['OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS']=''
                else:
                    original=f.fetch;f.fetch=lambda kind,reference,limit:original(kind,reference,limit)+b' '
                with self.assertRaises(ValueError):self.capture(f)
                self.assertFalse(f.exported)

    def test_committed_wrong_configured_role_or_native_pin_is_rejected_before_archive(self):
        import baseline_sourcebuild_producer as capture
        for failure in('configured-default','extra-role','wrong-native','wrong-config','sdk-extra'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(Path(directory)/'fixture');policy=copy.deepcopy(f.policy);images=policy['architectures']['amd64']
                if failure=='configured-default':images['buildkit']['configured_reference']='registry.example/buildkit:v0.13.0'
                elif failure=='extra-role':images['builder']=copy.deepcopy(images['app-base'])
                elif failure=='wrong-native':images['buildkit']['native_manifest_digest']='sha256:'+'f'*64
                elif failure=='wrong-config':images['app-base']['config_digest']='sha256:'+'f'*64
                else:policy['sdk_inventory_sha256']=None
                path=f.source/f.path;path.write_bytes(capture.canonical(policy));f.git('add','--',f.path);f.git('commit','-m','test: invalid locked sourcebuild policy')
                source=f.git('rev-parse','HEAD');f.env.update(GITHUB_SHA=source,GITHUB_WORKFLOW_SHA=source);f.sha=capture.sha(path.read_bytes())
                with self.assertRaises(ValueError):self.capture(f)
                self.assertFalse(f.exported)

    def test_drifted_archive_and_wrong_artifact_or_job_cannot_emit_profile(self):
        import baseline_sourcebuild_producer as capture
        for failure in('archive','artifact','job','source'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(Path(directory)/'fixture');state=self.capture(f);work=f.root/'captured'
                if failure=='archive':(work/state['archives'][0]['file']).write_bytes(b'altered')
                elif failure=='artifact':f.live['run']['head_sha']='f'*40
                elif failure=='job':f.live['jobs'][0]['conclusion']='failure'
                else:(f.source/f.path).write_bytes(b'{}')
                with self.assertRaises(ValueError):capture.bind_profile(work,'signed-offline-bundle',1000,'unit-old612-archives',work/'profile.json',environment=f.env,reader=f.reader,source_root=f.source)
                self.assertFalse((work/'profile.json').exists())

    def test_profile_upload_must_be_independent_and_original_profile_bytes_preserved(self):
        import baseline_sourcebuild_producer as capture
        for failure in('same-artifact','wrong-name','changed-profile'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(Path(directory)/'fixture');self.capture(f);work=f.root/'captured';output=work/'profile.json'
                capture.bind_profile(work,'signed-offline-bundle',1000,'unit-old612-archives',output,environment=f.env,reader=f.reader,source_root=f.source)
                if failure=='changed-profile':output.write_bytes(output.read_bytes()+b' ')
                artifact=1000 if failure=='same-artifact'else 1001
                name='unit-old612-archives'if failure=='same-artifact'else 'wrong-name'if failure=='wrong-name'else'unit-old612-profile'
                with self.assertRaises(ValueError):capture.bind_ref(work,artifact,name,work/'profile-ref.json',environment=f.env,reader=f.reader,source_root=f.source)
                self.assertFalse((work/'profile-ref.json').exists())

    def test_three_cli_stages_keep_current_main_identity_and_emit_typed_reference(self):
        import baseline_sourcebuild_producer as capture
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(Path(directory)/'fixture');work=f.root/'captured';actual_capture=capture.capture
            actual_profile=capture.bind_profile;actual_ref=capture.bind_ref
            def run_capture(*args):
                return actual_capture(*args,source_root=f.source,fetch_factory=lambda *args:f.fetch,archive_runner=f.export)
            def bind_profile(*args):return actual_profile(*args,source_root=f.source,reader=f.reader)
            def bind_ref(*args):return actual_ref(*args,source_root=f.source,reader=f.reader)
            output=f.root/'github-output';stdout=io.StringIO()
            with patch.dict(os.environ,{**f.env,'GITHUB_OUTPUT':str(output)},clear=True),\
                 patch.object(capture,'capture',side_effect=run_capture),patch.object(capture,'bind_profile',side_effect=bind_profile),\
                 patch.object(capture,'bind_ref',side_effect=bind_ref),patch.object(capture,'official_source',
                    return_value=b'BuildKitImage, "buildkit-image", "registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0"'),\
                 contextlib.redirect_stdout(stdout):
                capture.main(['capture','--policy-path',f.path,'--policy-sha256',f.sha,'--architecture','amd64','--crane',str(f.crane),'--work-dir',str(work)])
                capture.main(['bind-profile','--work-dir',str(work),'--job-name','signed-offline-bundle','--artifact-id','1000',
                    '--artifact-name','unit-old612-archives','--output',str(work/'profile.json')])
                capture.main(['bind-ref','--work-dir',str(work),'--artifact-id','1001','--artifact-name','unit-old612-profile','--output-ref',str(work/'profile-ref.json')])
            key,value=output.read_text().strip().split('=',1)
            self.assertEqual(key,'baseline_sourcebuild_ref_ap');self.assertEqual(capture.wire.decode_ref(value)['artifact_id'],1001)
            self.assertIn('producer_final_success_claimed',stdout.getvalue())


def frozen_consumer_interop(consumer_path):
    """Explicit source-level integration with owner-frozen consumer bytes."""
    import baseline_sourcebuild_producer as capture
    consumer_path=Path(consumer_path);raw=consumer_path.read_bytes()
    expected='bd2fada7ca38049aae35389c8df372f4331bfd16205fe6f2b77d518c5036d3cc'
    if capture.sha(raw)!=expected:raise ValueError('owner-frozen sourcebuild consumer raw SHA differs')
    spec=importlib.util.spec_from_file_location('_frozen_sourcebuild_consumer',consumer_path)
    consumer=importlib.util.module_from_spec(spec);spec.loader.exec_module(consumer)
    assets_path=Path(__file__).resolve().parents[1]/'offline-acceptance-assets/assets.py'
    assets_spec=importlib.util.spec_from_file_location('_sourcebuild_producer_assets',assets_path)
    assets=importlib.util.module_from_spec(assets_spec);assets_spec.loader.exec_module(assets)
    test=BaselineCaptureTests();results=[]
    for architecture in capture.ARCHES:
        with tempfile.TemporaryDirectory()as directory:
            f=test.fixture(Path(directory)/'fixture');test.capture(f,architecture);work=f.root/'captured'
            profile=capture.bind_profile(work,'signed-offline-bundle',1000,'unit-old612-archives',work/'profile.json',environment=f.env,reader=f.reader,source_root=f.source)
            reference=capture.bind_ref(work,1001,'unit-old612-profile',work/'profile-ref.json',environment=f.env,reader=f.reader,source_root=f.source)
            expected_input={'source_commits':{'rainbond':f.env['GITHUB_SHA']}}
            consumer_environment={**f.env,'GITHUB_RUN_ID':'200'}
            baseline=b'BuildKitImage, "buildkit-image", "registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0"'
            with patch.object(consumer,'ROOT',f.source),patch.object(consumer,'_baseline_source',return_value=baseline):
                with test.assertRaises(ValueError):consumer._profile(profile,reference,expected_input,architecture,consumer_environment,f.reader,assets)
                f.live['run'].update(status='completed',conclusion='success');f.live['jobs'][0].update(status='completed',conclusion='success')
                origin=consumer._profile(profile,reference,expected_input,architecture,consumer_environment,f.reader,assets)
                roles=set()
                for row in profile['archives']:roles.update(consumer._oci(work/row['archive_ref']['file'],profile['images'],architecture))
                test.assertEqual(roles,{'buildkit','app-base'});test.assertEqual(origin['commit'],capture.BASELINE)
            results.append({'architecture':architecture,'exact_profile_accepted_after_final_success':True,
                            'in_progress_original_job_rejected':True,'actual_plain_oci_roles':sorted(roles)})
    return {'consumer_raw_sha256':expected,'cases':results,'unit_fixture_only':True,'network_or_platform_executed':False}


if __name__=='__main__':unittest.main()

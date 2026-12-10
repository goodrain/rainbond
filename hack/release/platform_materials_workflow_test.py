"""Exercise static blueprint and old612 material wiring with local CLI seams only."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

CALLER='.github/workflows/offline-platform-package.yml'
BLUEPRINT='hack/release/bootstrap_blueprint_producer.py'
BASELINE='hack/release/baseline_sourcebuild_producer.py'

FAKE_CLI='''import hashlib,json,os,sys
from pathlib import Path
args=sys.argv[1:]
with open(os.environ['CAPTURE_ARGV'],'a')as stream:stream.write(json.dumps(args)+'\\n')
if 'OFFLINE_SIGNING_KEY_BASE64'in os.environ:raise SystemExit('key leaked to public material producer')
script,action=args[:2];options=dict(zip(args[2::2],args[3::2]))
def digest(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(value,sort_keys=True)+'\\n')
def emit(key,value):
 with open(os.environ['GITHUB_OUTPUT'],'a')as stream:stream.write(key+'='+value+'\\n')
if script.endswith('bootstrap_blueprint_producer.py'):
 if action not in('prepare','bind'):raise SystemExit('unexpected blueprint action')
 if digest(options['--policy-path'])!=options['--policy-sha256']:raise SystemExit('policy bytes differ')
 work=Path(options['--work-dir'])
 if action=='prepare':write(work/'bootstrap-blueprint.json',{'kind':'test-only-cli-seam','policy_sha256':options['--policy-sha256']})
 else:
  require=work/'bootstrap-blueprint.json'
  if not require.is_file()or int(options['--artifact-id'])<=0:raise SystemExit('actual original blueprint upload required')
  emit('bootstrap_blueprint_ref','fixture-blueprint-'+options['--artifact-id'])
  emit('bootstrap_input_ap','fixture-bootstrap-input-'+options['--artifact-id'])
elif script.endswith('baseline_sourcebuild_producer.py'):
 work=Path(options['--work-dir']);arch=work.name
 if arch not in('amd64','arm64'):raise SystemExit('separate native directory required')
 archive=work/('official612-sourcebuild-'+arch+'.tar')
 if action=='capture':
  if options['--architecture']!=arch or digest(options['--policy-path'])!=options['--policy-sha256']:raise SystemExit('native policy differs')
  work.mkdir(parents=True);archive.write_bytes(('test-only archive seam '+arch).encode())
 elif action=='bind-profile':
  if options['--job-name']!='signed-offline-bundle'or not archive.is_file():raise SystemExit('original capture required')
  write(options['--output'],{'architecture':arch,'archive_artifact_id':int(options['--artifact-id']),
    'archive_sha256':digest(archive),'archive_name':options['--artifact-name']})
 elif action=='bind-ref':
  profile=json.loads((work/'profile.json').read_bytes());metadata=int(options['--artifact-id'])
  if metadata==profile['archive_artifact_id']:raise SystemExit('profile needs an independent metadata artifact')
  write(options['--output-ref'],{'architecture':arch,'artifact_id':metadata,'profile_sha256':digest(work/'profile.json')})
  emit('baseline_sourcebuild_ref_ap','fixture-profile-'+arch+'-'+str(metadata))
 else:raise SystemExit('unexpected baseline action')
else:raise SystemExit('no signing, network or other producer may run in this test')
'''


class PlatformMaterialsWorkflowTests(unittest.TestCase):
    def setUp(self):
        # Reuse policy/context fixtures without inheriting or collecting the
        # eight signing-workflow tests a second time.
        from platform_package_workflow_test import PlatformPackageWorkflowTests
        self.base=PlatformPackageWorkflowTests();self.addCleanup(self.base.doCleanups);self.base.setUp()
        self.workflow=self.base.workflow;self.job=self.base.job;self.steps=self.base.steps

    def step(self,id):return next(row for row in self.steps if row.get('id')==id)

    def context(self,baseline=True):
        value=self.base.context()
        if baseline:value.update(BASELINE_POLICY_PATH=self.base.baseline_path,BASELINE_POLICY_SHA256=self.base.baseline_sha)
        return value

    def metadata_workspace(self):
        root=self.base.policy_root;bindir=root/'bin';bindir.mkdir()
        python=bindir/'python3';python.write_text('#!'+sys.executable+'\n'+FAKE_CLI);python.chmod(0o755)
        crane=bindir/'crane';crane.write_text('#!/bin/sh\nexit 91\n');crane.chmod(0o755)
        runtime={key:value for key,value in os.environ.items()if key in('PATH','LANG','LC_ALL','LD_LIBRARY_PATH','DYLD_LIBRARY_PATH','SYSTEMROOT')}
        fixture=self.context()
        public=('GITHUB_REPOSITORY','GITHUB_REF','GITHUB_EVENT_NAME','GITHUB_SHA','GITHUB_WORKFLOW_SHA','GITHUB_WORKFLOW_REF',
            'GITHUB_JOB','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','RUNNER_ENVIRONMENT','RUNNER_NAME',
            'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256','OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS',
            'OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS','PRODUCER_REF_AP','OFFLINE_SET_REF_AP','PUBLIC_TRUST_REF_AP',
            'HAS_SIGNING_KEY','KEY_ID','PLATFORM_RANGE','ARCHITECTURES','BOOTSTRAP_POLICY_PATH','BOOTSTRAP_POLICY_SHA256',
            'BASELINE_POLICY_PATH','BASELINE_POLICY_SHA256')
        runtime.update({key:fixture[key]for key in public})
        runtime.update(PATH=str(bindir)+os.pathsep+os.environ['PATH'],CAPTURE_ARGV=str(root/'calls.jsonl'),RUNNER_TEMP=str(root/'runner-temp'),
            GITHUB_OUTPUT=str(root/'outputs'),BLUEPRINT_WORK_DIR=str(root/'offline-bootstrap-blueprint-work'),
            BASELINE_WORK_DIR=str(root/'official612-sourcebuild-work'))
        return root,runtime

    def render(self,value):
        return value.replace('${{ github.run_id }}','100').replace('${{ github.run_attempt }}','2')

    def call(self,id,runtime,uploads=None,overrides=None):
        step=self.step(id);environment=dict(runtime)
        for key,value in step.get('env',{}).items():
            match=re.fullmatch(r'\$\{\{ steps\.([A-Za-z0-9_-]+)\.outputs\.artifact-id \}\}',value)
            if match:environment[key]=str(uploads[match[1]]['artifact-id'])
            elif value=='${{ github.token }}':environment[key]='$GITHUB_TOKEN'
            else:environment[key]=self.render(value)
        environment.update(overrides or{})
        return subprocess.run(['bash','-e','-c',step['run']],cwd=self.base.policy_root,env=environment,capture_output=True,text=True)

    def upload(self,id,artifact_id):
        spec=self.step(id)['with'];paths=spec['path'].strip().splitlines()
        files={name:(self.base.policy_root/name).read_bytes()for name in paths}
        return {'artifact-id':artifact_id,'name':self.render(spec['name']),'files':files}

    # capability_id: rainbond.release.platform-candidate-materials-workflow
    def test_policy_pairs_safe_relative_names_and_independent_baseline_allowlist_fail_closed(self):
        guard=self.step('guard')
        self.assertEqual(self.base.run_python(guard,self.context()).returncode,0)
        disabled=self.context(False);disabled['OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS']=''
        self.assertEqual(self.base.run_python(guard,disabled).returncode,0)
        cases=[{'BOOTSTRAP_POLICY_PATH':''},{'BOOTSTRAP_POLICY_SHA256':''},
            {'BASELINE_POLICY_PATH':''},{'BASELINE_POLICY_SHA256':''},
            {'OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS':''},
            {'OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS':'.github/workflows/other.yml'}]
        for prefix in ('BOOTSTRAP','BASELINE'):
            for path in ('/outside.json','../outside.json','policies/../other.json','.env.json','policies//other.json','policies/./other.json','policy;false.json'):
                cases.append({prefix+'_POLICY_PATH':path})
            cases.extend([{prefix+'_POLICY_SHA256':'bad'},{prefix+'_POLICY_SHA256':'F'*64}])
        for changes in cases:
            with self.subTest(changes=changes):
                rejected=self.base.run_python(guard,{**self.context(),**changes})
                self.assertNotEqual(rejected.returncode,0)
                if 'OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS'in changes:
                    self.assertIn('OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS',rejected.stderr)
                self.assertNotIn(self.context()['PRODUCER_REF_AP'],rejected.stderr+rejected.stdout)

    def test_materials_stay_in_same_protected_job_and_preserve_key_and_full_history_boundaries(self):
        self.assertEqual(set(self.base.jobs),{'signed-offline-bundle'})
        events=self.workflow.get('on',self.workflow.get(True));self.assertEqual(set(events),{'workflow_dispatch'})
        self.assertEqual(self.workflow['permissions'],{'contents':'read','actions':'read'})
        self.assertEqual(self.job['environment'],'cnb-release')
        checkout=next(row for row in self.steps if row.get('uses','').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['fetch-depth'],0)
        self.assertEqual(self.job['env']['OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS'],'${{ vars.OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS }}')
        for name in ('BLUEPRINT_WORK_DIR','BASELINE_WORK_DIR'):
            self.assertTrue(self.job['env'][name].startswith('${{ github.workspace }}/'))
            self.assertNotIn('runner.temp',self.job['env'][name])
        raw='${{ secrets.offline_signing_key_base64 }}'
        for step in self.steps:
            if step.get('id')!='pack':self.assertNotIn(raw,str(step))
        self.assertEqual(self.step('pack')['env']['OFFLINE_SIGNING_KEY_BASE64'],raw)
        ids=[step['id']for step in self.steps if 'id'in step];self.assertEqual(len(ids),len(set(ids)))
        for arch in ('amd64','arm64'):
            self.assertEqual(self.job['outputs']['baseline_sourcebuild_'+arch+'_ref_ap'],
                '${{ steps.baseline-'+arch+'-ref.outputs.baseline_sourcebuild_ref_ap }}')
        self.assertEqual(self.job['outputs']['bootstrap_blueprint_ref'],'${{ steps.blueprint-ref.outputs.bootstrap_blueprint_ref }}')
        self.assertEqual(self.job['outputs']['bootstrap_input_ap'],'${{ steps.blueprint-ref.outputs.bootstrap_input_ap }}')

    def test_blueprint_uses_original_policy_and_small_metadata_before_binding_actual_upload(self):
        root,runtime=self.metadata_workspace();prepare=self.step('blueprint-prepare');upload=self.step('blueprint-upload');bind=self.step('blueprint-ref')
        self.assertEqual(upload['with']['name'],'offline-bootstrap-blueprint-${{ github.run_id }}.${{ github.run_attempt }}')
        self.assertEqual(upload['with']['path'],'offline-bootstrap-blueprint-work/bootstrap-blueprint.json')
        self.assertEqual(bind['env']['ARTIFACT_ID'],'${{ steps.blueprint-upload.outputs.artifact-id }}')
        self.assertEqual(bind['env']['ARTIFACT_NAME'],upload['with']['name'])
        positions=[self.steps.index(step)for step in (prepare,upload,bind)];self.assertEqual(positions,sorted(positions))
        self.assertNotIn('--artifact-id',prepare['run']);self.assertNotIn('${{',prepare['run'])
        result=self.call('blueprint-prepare',runtime);self.assertEqual(result.returncode,0,result.stderr)
        data=(root/'offline-bootstrap-blueprint-work/bootstrap-blueprint.json').read_bytes()
        actual=self.upload('blueprint-upload',301)
        result=self.call('blueprint-ref',runtime,{'blueprint-upload':actual});self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((root/'offline-bootstrap-blueprint-work/bootstrap-blueprint.json').read_bytes(),data)
        calls=[json.loads(row)for row in (root/'calls.jsonl').read_text().splitlines()]
        self.assertEqual([argv[:2]for argv in calls],[[BLUEPRINT,'prepare'],[BLUEPRINT,'bind']])
        expected={'--producer-ref-ap':runtime['PRODUCER_REF_AP'],'--policy-path':runtime['BOOTSTRAP_POLICY_PATH'],
            '--policy-sha256':runtime['BOOTSTRAP_POLICY_SHA256'],'--work-dir':runtime['BLUEPRINT_WORK_DIR']}
        self.assertEqual(dict(zip(calls[0][2::2],calls[0][3::2])),expected)
        self.assertEqual(dict(zip(calls[1][2::2],calls[1][3::2])),{**expected,'--artifact-id':'301','--artifact-name':actual['name']})
        outputs=dict(line.split('=',1)for line in (root/'outputs').read_text().splitlines())
        self.assertEqual(set(outputs),{'bootstrap_blueprint_ref','bootstrap_input_ap'})

    def test_baseline_two_upload_stages_are_optional_independent_and_never_self_referencing(self):
        capture=self.step('baseline-capture');self.assertEqual(capture['if'],"inputs.baseline_policy_path != ''")
        self.assertLess(self.steps.index(capture),self.steps.index(self.step('pack')))
        self.assertLess(self.steps.index(self.step('compile')),self.steps.index(capture))
        self.assertNotIn('--artifact-id',capture['run'])
        names=set()
        for arch in ('amd64','arm64'):
            upload=self.step('baseline-'+arch+'-upload');profile=self.step('baseline-'+arch+'-profile')
            metadata=self.step('baseline-'+arch+'-metadata');ref=self.step('baseline-'+arch+'-ref')
            for step in (upload,profile,metadata,ref):self.assertEqual(step['if'],capture['if'])
            positions=[self.steps.index(step)for step in (capture,upload,profile,metadata,ref)];self.assertEqual(positions,sorted(positions))
            self.assertEqual(upload['with']['path'],'official612-sourcebuild-work/'+arch+'/official612-sourcebuild-'+arch+'.tar')
            self.assertEqual(upload['with']['compression-level'],0)
            self.assertEqual(metadata['with']['path'],'official612-sourcebuild-work/'+arch+'/profile.json')
            self.assertEqual(profile['env']['ARTIFACT_ID'],'${{ steps.baseline-'+arch+'-upload.outputs.artifact-id }}')
            self.assertEqual(profile['env']['ARTIFACT_NAME'],upload['with']['name'])
            self.assertEqual(ref['env']['ARTIFACT_ID'],'${{ steps.baseline-'+arch+'-metadata.outputs.artifact-id }}')
            self.assertEqual(ref['env']['ARTIFACT_NAME'],metadata['with']['name'])
            self.assertIn('/profile-ref.json',ref['run']);self.assertNotIn('/profile-ref.json',metadata['with']['path'])
            for step in (upload,metadata):self.assertNotIn(step['with']['name'],names);names.add(step['with']['name'])

    def test_baseline_cli_preserves_each_archives_real_id_then_binds_a_distinct_profile_artifact(self):
        root,runtime=self.metadata_workspace();result=self.call('baseline-capture',runtime)
        self.assertEqual(result.returncode,0,result.stderr)
        captured=[json.loads(row)for row in (root/'calls.jsonl').read_text().splitlines()]
        self.assertEqual(len(captured),2)
        for index,arch in enumerate(('amd64','arm64')):
            self.assertEqual(captured[index][:2],[BASELINE,'capture'])
            options=dict(zip(captured[index][2::2],captured[index][3::2]))
            self.assertEqual(set(options),{'--policy-path','--policy-sha256','--architecture','--crane','--work-dir'})
            self.assertEqual(options['--policy-path'],runtime['BASELINE_POLICY_PATH']);self.assertEqual(options['--policy-sha256'],runtime['BASELINE_POLICY_SHA256'])
            self.assertEqual(options['--architecture'],arch);self.assertEqual(options['--work-dir'],runtime['BASELINE_WORK_DIR']+'/'+arch)
        refs={}
        for index,arch in enumerate(('amd64','arm64')):
            archive=self.upload('baseline-'+arch+'-upload',101+index)
            result=self.call('baseline-'+arch+'-profile',runtime,{'baseline-'+arch+'-upload':archive})
            self.assertEqual(result.returncode,0,result.stderr)
            profile=Path(runtime['BASELINE_WORK_DIR'])/arch/'profile.json';before=profile.read_bytes()
            value=json.loads(before);self.assertEqual(value['archive_artifact_id'],101+index)
            self.assertEqual(value['archive_sha256'],hashlib.sha256(next(iter(archive['files'].values()))).hexdigest())
            metadata=self.upload('baseline-'+arch+'-metadata',201+index)
            result=self.call('baseline-'+arch+'-ref',runtime,{'baseline-'+arch+'-metadata':metadata})
            self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(profile.read_bytes(),before)
            ref=json.loads((profile.parent/'profile-ref.json').read_bytes());refs[arch]=ref
            self.assertEqual(ref['artifact_id'],201+index);self.assertEqual(ref['profile_sha256'],hashlib.sha256(before).hexdigest())
            rejected=self.call('baseline-'+arch+'-ref',runtime,{'baseline-'+arch+'-metadata':archive})
            self.assertNotEqual(rejected.returncode,0)
            self.assertEqual(json.loads((profile.parent/'profile-ref.json').read_bytes()),ref)
        self.assertNotEqual(refs['amd64']['artifact_id'],refs['arm64']['artifact_id'])
        outputs=[line for line in (root/'outputs').read_text().splitlines()if line.startswith('baseline_sourcebuild_ref_ap=')]
        self.assertEqual(len(outputs),2);self.assertNotEqual(outputs[0],outputs[1])
        calls=[json.loads(row)for row in (root/'calls.jsonl').read_text().splitlines()]
        for argv in calls[2:]:
            options=dict(zip(argv[2::2],argv[3::2]))
            if argv[1]=='bind-profile':self.assertEqual(options['--job-name'],'signed-offline-bundle')
            self.assertNotIn('pack',argv)

    def test_raw_policy_hash_mismatch_propagates_before_material_metadata_or_refs_exist(self):
        root,runtime=self.metadata_workspace()
        blueprint=self.call('blueprint-prepare',runtime,overrides={'BOOTSTRAP_POLICY_SHA256':'f'*64})
        self.assertNotEqual(blueprint.returncode,0)
        self.assertFalse((Path(runtime['BLUEPRINT_WORK_DIR'])/'bootstrap-blueprint.json').exists())
        baseline=self.call('baseline-capture',runtime,overrides={'BASELINE_POLICY_SHA256':'f'*64})
        self.assertNotEqual(baseline.returncode,0)
        self.assertFalse(Path(runtime['BASELINE_WORK_DIR']).exists())
        self.assertFalse((root/'outputs').exists())

    def test_original_signed_platform_coartifact_and_material_metadata_remain_separate(self):
        platform=self.step('bundle-upload')['with']
        self.assertEqual(set(platform['path'].splitlines()),{'offline-platform-package-work/archive.tar',
            'offline-platform-package-work/source-receipt.json','offline-platform-package-work/archive-receipt.json'})
        self.assertEqual(platform['compression-level'],0)
        for step in self.steps:
            if step.get('uses','').startswith('actions/upload-artifact@')and step.get('id')!='bundle-upload':
                self.assertNotEqual(step['with']['name'],platform['name'])
                self.assertNotIn('source-receipt.json',step['with']['path']);self.assertNotIn('archive-receipt.json',step['with']['path'])
        for id in ('blueprint-prepare','blueprint-ref','baseline-capture',
            'baseline-amd64-profile','baseline-amd64-ref','baseline-arm64-profile','baseline-arm64-ref'):
            command=self.step(id)['run'];self.assertNotIn('${{',command)
            for forbidden in ('--key-file','--publisher','gh workflow run','gh release','verified=true','ssh '):self.assertNotIn(forbidden,command)


    def test_failure_artifact_contains_only_public_status_without_materials_or_credentials(self):
        steps=self.steps
        diagnostic=next(row for row in steps if row.get('id')=='failure-diagnostic')
        self.assertEqual(diagnostic['if'],'failure()')
        with tempfile.TemporaryDirectory() as directory:
            environment={'RUNNER_TEMP':directory,'GITHUB_SHA':'a'*40,'GITHUB_RUN_ID':'17','GITHUB_RUN_ATTEMPT':'1',
                'STAGE_PACK':'failure','GH_TOKEN':'never-artifact-this-fixture','OFFLINE_SIGNING_KEY_BASE64':'never-artifact-this-fixture'}
            result=subprocess.run([sys.executable,'-c',diagnostic['run']],env=environment,capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            raw=(Path(directory)/'platform-package-failure.json').read_text();value=json.loads(raw)
            self.assertNotIn('never-artifact-this-fixture',raw)
            self.assertIs(value['release_ready'],False);self.assertIs(value['platform_deployed'],False)
            self.assertEqual(value['stages']['pack'],'failure')
        upload=next(row for row in steps if row.get('name')=='Retain only the public failure status JSON')
        self.assertEqual(upload['if'],'failure()')
        self.assertEqual(upload['with']['path'],'${{ runner.temp }}/platform-package-failure.json')
        self.assertNotIn('*',upload['with']['path'])


if __name__=='__main__':unittest.main()

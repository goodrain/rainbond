"""Guard the standalone signing workflow without running pack, Go or Docker."""
import ast
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT=Path(__file__).resolve().parents[2]
CALLER='.github/workflows/offline-platform-package.yml'
CANDIDATE='PLATFORM_PACKAGE_WORKFLOW_PATH'


# capability_id: rainbond.release.platform-package-workflow
class PlatformPackageWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load(Path(os.environ.get(CANDIDATE,ROOT/CALLER)).read_text())
        self.jobs=self.workflow['jobs'];self.job=self.jobs['signed-offline-bundle'];self.steps=self.job['steps']
        self.policy_directory=tempfile.TemporaryDirectory(prefix='platform-workflow-policy-')
        self.addCleanup(self.policy_directory.cleanup)
        self.policy_root=Path(self.policy_directory.name).resolve()
        self.bootstrap_path='policies/bootstrap.json';self.baseline_path='policies/baseline.json'
        for name in (self.bootstrap_path,self.baseline_path):
            path=self.policy_root/name;path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(json.dumps({'fixture':'workflow policy path/hash only','name':name})+'\n')
        self.bootstrap_sha=hashlib.sha256((self.policy_root/self.bootstrap_path).read_bytes()).hexdigest()
        self.baseline_sha=hashlib.sha256((self.policy_root/self.baseline_path).read_bytes()).hexdigest()

    def step(self,name):return next(row for row in self.steps if row.get('id')==name)

    def context(self):
        return {**os.environ,'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_REF':'refs/heads/main',
            'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_SHA':'a'*40,'GITHUB_WORKFLOW_SHA':'a'*40,
            'GITHUB_WORKFLOW_REF':'goodrain/rainbond/'+CALLER+'@refs/heads/main',
            'GITHUB_JOB':'signed-offline-bundle','GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'2',
            'RUNNER_ENVIRONMENT':'github-hosted','RUNNER_NAME':'fixture-hosted',
            'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256':'b'*64,
            'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS':CALLER,'HAS_SIGNING_KEY':'true',
            'PRODUCER_REF_AP':'A'*32,'OFFLINE_SET_REF_AP':'B'*32,'PUBLIC_TRUST_REF_AP':'C'*32,
            'KEY_ID':'independently-provisioned-fixture-id','PLATFORM_RANGE':'>=6.12.0 <6.14.0','ARCHITECTURES':'both',
            'BOOTSTRAP_POLICY_PATH':self.bootstrap_path,'BOOTSTRAP_POLICY_SHA256':self.bootstrap_sha,
            'BASELINE_POLICY_PATH':'','BASELINE_POLICY_SHA256':'','OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS':CALLER}

    def run_python(self,step,environment=None,cwd=None):
        self.assertEqual(step['shell'],'python3 {0}')
        return subprocess.run([sys.executable,'-c',step['run']],env=environment or self.context(),cwd=cwd or self.policy_root,capture_output=True,text=True)

    def test_only_official_standalone_dispatch_with_ten_explicit_inputs_and_read_permissions(self):
        events=self.workflow.get('on',self.workflow.get(True))
        self.assertEqual(set(events),{'workflow_dispatch'})
        inputs=events['workflow_dispatch']['inputs']
        self.assertEqual(set(inputs),{'producer_ref_ap','offline_set_ref_ap','public_trust_ref_ap','key_id','platform_range','architectures',
            'bootstrap_policy_path','bootstrap_policy_sha256','baseline_policy_path','baseline_policy_sha256'})
        for name in ('key_id','platform_range','bootstrap_policy_path','bootstrap_policy_sha256'):
            self.assertIs(inputs[name]['required'],True);self.assertNotIn('default',inputs[name])
        for name in ('baseline_policy_path','baseline_policy_sha256'):
            self.assertIs(inputs[name]['required'],False);self.assertEqual(inputs[name]['default'],'')
        self.assertEqual(inputs['architectures']['options'],['both','amd64','arm64'])
        self.assertEqual(inputs['architectures']['default'],'both')
        self.assertEqual(set(self.jobs),{'signed-offline-bundle'})
        self.assertEqual(self.job['name'],'signed-offline-bundle')
        self.assertEqual(self.job['runs-on'],'ubuntu-24.04');self.assertEqual(self.job['environment'],'cnb-release')
        self.assertEqual(self.workflow['permissions'],{'contents':'read','actions':'read'})
        checkout=next(row for row in self.steps if row.get('uses','').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['ref'],'${{ github.workflow_sha }}')
        self.assertIs(checkout['with']['persist-credentials'],False)
        self.assertEqual(checkout['with']['fetch-depth'],0)
        for name in ('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256','OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS'):
            self.assertEqual(self.job['env'][name],'${{ vars.'+name+' }}')

    def test_context_guard_rejects_wrong_repository_ref_event_workflow_or_runtime_before_preparation(self):
        guard=self.step('guard');outcome=self.run_python(guard)
        self.assertEqual(outcome.returncode,0,outcome.stderr)
        cases={'GITHUB_REPOSITORY':'fixture/fork','GITHUB_REF':'refs/heads/feature','GITHUB_EVENT_NAME':'pull_request',
            'GITHUB_WORKFLOW_SHA':'c'*40,'GITHUB_WORKFLOW_REF':'goodrain/rainbond/.github/workflows/other.yml@refs/heads/main',
            'GITHUB_JOB':'other-job','RUNNER_ENVIRONMENT':'self-hosted','GITHUB_RUN_ID':'0','GITHUB_RUN_ATTEMPT':'0'}
        for name,value in cases.items():
            with self.subTest(name=name):self.assertNotEqual(self.run_python(guard,{**self.context(),name:value}).returncode,0)
        self.assertLess(self.steps.index(guard),self.steps.index(self.step('sources')))
        self.assertLess(self.steps.index(guard),self.steps.index(self.step('prepare')))

    def test_missing_key_and_independent_vars_fail_closed_without_printing_input_values(self):
        guard=self.step('guard')
        for name in ('HAS_SIGNING_KEY','OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256','OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS'):
            with self.subTest(name=name):
                result=self.run_python(guard,{**self.context(),name:'false'if name=='HAS_SIGNING_KEY'else''})
                self.assertNotEqual(result.returncode,0)
                expected='offline_signing_key_base64'if name=='HAS_SIGNING_KEY'else name
                self.assertIn(expected,result.stderr)
                self.assertNotIn(self.context()['PRODUCER_REF_AP'],result.stderr+result.stdout)
        for name,value in [('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256','bad'),
            ('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS','.github/workflows/other.yml'),('KEY_ID',''),('PLATFORM_RANGE',''),('ARCHITECTURES','unknown')]:
            with self.subTest(name=name):self.assertNotEqual(self.run_python(guard,{**self.context(),name:value}).returncode,0)

    def test_required_real_sources_fail_before_compilers_and_secret_loading(self):
        step=self.step('sources');tree=ast.parse(step['run'])
        required=next(ast.literal_eval(node.value)for node in ast.walk(tree)
            if isinstance(node,ast.Assign)and any(isinstance(target,ast.Name)and target.id=='required'for target in node.targets))
        self.assertIn('cmd/offline-package/main.go',required)
        self.assertIn('hack/release/platform_package_verify.go',required)
        self.assertIn('hack/cnb-release/offline_bundle.py',required)
        for name in ('hack/release/reviewed_policy.py','hack/release/bootstrap_blueprint_producer.py',
            'hack/release/baseline_sourcebuild_producer.py','hack/offline-acceptance-assets/bootstrap_blueprint.py',
            'hack/upgrade-validation/acceptance_receipt.py','hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in'):
            self.assertIn(name,required)
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory)
            for name in required:
                file=root/name;file.parent.mkdir(parents=True,exist_ok=True);file.write_text('source-existence fixture only\n')
            self.assertEqual(self.run_python(step,cwd=root).returncode,0)
            for name in required:
                file=root/name;file.unlink();result=self.run_python(step,cwd=root)
                self.assertNotEqual(result.returncode,0);self.assertIn(name,result.stderr)
                file.write_text('source-existence fixture only\n')
        self.assertLess(self.steps.index(step),self.steps.index(self.step('compile')))
        self.assertLess(self.steps.index(self.step('compile')),self.steps.index(self.step('pack')))

    def test_prepare_compile_and_current_job_finalizer_use_existing_exact_cli_contract(self):
        compile=self.step('compile')['run']
        self.assertNotIn("-p1",compile,"Go requires -p=1 or -p 1")
        self.assertIn('go build -mod=readonly -p=1 -o "$RUNNER_TEMP/offline-package" ./cmd/offline-package',compile)
        self.assertIn('go build -mod=readonly -p=1 -o "$RUNNER_TEMP/platform-package-verify" ./hack/release/platform_package_verify.go',compile)
        prepare=self.step('prepare')['run']
        for name in ('producer-ref-ap','offline-set-ref-ap','public-trust-ref-ap','key-id','platform-range','work-dir','architectures'):
            self.assertIn('--'+name,prepare)
        self.assertIn('--caller-workflow-path '+CALLER,prepare)
        self.assertNotIn('${{',prepare)
        self.assertIn('amd64,arm64',prepare)
        final=self.step('finalize')['run']
        self.assertIn('platform_package_producer.py finalize',final)
        self.assertIn('--job-name signed-offline-bundle',final)
        self.assertNotIn('gh run watch',final)
        order=['guard','sources','compile','prepare','pack','finalize','bundle-upload','refs']
        positions=[self.steps.index(self.step(name))for name in order]
        self.assertEqual(positions,sorted(positions))
        go=next(row for row in self.steps if row.get('uses','').startswith('actions/setup-go@'))
        self.assertEqual(go['with']['go-version-file'],'go.mod')
        python=next(row for row in self.steps if row.get('uses','').startswith('actions/setup-python@'))
        self.assertEqual(python['with']['python-version'],'3.12')

    def test_prepare_maps_architecture_choice_without_shell_input_interpolation(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);bindir=root/'bin';bindir.mkdir();capture=root/'arguments.json'
            python=bindir/'python3'
            python.write_text('#!'+sys.executable+'\nimport json,os,sys\nfrom pathlib import Path\nPath(os.environ["CAPTURE_ARGV"]).write_text(json.dumps(sys.argv[1:]))\n')
            python.chmod(0o755)
            for choice,expected in [('both','amd64,arm64'),('amd64','amd64'),('arm64','arm64')]:
                environment={**self.context(),'ARCHITECTURES':choice,'PATH':str(bindir)+os.pathsep+os.environ['PATH'],
                    'DOCKER_CONFIG':str(root/'public-profile'),'PACKAGE_WORK_DIR':str(root/'work'),'CAPTURE_ARGV':str(capture)}
                result=subprocess.run(['bash','-e','-c',self.step('prepare')['run']],env=environment,cwd=root,capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                arguments=json.loads(capture.read_bytes())
                self.assertEqual(arguments[:2],['hack/release/platform_package_producer.py','prepare'])
                self.assertEqual(arguments[arguments.index('--architectures')+1],expected)
                self.assertEqual(arguments[arguments.index('--key-id')+1],environment['KEY_ID'])
                self.assertEqual(arguments[arguments.index('--caller-workflow-path')+1],CALLER)
            capture.unlink()
            environment['ARCHITECTURES']='amd64;false'
            result=subprocess.run(['bash','-e','-c',self.step('prepare')['run']],env=environment,cwd=root,capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0);self.assertFalse(capture.exists())

    def test_existing_key_value_is_scoped_only_to_pack_and_always_removed_outside_payload(self):
        raw='${{ secrets.offline_signing_key_base64 }}'
        self.assertNotIn(raw,str(self.workflow.get('env',{})))
        self.assertNotIn(raw,str(self.job.get('env',{})))
        pack=self.step('pack')
        for step in self.steps:
            if step is not pack:self.assertNotIn(raw,str(step))
        self.assertEqual(pack['env']['OFFLINE_SIGNING_KEY_BASE64'],raw)
        self.assertEqual(self.step('guard')['env']['HAS_SIGNING_KEY'],"${{ secrets.offline_signing_key_base64 != '' }}")
        script=pack['run'];ast.parse(script)
        self.assertIn("os.environ.pop('OFFLINE_SIGNING_KEY_BASE64'",script)
        self.assertIn('base64.b64decode',script);self.assertIn('8192',script);self.assertIn('0o600',script)
        self.assertIn('tempfile.mkstemp',script);self.assertIn("dir=os.environ['RUNNER_TEMP']",script)
        self.assertIn('signal.SIGTERM',script);self.assertIn('signal.SIGINT',script)
        self.assertIn('finally:',script);self.assertIn('unlink',script)
        cleanup=script.split('finally:',1)[1]
        self.assertLess(cleanup.index('key_path.unlink'),cleanup.index('os.killpg'))
        self.assertIn("'--verifier'",script);self.assertIn("'platform-package-verify'",script)
        self.assertNotIn('verified',script)
        self.assertNotIn('generate',script)

    def test_one_uncompressed_artifact_has_only_archive_and_two_receipts_and_refs_are_separate(self):
        upload=self.step('bundle-upload')['with']
        self.assertEqual(upload['compression-level'],0)
        self.assertEqual(set(upload['path'].strip().splitlines()),{
            'offline-platform-package-work/archive.tar','offline-platform-package-work/source-receipt.json',
            'offline-platform-package-work/archive-receipt.json'})
        self.assertEqual(upload['if-no-files-found'],'error')
        refs=self.step('refs')
        self.assertEqual(refs['env']['ARTIFACT_ID'],'${{ steps.bundle-upload.outputs.artifact-id }}')
        self.assertEqual(refs['env']['ARTIFACT_NAME'],upload['name'])
        self.assertIn('platform_package_producer.py artifact-ref',refs['run'])
        separate=self.step('public-input')['with']
        self.assertEqual(separate['path'],'offline-platform-package-work/platform-input.json')
        self.assertNotEqual(separate['name'],upload['name'])
        self.assertEqual(self.job['outputs']['platform_input_ap'],'${{ steps.refs.outputs.platform_input_ap }}')
        for row in self.steps:
            command=row.get('run','')
            for forbidden in ('gh release','gh workflow run','upgrade-versions.json','tosutil cp','ssh '):
                self.assertNotIn(forbidden,command)


if __name__=='__main__':unittest.main()

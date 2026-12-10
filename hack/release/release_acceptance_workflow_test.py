"""Exercise acceptance wiring without Docker, downloads, Go or private helpers.

Source/native-host checks and external commands are bounded test doubles. When
available, the committed isolated driver supplies the real pure lock validator.
"""
import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

ROOT=Path(__file__).resolve().parents[2]
WORKFLOW='.github/workflows/release-613-acceptance.yml'
LOCK='hack/upgrade-validation/fixtures/native-tools-lock.json'


def require(value,message):
    if not value:raise ValueError(message)


class ReleaseAcceptanceWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load(Path(os.environ.get('RELEASE_ACCEPTANCE_WORKFLOW_PATH',ROOT/WORKFLOW)).read_text())
        self.jobs=self.workflow['jobs'];self.steps=self.jobs['acceptance']['steps']
        self.source=Path(os.environ.get('RELEASE_ACCEPTANCE_WORKFLOW_SOURCE_ROOT',ROOT))

    def step(self,fragment,job='acceptance'):
        return next(row for row in self.jobs[job]['steps']if fragment in row.get('name',''))

    def python(self,step):
        lines=step['run'].strip().splitlines();marker=lines[0].split('<<',1)[1].strip().strip("'\"")
        self.assertEqual(lines[-1],marker)
        return '\n'.join(lines[1:-1])+'\n'

    def execute(self,step,module_name,module,environment):
        with patch.dict(sys.modules,{module_name:module}),patch.dict(os.environ,environment,clear=True),\
             patch.object(sys,'path',list(sys.path)),contextlib.redirect_stdout(io.StringIO()):
            exec(compile(self.python(step),'<workflow-contract>','exec'),{'__name__':'workflow_contract'})

    def fixture(self,root,arch='amd64'):
        root=Path(root).resolve();source=root/'source';lock_path=source/LOCK
        lock_path.parent.mkdir(parents=True);runtime=root/'outer-temp';runtime.mkdir()
        driver_path=self.source/'hack/upgrade-validation/isolated_container.py'
        if driver_path.is_file():
            spec=importlib.util.spec_from_file_location('_acceptance_workflow_driver',driver_path)
            driver=importlib.util.module_from_spec(spec)
            # Read the fixed runtime without writing __pycache__ into its tree.
            exec(compile(driver_path.read_bytes(),str(driver_path),'exec'),driver.__dict__)
            raw=(self.source/LOCK).read_bytes();validator=driver.validate_tool_lock;server=driver.validate_server
        else:
            # A root unit checkout need not contain the separately owned driver.
            # The workflow itself still executes every hash/path guard and must
            # honor a rejecting driver before reaching any external operation.
            driver=ModuleType('isolated_container');driver.SHA=re.compile('[a-f0-9]{64}\\Z')
            driver.sha=lambda data:hashlib.sha256(data).hexdigest();driver.require=require
            raw=json.dumps({'base_image':'docker.io/library/ubuntu:24.04@sha256:'+'d'*64}).encode()
            validator=None;server=None
        lock_path.write_bytes(raw);lock=json.loads(raw);driver.SOURCE=source
        driver.regular=Mock(side_effect=lambda path,**kwargs:Path(path).absolute())
        driver.validate_outer=Mock();driver.validate_source=Mock()
        driver.validate_tool_lock=Mock(side_effect=validator)if validator else Mock(return_value={})
        driver.validate_server=Mock(side_effect=server)if server else Mock()
        driver.local_endpoint=Mock(return_value='unix:///run/docker.sock')
        def docker(context,arguments,**kwargs):
            config=json.loads((Path(context['work'])/'docker-config/config.json').read_bytes())
            self.assertEqual(config,{'auths':{},'proxies':{}})
            if arguments[:1]==['info']:return json.dumps({'OSType':'linux','Architecture':arch})
            if arguments[:1]==['pull']:return ''
            if arguments[:2]==['image','inspect']:
                return json.dumps([{'Os':'linux','Architecture':arch,'Id':'sha256:'+'e'*64}])
            raise AssertionError('no Docker operation outside the cache contract is permitted')
        driver.docker=Mock(side_effect=docker)
        environment={key:os.environ[key]for key in ('PATH','LANG','LC_ALL','LD_LIBRARY_PATH')if key in os.environ}
        environment.update(NATIVE_ARCH=arch,GITHUB_SHA='a'*40,RUNNER_TEMP=str(runtime),
            ACCEPTANCE_CONTAINER_BASE_IMAGE=lock['base_image'],ACCEPTANCE_CONTAINER_TOOL_LOCK=str(lock_path),
            ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256=hashlib.sha256(raw).hexdigest())
        return driver,environment

    # capability_id: rainbond.release.native-acceptance-workflow
    def test_dispatch_architectures_permissions_and_independent_tool_config_are_fixed(self):
        events=self.workflow.get('on',self.workflow.get(True));self.assertEqual(set(events),{'workflow_dispatch'})
        inputs=events['workflow_dispatch']['inputs']
        self.assertFalse(inputs['negative_inputs_ref_ap']['required']);self.assertEqual(inputs['negative_inputs_ref_ap']['default'],'')
        for arch in ('amd64','arm64'):
            key='baseline_sourcebuild_'+arch+'_ref_ap'
            self.assertFalse(inputs[key]['required']);self.assertEqual(inputs[key]['default'],'')
            self.assertEqual(self.jobs['acceptance']['env']['BASELINE_SOURCEBUILD_'+arch.upper()+'_REF_AP'],'${{ inputs.'+key+' }}')
        self.assertEqual(self.workflow['permissions'],{'contents':'read','actions':'read'})
        self.assertEqual(self.workflow['env']['PYTHONDONTWRITEBYTECODE'],'1')
        job=self.jobs['acceptance'];self.assertIn("github.repository == 'goodrain/rainbond'",job['if'])
        self.assertIn("github.ref == 'refs/heads/main'",job['if']);self.assertIs(job['strategy']['fail-fast'],False)
        self.assertEqual(job['strategy']['matrix']['include'],[
            {'arch':'amd64','runner':'ubuntu-24.04'},{'arch':'arm64','runner':'ubuntu-24.04-arm'}])
        self.assertEqual(job['env']['ACCEPTANCE_CONTAINER_BASE_IMAGE'],'${{ vars.ACCEPTANCE_CONTAINER_BASE_IMAGE }}')
        self.assertEqual(job['env']['ACCEPTANCE_CONTAINER_TOOL_LOCK'],'${{ github.workspace }}/'+LOCK)
        self.assertEqual(job['env']['ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256'],'${{ vars.ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256 }}')
        for value in job['env'].values():self.assertNotIn('||',value)
        checkout=next(row for row in self.steps if row.get('uses','').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['ref'],'${{ github.sha }}');self.assertIs(checkout['with']['persist-credentials'],False)

    def baseline_refs(self):
        path=self.source/'hack/cnb-release/offline_wire.py'
        module=ModuleType('_original_baseline_wire');exec(compile(path.read_bytes(),str(path),'exec'),module.__dict__)
        return {arch:module.encode_ref({'kind':'github_artifact','repository':'goodrain/rainbond','run_id':100,
            'attempt':2,'artifact_id':201+index,'name':'official612-sourcebuild-profile-'+arch+'-100.2',
            'file':'profile.json','sha256':str(index+1)*64,'size':32})for index,arch in enumerate(('amd64','arm64'))}

    def test_original_runtime_cli_receives_optional_negative_ref_without_a_replacement_protocol(self):
        step=self.step('Execute the exact candidate');self.assertEqual(step['env']['NEGATIVE_INPUTS_REF_AP'],'${{ inputs.negative_inputs_ref_ap }}')
        self.assertEqual(step['env'].get('OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS'),'${{ vars.OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS }}')
        self.assertNotIn('${{',step['run']);self.assertNotIn('||',step['run'])
        refs=self.baseline_refs()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();bindir=root/'bin';bindir.mkdir();capture=root/'argv.json'
            fake=bindir/'python3';fake.write_text('#!'+sys.executable+'\nimport json,os,sys\nfrom pathlib import Path\nPath(os.environ["CAPTURE"]).write_text(json.dumps(sys.argv[1:]))\n');fake.chmod(0o755)
            for arch in ('amd64','arm64'):
                for negative in ('','OPTIONAL-FIXTURE'):
                    for supplied in (False,True):
                        environment={**os.environ,'PATH':str(bindir)+os.pathsep+os.environ['PATH'],'CAPTURE':str(capture),
                            'VERSION':'v6.13.0-release','PRODUCER_REF_AP':'producer-fixture','OFFLINE_SET_REF_AP':'offline-fixture',
                            'ACCEPTANCE_INPUTS_REF_AP':'','NEGATIVE_INPUTS_REF_AP':negative,'NATIVE_ARCH':arch,'RUNNER_TEMP':str(root),
                            'BASELINE_SOURCEBUILD_AMD64_REF_AP':refs['amd64']if supplied else'',
                            'BASELINE_SOURCEBUILD_ARM64_REF_AP':refs['arm64']if supplied else''}
                        result=subprocess.run(['bash','-e','-c',step['run']],env=environment,cwd=root,capture_output=True,text=True)
                        self.assertEqual(result.returncode,0,result.stderr);argv=json.loads(capture.read_bytes())
                        self.assertEqual(argv[:2],['hack/upgrade-validation/release_acceptance.py','run'])
                        self.assertEqual(dict(zip(argv[2::2],argv[3::2])),{
                            '--version':'v6.13.0-release','--producer-ref-ap':'producer-fixture','--offline-set-ref-ap':'offline-fixture',
                            '--acceptance-inputs-ref-ap':'','--negative-inputs-ref-ap':negative,
                            '--baseline-sourcebuild-ref-ap':refs[arch]if supplied else'',
                            '--architecture':arch,'--output':str(root/'release-acceptance')})
            capture.unlink();environment['NATIVE_ARCH']='other'
            rejected=subprocess.run(['bash','-e','-c',step['run']],env=environment,cwd=root,capture_output=True,text=True)
            self.assertNotEqual(rejected.returncode,0);self.assertFalse(capture.exists())

    def test_baseline_refs_are_paired_original_wire_values_before_base_cache_and_runtime(self):
        guard=self.step('Validate paired baseline sourcebuild references');refs=self.baseline_refs()
        self.assertLess(self.steps.index(guard),self.steps.index(self.step('Validate fixed tool lock')))
        self.assertLess(self.steps.index(guard),self.steps.index(self.step('Cache only the reviewed native base')))
        self.assertLess(self.steps.index(guard),self.steps.index(self.step('Execute the exact candidate')))
        def check(amd64,arm64):
            return subprocess.run([sys.executable,'-B','-c',self.python(guard)],cwd=self.source,
                env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','BASELINE_SOURCEBUILD_AMD64_REF_AP':amd64,
                     'BASELINE_SOURCEBUILD_ARM64_REF_AP':arm64},capture_output=True,text=True)
        for values in (('',''),(refs['amd64'],refs['arm64'])):
            result=check(*values);self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout,'')  # No ready/passed observation is manufactured.
        for amd64,arm64 in ((refs['amd64'],''),('',refs['arm64']),('bad',refs['arm64']),
            ('APGZ:A',refs['arm64']),('APGZ:AA',refs['arm64']),(refs['amd64'],'APGZ:AA')):
            with self.subTest(amd64_present=bool(amd64),arm64_present=bool(arm64)):
                result=check(amd64,arm64);self.assertNotEqual(result.returncode,0)
                self.assertNotIn(refs['amd64'],result.stdout+result.stderr)

    def test_source_and_lock_are_checked_before_public_install_base_cache_or_runtime(self):
        guard=self.step('Validate fixed tool lock');deps=self.step('Prepare locked public dependencies')
        cache=self.step('Cache only the reviewed native base');run=self.step('Execute the exact candidate')
        self.assertLess(self.steps.index(guard),self.steps.index(deps));self.assertLess(self.steps.index(deps),self.steps.index(cache))
        self.assertLess(self.steps.index(cache),self.steps.index(run))
        for arch in ('amd64','arm64'):
            with tempfile.TemporaryDirectory()as directory:
                driver,environment=self.fixture(directory,arch)
                self.execute(guard,'isolated_container',driver,environment)
                driver.validate_source.assert_called_once_with(driver.SOURCE,environment['GITHUB_SHA'])
                driver.validate_outer.assert_called_once()
                self.assertEqual(driver.regular.call_args.kwargs['limit'],4*1024**2)
                driver.validate_tool_lock.assert_called_once_with(json.loads(Path(environment['ACCEPTANCE_CONTAINER_TOOL_LOCK']).read_bytes()),environment['ACCEPTANCE_CONTAINER_BASE_IMAGE'],arch)
                driver.docker.assert_not_called();driver.local_endpoint.assert_not_called()

    def test_wrong_hash_base_or_lock_path_is_rejected_before_any_cache_access(self):
        source=self.step('Validate fixed tool lock');cache=self.step('Cache only the reviewed native base')
        for phase in (source,cache):
            for failure in ('hash','base','missing-var'):
                with self.subTest(phase=phase['name'],failure=failure),tempfile.TemporaryDirectory()as directory:
                    driver,environment=self.fixture(directory)
                    if failure=='hash':environment['ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256']='f'*64
                    elif failure=='missing-var':del environment['ACCEPTANCE_CONTAINER_BASE_IMAGE']
                    else:
                        environment['ACCEPTANCE_CONTAINER_BASE_IMAGE']='docker.io/library/ubuntu:latest'
                        # Real fixed driver validates the lock when available;
                        # otherwise emulate its rejection at the same boundary.
                        if driver.validate_tool_lock.side_effect is None:
                            driver.validate_tool_lock.side_effect=ValueError('base rejected by isolated driver')
                    with self.assertRaises((ValueError,KeyError)):self.execute(phase,'isolated_container',driver,environment)
                    driver.docker.assert_not_called();driver.local_endpoint.assert_not_called()
                    if failure=='hash':driver.validate_tool_lock.assert_not_called()
        with tempfile.TemporaryDirectory()as directory:
            driver,environment=self.fixture(directory);other=Path(directory).resolve()/'untracked-lock.json'
            other.write_bytes(Path(environment['ACCEPTANCE_CONTAINER_TOOL_LOCK']).read_bytes())
            environment['ACCEPTANCE_CONTAINER_TOOL_LOCK']=str(other)
            with self.assertRaises(ValueError):self.execute(source,'isolated_container',driver,environment)
            driver.validate_tool_lock.assert_not_called();driver.docker.assert_not_called()

    def test_precache_uses_only_native_pinned_pull_after_validation_and_an_empty_auth_profile(self):
        for arch in ('amd64','arm64'):
            with tempfile.TemporaryDirectory()as directory:
                driver,environment=self.fixture(directory,arch);environment['DOCKER_CONFIG']='untrusted-outer-profile'
                self.execute(self.step('Cache only the reviewed native base'),'isolated_container',driver,environment)
                self.assertEqual([call.args[1]for call in driver.docker.call_args_list],[
                    ['info','--format','{{json .}}'],['pull','--platform','linux/'+arch,environment['ACCEPTANCE_CONTAINER_BASE_IMAGE']],
                    ['image','inspect',environment['ACCEPTANCE_CONTAINER_BASE_IMAGE']]])
                self.assertEqual(driver.docker.call_args_list[1].kwargs,{'timeout':1800})
                driver.validate_tool_lock.assert_called_once();self.assertEqual(driver.validate_server.call_count,2)
                for call in driver.docker.call_args_list:
                    self.assertEqual(call.args[0]['work'],str(Path(environment['RUNNER_TEMP'])/'acceptance-base-cache'))

    def test_private_outer_prepare_token_never_enters_public_pnpm_or_workflow_mounts(self):
        run=self.step('Execute the exact candidate');secret='${{ secrets.E2E_READ_TOKEN }}'
        self.assertEqual(run['env']['E2E_READ_TOKEN'],secret)
        self.assertNotIn(secret,str(self.workflow.get('env',{})))
        for job in self.jobs.values():
            self.assertNotIn(secret,str(job.get('env',{})))
            for step in job['steps']:
                if step is not run:self.assertNotIn(secret,str(step))
                for forbidden in ('docker run','--mount','--volume','--network=host','nsenter '):
                    self.assertNotIn(forbidden,step.get('run',''))
                if 'c.docker(' in step.get('run',''):
                    calls=[node for node in ast.walk(ast.parse(self.python(step)))if isinstance(node,ast.Call)
                        and isinstance(node.func,ast.Attribute)and node.func.attr=='docker']
                    self.assertCountEqual([ast.literal_eval(call.args[1].elts[0])for call in calls],['info','pull','image'])
        node=next(row for row in self.steps if row.get('uses','').startswith('actions/setup-node@'))
        self.assertEqual(node['with']['node-version'],'22.22.1')
        pnpm=next(row for row in self.steps if row.get('uses','').startswith('pnpm/action-setup@'))
        self.assertEqual(pnpm['with']['package_json_file'],'hack/upgrade-validation/package.json');self.assertIs(pnpm['with']['run_install'],False)
        public=self.step('Prepare locked public dependencies')
        environment={'PATH':'/fixture/bin','HOME':'/fixture/public-home','RUNNER_TEMP':'/fixture/tmp','PNPM_HOME':'/fixture/pnpm',
            'GITHUB_TOKEN':'$GITHUB_TOKEN','E2E_READ_TOKEN':'$E2E_READ_TOKEN','HTTPS_PROXY':'$OUTER_PROXY','GIT_CONFIG_COUNT':'1',
            'NPM_CONFIG_USERCONFIG':'/fixture/credential-config'}
        with patch.dict(os.environ,environment,clear=True),patch.object(subprocess,'run')as command:
            exec(compile(self.python(public),'<public-pnpm-contract>','exec'),{'__name__':'workflow_contract'})
        self.assertEqual(command.call_args.args[0],['pnpm','--dir','hack/upgrade-validation','install','--frozen-lockfile','--ignore-scripts'])
        forwarded=command.call_args.kwargs['env']
        for name in ('GITHUB_TOKEN','E2E_READ_TOKEN','HTTPS_PROXY','GIT_CONFIG_COUNT'):self.assertNotIn(name,forwarded)
        self.assertEqual(forwarded['NPM_CONFIG_USERCONFIG'],os.devnull);self.assertEqual(forwarded['NPM_CONFIG_GLOBALCONFIG'],os.devnull)
        self.assertEqual(forwarded['GIT_CONFIG_GLOBAL'],os.devnull);self.assertTrue(command.call_args.kwargs['check'])

    def test_artifact_lifecycle_seals_original_evidence_before_children_and_aggregate_refs(self):
        run=self.step('Execute the exact candidate');evidence=next(row for row in self.steps if row.get('id')=='evidence')
        seal=self.step('Seal the child');child=next(row for row in self.steps if row.get('with',{}).get('path','').endswith('sealed/child.json'))
        self.assertEqual([self.steps.index(step)for step in (run,evidence,seal,child)],sorted(self.steps.index(step)for step in (run,evidence,seal,child)))
        self.assertEqual(seal['env']['ARTIFACT_ID'],'${{ steps.evidence.outputs.artifact-id }}')
        self.assertEqual(seal['env']['ARTIFACT_NAME'],evidence['with']['name'])
        self.assertIn('acceptance_receipt.py seal',seal['run']);self.assertIn('release-acceptance-sealed/child.json',seal['run'])
        self.assertEqual(set(evidence['with']['path'].splitlines()),{'${{ runner.temp }}/release-acceptance/child-draft.json','${{ runner.temp }}/release-acceptance/package-set.json','${{ runner.temp }}/release-acceptance/evidence/**/*.json'})
        aggregate=self.jobs['release-acceptance'];self.assertEqual(aggregate['needs'],'acceptance')
        downloads=[row['with']for row in aggregate['steps']if row.get('uses','').startswith('actions/download-artifact@')]
        self.assertEqual([row['name']for row in downloads],['release-acceptance-amd64-${{ github.run_id }}.${{ github.run_attempt }}','release-acceptance-arm64-${{ github.run_id }}.${{ github.run_attempt }}'])
        bind=self.step('Bind original successful','release-acceptance');assemble=self.step('Aggregate both','release-acceptance')
        upload=next(row for row in aggregate['steps']if row.get('id')=='aggregate');ref=self.step('Emit original aggregate','release-acceptance')
        positions=[aggregate['steps'].index(step)for step in (bind,assemble,upload,ref)];self.assertEqual(positions,sorted(positions))
        self.assertIn('--parts "$RUNNER_TEMP/acceptance-parts/parts.json"',assemble['run'])
        self.assertEqual(upload['with']['path'],'${{ runner.temp }}/acceptance-aggregate/aggregate.json')
        self.assertEqual(ref['env']['ARTIFACT_ID'],'${{ steps.aggregate.outputs.artifact-id }}')
        self.assertEqual(ref['env']['ARTIFACT_NAME'],upload['with']['name'])
        self.assertIn('--file aggregate.json',ref['run']);self.assertIn('--output-ref "$RUNNER_TEMP/acceptance-aggregate-ref.json"',ref['run'])
        self.assertEqual(aggregate['outputs']['acceptance_ref_ap'],'${{ steps.aggregate-ref.outputs.acceptance_ref_ap }}')
        for job in self.jobs.values():
            for step in job['steps']:
                if step.get('uses','').startswith('actions/upload-artifact@'):
                    path=step['with']['path'];self.assertNotIn('session',path);self.assertNotIn('private',path)
                    self.assertNotIn('${{ runner.temp }}/**',path)

    def test_aggregate_binding_uses_unique_live_child_ids_and_rejects_missing_or_duplicate_architecture(self):
        step=self.step('Bind original successful','release-acceptance')
        for failure in (None,'missing','duplicate','expired'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                root=Path(directory).resolve();parts=root/'acceptance-parts';identity={'run_id':100,'attempt':2}
                rows=[{'id':1,'name':'release-acceptance-amd64-100.2','expired':False},
                      {'id':2,'name':'release-acceptance-arm64-100.2','expired':False}]
                if failure=='missing':rows.pop()
                if failure=='duplicate':rows.append(dict(rows[0],id=3))
                if failure=='expired':rows[1]['expired']=True
                for arch in ('amd64','arm64'):
                    (parts/arch).mkdir(parents=True);(parts/arch/'child.json').write_text(json.dumps({'architecture':arch}))
                reader=SimpleNamespace(api=Mock(return_value={'artifacts':rows}));receipt=ModuleType('acceptance_receipt')
                receipt.offline_inputs=SimpleNamespace(Resolver=Mock(return_value=reader));receipt.identity=Mock(return_value=identity)
                receipt.c=SimpleNamespace(require=require)
                def bound(path,id,name,filename,environment,resolver):
                    body=(path/filename).read_bytes();self.assertIs(resolver,reader)
                    return {'kind':'github_artifact','artifact_id':id,'name':name,'file':filename,'sha256':hashlib.sha256(body).hexdigest()}
                receipt.bind=Mock(side_effect=bound)
                if failure:
                    with self.assertRaises(ValueError):self.execute(step,'acceptance_receipt',receipt,{'RUNNER_TEMP':str(root)})
                    self.assertFalse((parts/'parts.json').exists())
                else:
                    self.execute(step,'acceptance_receipt',receipt,{'RUNNER_TEMP':str(root)})
                    actual=json.loads((parts/'parts.json').read_bytes());self.assertEqual(set(actual),{'amd64','arm64'})
                    self.assertEqual({row['artifact_id']for row in actual.values()},{1,2})
                    self.assertTrue(all(row['file']=='child.json'for row in actual.values()))
                    self.assertEqual(receipt.bind.call_count,2)


if __name__=='__main__':unittest.main()

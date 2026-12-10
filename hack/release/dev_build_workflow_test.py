"""Exercise the dev producer wiring without registry, dispatch or cluster access."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT=Path(__file__).resolve().parents[2]
LEGACY={'branch','build-who','dev-tag','ui-branch','ui-image-tag','run-unit-test'}
STRICT={'rainbond-ref','request-id','manifest-sha256','lock-sha256'}
NATIVE={'rainbond-region':'api','rainbond-operator':'operator','rainbond-ui':'ui','rainbond-allinone':'console'}


# capability_id: rainbond.release.dev-producer-workflow
class DevBuildWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load((ROOT/'.github/workflows/dev-build.yml').read_text())
        self.jobs=self.workflow['jobs']

    def step(self,job,id):
        return next(row for row in self.jobs[job]['steps']if row.get('id')==id)

    def environment(self):
        return {**os.environ,'INPUT_BUILD_WHO':'region','INPUT_BRANCH':'1'*40,'INPUT_RAINBOND_REF':'1'*40,
            'INPUT_DEV_TAG':'dev-fixture','INPUT_UI_BRANCH':'','INPUT_UI_IMAGE_TAG':'v6.8.1-release-amd64',
            'INPUT_UNIT_TEST':'true','INPUT_REQUEST_ID':'a'*64,'INPUT_MANIFEST_SHA256':'b'*64,
            'INPUT_LOCK_SHA256':'c'*64,'GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'2',
            'GITHUB_SHA':'4'*40,'GITHUB_WORKFLOW_SHA':'4'*40}

    def workspace(self,root):
        root=Path(root);control=root/'.dev-control/hack/release';control.mkdir(parents=True)
        shutil.copyfile(ROOT/'hack/release/dev_build_proof.py',control/'dev_build_proof.py')
        bindir=root/'bin';bindir.mkdir()
        gh=bindir/'gh'
        gh.write_text('#!'+sys.executable+'\nimport json,os,sys\n'
            'if os.environ.get("DEV_FIXTURE_MISSING_REF"):sys.exit(1)\n'
            'path=sys.argv[-1]\n'
            'if "/commits/" in path: print(json.dumps({"sha":os.environ.get("DEV_FIXTURE_RETURNED_SHA",path.rsplit("/",1)[-1])}))\n'
            'else:\n'
            ' import base64\n'
            ' data=json.loads(os.environ["DEV_FIXTURE_SOURCE_FILES"])[path.split("/contents/",1)[1].split("?",1)[0]].encode()\n'
            ' print(json.dumps({"type":"file","encoding":"base64","size":len(data),"content":base64.b64encode(data).decode()}))\n')
        gh.chmod(0o755)
        return {**self.environment(),'PATH':str(bindir)+os.pathsep+os.environ['PATH'],
            'RUNNER_TEMP':str(root/'tmp'),'GITHUB_OUTPUT':str(root/'outputs')}

    def run_shell(self,step,environment,root):
        return subprocess.run(['bash','-e','-c',step['run']],cwd=root,env=environment,capture_output=True,text=True)

    def test_dispatch_preserves_manual_inputs_and_accepts_real_consumer_payloads(self):
        inputs=self.workflow.get('on',self.workflow.get(True))['workflow_dispatch']['inputs']
        self.assertEqual(set(inputs),LEGACY|STRICT)
        for key in STRICT:
            self.assertFalse(inputs[key].get('required',False))
            self.assertEqual(inputs[key]['default'],'')
        for who in ('region','console'):
            payload={'branch':'1'*40,'build-who':who,'dev-tag':'dev-fixture','run-unit-test':'true',
                'rainbond-ref':'1'*40,'request-id':'a'*64,'manifest-sha256':'b'*64,'lock-sha256':'c'*64}
            if who=='console':payload['ui-branch']='3'*40
            self.assertLessEqual(set(payload),set(inputs))
        self.assertEqual(self.workflow['permissions'],{'contents':'read','actions':'read'})

    def test_mode_always_runs_and_manual_mode_only_validates_safe_inputs(self):
        self.assertNotIn('if',self.jobs['resolve'])
        mode=self.step('resolve','mode');self.assertEqual(mode['shell'],'python3 {0}')
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);environment=self.workspace(root)
            for field in ('INPUT_RAINBOND_REF','INPUT_REQUEST_ID','INPUT_MANIFEST_SHA256','INPUT_LOCK_SHA256'):environment[field]=''
            environment['INPUT_BRANCH']='feature/not-present';environment['INPUT_BUILD_WHO']='all'
            outcome=subprocess.run([sys.executable,'-c',mode['run']],cwd=root,env=environment,capture_output=True,text=True)
            self.assertEqual(outcome.returncode,0,outcome.stderr)
            self.assertIn('strict=false',(root/'outputs').read_text())
            self.assertFalse((root/'tmp/cnb-refs/refs.json').exists())
            for field in ('INPUT_REQUEST_ID','INPUT_MANIFEST_SHA256','INPUT_LOCK_SHA256'):
                result=subprocess.run([sys.executable,'-c',mode['run']],cwd=root,
                    env={**environment,field:'a'*64},capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertTrue((root/'outputs').read_text().endswith('strict=true\n'))
            for field,value in [('INPUT_DEV_TAG','v6.13.0-release'),('INPUT_BUILD_WHO','unknown'),('INPUT_UI_IMAGE_TAG','bad\nimage')]:
                rejected=subprocess.run([sys.executable,'-c',mode['run']],cwd=root,
                    env={**environment,field:value},capture_output=True,text=True)
                self.assertNotEqual(rejected.returncode,0)
            environment['INPUT_BRANCH']='bad;$(touch unsafe)'
            outcome=subprocess.run([sys.executable,'-c',mode['run']],cwd=root,env=environment,capture_output=True,text=True)
            self.assertNotEqual(outcome.returncode,0)
            self.assertFalse((root/'unsafe').exists())

    def test_strict_step_resolves_exact_commits_and_rejects_partial_or_missing_sources(self):
        step=self.step('resolve','resolve');self.assertIn("steps.mode.outputs.strict == 'true'",step['if'])
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);environment=self.workspace(root)
            result=self.run_shell(step,environment,root)
            self.assertEqual(result.returncode,0,result.stderr)
            refs=json.loads((root/'tmp/cnb-refs/refs.json').read_bytes());self.assertTrue(refs['strict'])
            self.assertEqual(refs['rainbond'],'1'*40)
            console=self.run_shell(step,{**environment,'INPUT_BUILD_WHO':'console','INPUT_BRANCH':'2'*40,'INPUT_UI_BRANCH':'3'*40},root)
            self.assertEqual(console.returncode,0,console.stderr)
            refs=json.loads((root/'tmp/cnb-refs/refs.json').read_bytes())
            self.assertEqual((refs['rainbond'],refs['console'],refs['ui']),('1'*40,'2'*40,'3'*40))
            for changes in ({'INPUT_LOCK_SHA256':''},{'INPUT_REQUEST_ID':''},{'INPUT_MANIFEST_SHA256':''},
                            {'INPUT_RAINBOND_REF':''},{'INPUT_BRANCH':'main'},
                            {'DEV_FIXTURE_MISSING_REF':'1'},{'DEV_FIXTURE_RETURNED_SHA':'9'*40},
                            {'INPUT_BUILD_WHO':'console','INPUT_UI_BRANCH':''}):
                with self.subTest(changes=changes):
                    rejected=self.run_shell(step,{**environment,**changes},root)
                    self.assertNotEqual(rejected.returncode,0)

    def test_each_new_context_field_enters_strict_mode_and_partial_requests_cannot_build(self):
        mode = self.step('resolve', 'mode')
        resolve = self.step('resolve', 'resolve')
        fields = {'INPUT_RAINBOND_REF': '1' * 40, 'INPUT_REQUEST_ID': 'a' * 64,
                  'INPUT_MANIFEST_SHA256': 'b' * 64, 'INPUT_LOCK_SHA256': 'c' * 64}
        for name, value in fields.items():
            with self.subTest(single_field=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); environment = self.workspace(root)
                for field in fields:
                    environment[field] = ''
                environment[name] = value
                classified = subprocess.run([sys.executable, '-c', mode['run']], cwd=root,
                    env=environment, capture_output=True, text=True)
                self.assertEqual(classified.returncode, 0, classified.stderr)
                self.assertTrue((root / 'outputs').read_text().endswith('strict=true\n'))
                rejected = self.run_shell(resolve, environment, root)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertFalse((root / 'tmp/cnb-refs/refs.json').exists())

    def test_manual_jobs_retain_missing_branch_fallback_and_never_record_strict_parts(self):
        for job in ['rainbond-unit-test',*NATIVE]:
            self.assertIn('resolve',self.jobs[job]['needs'])
            step=self.step(job,'ref');self.assertIn("needs.resolve.outputs.strict != 'true'",step['if'])
            self.assertNotIn('${{',step['run'])
            with tempfile.TemporaryDirectory()as directory:
                root=Path(directory);bindir=root/'bin';bindir.mkdir();git=bindir/'git'
                git.write_text('#!/bin/sh\nexit "${DEV_FIXTURE_GIT_STATUS:-1}"\n');git.chmod(0o755)
                environment={**self.environment(),'INPUT_BRANCH':'feature/manual','INPUT_UI_BRANCH':'feature/ui',
                    'PATH':str(bindir)+os.pathsep+os.environ['PATH'],'GITHUB_OUTPUT':str(root/'outputs')}
                result=self.run_shell(step,environment,root);self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn('ref=main',(root/'outputs').read_text())
                (root/'outputs').write_text('')
                result=self.run_shell(step,{**environment,'DEV_FIXTURE_GIT_STATUS':'0'},root)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn('ref='+('feature/ui'if job=='rainbond-ui'else'feature/manual'),(root/'outputs').read_text())
        for job in NATIVE:
            for row in self.jobs[job]['steps']:
                if row.get('id')in('metadata','proof')or row.get('with',{}).get('name','').startswith('dev-build-proof-'):
                    self.assertIn("needs.resolve.outputs.strict == 'true'",row['if'])
        self.assertIn("needs.resolve.outputs.strict == 'true'",self.jobs['provenance']['if'])

    def test_builds_record_actual_digests_and_preserve_native_platform_and_args(self):
        self.assertEqual(self.jobs['rainbond-region']['strategy']['matrix']['component'],['api','chaos','worker','init-probe','mq'])
        for job in NATIVE:
            steps=self.jobs[job]['steps'];build=self.step(job,'build');metadata=self.step(job,'metadata');record=self.step(job,'proof')
            self.assertEqual(build['with']['platforms'],'linux/amd64')
            self.assertEqual(build['with']['context'],'source')
            self.assertIn('steps.metadata.outputs.dockerfile',build['with']['file'])
            self.assertIn('steps.metadata.outputs.labels',build['with']['labels'])
            self.assertEqual(record['env']['OUTPUT_IMAGE_DIGEST'],'${{ steps.build.outputs.digest }}')
            self.assertIn('dev_build_proof.py record',record['run'])
            self.assertLess(steps.index(metadata),steps.index(build));self.assertLess(steps.index(build),steps.index(record))
            self.assertEqual(self.jobs[job]['environment'],'release-v6')
            for row in steps:
                if row.get('uses','').startswith('actions/checkout@'):self.assertIs(row['with']['persist-credentials'],False)
        self.assertIn('PYTHON_BASE=ghcr.io/goodrain/python:3.11-bookworm',self.step('rainbond-allinone','build')['with']['build-args'])
        setup=next(row for row in self.jobs['rainbond-unit-test']['steps']if row.get('uses','').startswith('actions/setup-go@'))
        self.assertEqual(setup['with']['go-version-file'],'source/go.mod')

    def test_console_consumes_actual_ui_proof_and_digest_pins_its_recipe(self):
        from dev_build_proof_test import ExactDevBuildTests
        environment,refs,data=ExactDevBuildTests().fixture()
        step=self.step('rainbond-allinone','metadata')
        condition=self.jobs['rainbond-allinone']['if']
        self.assertIn("needs.rainbond-unit-test.result == 'success'",condition)
        self.assertIn("needs.rainbond-ui.result == 'success'",condition)
        self.assertIn("needs.rainbond-ui.result == 'skipped'",condition)
        self.assertIn("inputs.ui-branch == ''",condition)
        self.assertIn('rainbond-ui',self.jobs['rainbond-allinone']['needs'])
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);runtime=self.workspace(root)
            runtime.update(environment,COMPONENT='console',GITHUB_WORKFLOW_SHA=environment['GITHUB_SHA'],
                DEV_FIXTURE_SOURCE_FILES=json.dumps({name:raw.decode()for name,raw in data.items()}))
            refs_path=root/'tmp/cnb-refs';refs_path.mkdir(parents=True);(refs_path/'refs.json').write_text(json.dumps(refs))
            source=root/'source';(source/'console/utils').mkdir(parents=True)
            (source/'console/utils/cnb_build.py').write_bytes(data['console/utils/cnb_build.py'])
            (source/'Dockerfile').write_text('FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui\n')
            git=root/'bin/git';git.write_text('#!/bin/sh\nprintf "%s\\n" "'+refs['console']+'"\n');git.chmod(0o755)
            ui={'component':'ui','request_id':environment['INPUT_REQUEST_ID'],'workflow_source':environment['GITHUB_SHA'],
                'run_id':environment['GITHUB_RUN_ID'],'run_attempt':2,'sources':{'ui':refs['ui']},'digest':'sha256:'+'e'*64}
            parts=root/'tmp/cnb-ui-proof';parts.mkdir();(parts/'dev-build-ui-DB.json').write_text(json.dumps(ui))
            result=self.run_shell(step,runtime,root);self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('FROM docker.io/rainbond/rainbond-ui@sha256:'+'e'*64,(source/'.cnb-dev-Dockerfile').read_text())
            metadata=json.loads((root/'tmp/cnb-metadata.json').read_bytes())
            self.assertEqual(metadata['sources'],{'console':refs['console'],'ui':refs['ui']})
            self.assertEqual(metadata['labels']['io.rainbond.ui.digest'],ui['digest'])
            record=self.step('rainbond-allinone','proof')
            runtime['OUTPUT_IMAGE_DIGEST']='sha256:'+'f'*64
            result=self.run_shell(record,runtime,root);self.assertEqual(result.returncode,0,result.stderr)
            actual=next((root/'tmp/cnb-parts').glob('dev-build-console-*.json'))
            self.assertEqual(json.loads(actual.read_bytes())['digest'],runtime['OUTPUT_IMAGE_DIGEST'])
            ui_root=root/'source-ui';ui_root.mkdir();(ui_root/'Dockerfile').write_text('FROM scratch\n')
            git.write_text('#!/bin/sh\ncase "$2" in *-ui) printf "%s\\n" "'+refs['ui']+'";; *) printf "%s\\n" "'+refs['console']+'";; esac\n')
            ui_metadata=root/'tmp/ui-metadata.json'
            command=['bash','-e','-c','python3 .dev-control/hack/release/dev_build_proof.py metadata --refs "$RUNNER_TEMP/cnb-refs/refs.json" --root source-ui --component ui --output "$RUNNER_TEMP/ui-metadata.json"']
            result=subprocess.run(command,cwd=root,env=runtime,capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            (root/'tmp/cnb-metadata.json').write_bytes(ui_metadata.read_bytes())
            result=self.run_shell(self.step('rainbond-ui','proof'),{**runtime,'COMPONENT':'ui','OUTPUT_IMAGE_DIGEST':ui['digest']},root)
            self.assertEqual(result.returncode,0,result.stderr)
            aggregate=next(row for row in self.jobs['provenance']['steps']if 'dev_build_proof.py combine'in row.get('run',''))
            result=self.run_shell(aggregate,runtime,root);self.assertEqual(result.returncode,0,result.stderr)
            provenance=json.loads((root/'tmp/cnb-provenance/dev-build-provenance.json').read_bytes())
            self.assertEqual(set(provenance['components']),{'console','ui'})
            self.assertEqual(provenance['components']['console']['digest'],'sha256:'+'f'*64)
            self.assertEqual(provenance['workflow_source'],runtime['GITHUB_WORKFLOW_SHA'])
            rejected=self.run_shell(self.step('rainbond-ui','proof'),{**runtime,'COMPONENT':'ui','OUTPUT_IMAGE_DIGEST':''},root)
            self.assertNotEqual(rejected.returncode,0)
            next((root/'tmp/cnb-parts').glob('dev-build-ui-*.json')).unlink()
            self.assertNotEqual(self.run_shell(aggregate,runtime,root).returncode,0)

    def test_aggregate_requires_selected_jobs_and_original_parts_and_uploads_consumer_filename(self):
        job=self.jobs['provenance']
        self.assertEqual(set(job['needs']),{'resolve','rainbond-unit-test',*NATIVE})
        self.assertIn('always()',job['if']);self.assertIn("needs.resolve.result == 'success'",job['if'])
        self.assertIn("needs.rainbond-unit-test.result == 'success'",job['if'])
        self.assertIn("!contains(needs.*.result, 'failure')",job['if'])
        self.assertIn("!contains(needs.*.result, 'cancelled')",job['if'])
        combine=next(row for row in job['steps']if 'dev_build_proof.py combine'in row.get('run',''))
        self.assertIn('--parts "$RUNNER_TEMP/cnb-parts"',combine['run'])
        artifact=job['steps'][-1]['with']
        self.assertEqual(artifact['name'],'dev-build-provenance-${{ github.run_attempt }}')
        self.assertTrue(artifact['path'].endswith('/dev-build-provenance.json'))
        self.assertEqual(artifact['if-no-files-found'],'error')


if __name__=='__main__':unittest.main()

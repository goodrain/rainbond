"""Static blueprint source tests; no signer, container or network is used."""
import copy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import bootstrap_blueprint_producer as producer
from dev_build_proof import canonical, sha
from offline_per_run_test import Store
from release_test import _producer

ROOT=Path(__file__).resolve().parents[2]
OWNER_ENV='BOOTSTRAP_BLUEPRINT_OWNER_SOURCE_DIR'


def actual_owner(source):
    directory=source/'hack/offline-acceptance-assets'
    # Use the production private loader with this fixture's actual sibling
    # closure. Cached modules from other test classes must not supply imports.
    with patch.dict(sys.modules),patch.object(sys,'path',sys.path.copy()):
        for name in('assets','artifact_metadata'):sys.modules.pop(name,None)
        module=producer.canonical_owner(source)
        for name in('assets','artifact_metadata'):
            imported=Path(sys.modules[name].__file__).resolve()
            if imported!=(directory/(name+'.py')).resolve():
                raise AssertionError('canonical owner imported another candidate sibling')
    return module


# capability_id: rainbond.release.reviewed-bootstrap-blueprint-producer
class BootstrapBlueprintProducerTests(unittest.TestCase):
    def fixture(self,directory,*,policy=None):
        root=Path(directory);source=root/'candidate';source.mkdir()
        owner=Path(os.environ.get(OWNER_ENV,ROOT/'hack/offline-acceptance-assets'))
        for name in ('assets.py','bootstrap_blueprint.py','artifact_metadata.py'):
            target=source/'hack/offline-acceptance-assets'/name;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(owner/name,target)
        target=source/'hack/release/release.py';target.parent.mkdir(parents=True);shutil.copyfile(ROOT/'hack/release/release.py',target)
        value=policy or {'namespace':'rbd-system','release':'rainbond',
            'pvc':{'name':'offline-assets','access_modes':['ReadWriteOnce'],'storage_gi':32,
                   'storage_class':'','storage_class_policy':'existing-default'},
            'image_selection':{'operator':'primary','components':'upgrade-feed','runner':'candidate-api-primary'},
            'trust':{'config_map':'rbd-offline-trust'}}
        relative='hack/upgrade-validation/bootstrap-policy.json';path=source/relative;path.parent.mkdir(parents=True)
        path.write_bytes(canonical(value)+b'\n')
        env={key:os.environ[key]for key in ('PATH','LANG','LC_ALL','TMPDIR')if key in os.environ}
        env.update(GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GIT_TERMINAL_PROMPT='0')
        def git(*args):return subprocess.check_output(['git','-C',str(source),*args],env=env,stderr=subprocess.DEVNULL).decode().strip()
        git('init','-q');git('add','.')
        git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','-c','commit.gpgsign=false','commit','-q','-m','fixture')
        source_sha=git('rev-parse','HEAD')
        proof=_producer();proof.update(cnb_manifest_sha256='b'*64,lock_sha256='c'*64)
        proof['producer'].update(source_sha=source_sha)
        proof['source_origins']['rainbond']['commit']=source_sha
        for role,row in proof['images'].items():
            if role not in ('rainbond','rainbond-ui','rainbond-operator'):row['source_commit']=source_sha
        reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':'500','run_attempt':1,
            'workflow_source':source_sha,'version':proof['tag'],'file_sha256':sha(canonical(proof))}
        files={'install.sh':b'original installer','chart.patch':b'', 'rainbond-6.13.0.tgz':b'original reviewed chart bytes',
               'upgrade-versions.json':canonical([producer.entrypoints.release.upgrade_entry(proof['tag'],'2026-12-10',proof)])+b'\n'}
        manifest=producer.entrypoints.manifest(reference,proof,files,'e'*64,'2026-12-10T00:00:00Z')
        raw_manifest=canonical(manifest)
        expected={'version':proof['tag'],'candidate_producer':proof['producer'],'producer_file_sha256':reference['file_sha256'],
            'source_commits':{name:row['commit']for name,row in proof['source_origins'].items()},
            'cnb_manifest_sha256':proof['cnb_manifest_sha256'],'lock_sha256':proof['lock_sha256'],
            'registry_refs':copy.deepcopy(proof['registry_refs']),'entrypoints_sha256':sha(raw_manifest)}
        store=Store(root/'api');store.run(500,head=source_sha)
        refs=store.add('release-entrypoints-500.1',{**files,'entrypoints.json':raw_manifest},run=500)
        signing={'repository':'goodrain/rainbond','run_id':700,'attempt':1,'source_sha':source_sha,'workflow_path':producer.CALLER}
        store.run(700,head=source_sha,path=producer.CALLER,status='in_progress',conclusion=None,jobs=[{
            'id':701,'name':producer.JOB,'run_id':700,'run_attempt':1,'head_sha':source_sha,
            'status':'in_progress','conclusion':None,'runner_name':'fixture-native'}])
        environment={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_SHA':source_sha,'GITHUB_WORKFLOW_SHA':source_sha,
            'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch',
            'GITHUB_WORKFLOW_REF':'goodrain/rainbond/'+producer.CALLER+'@refs/heads/main','GITHUB_JOB':producer.JOB,
            'GITHUB_RUN_ID':'700','GITHUB_RUN_ATTEMPT':'1','RUNNER_NAME':'fixture-native',
            'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256':'d'*64,'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS':producer.CALLER}
        def loader(encoded,reader):
            self.assertEqual(encoded,'original-producer');self.assertIs(reader,store.reader)
            return reference,proof,expected
        return {'root':root,'source':source,'policy_path':relative,'policy_sha':sha(path.read_bytes()),'policy':value,
            'proof':proof,'reference':reference,'expected':expected,'store':store,'refs':refs,'environment':environment,
            'loader':loader,'owner':actual_owner(source),'owner_sha':sha((owner/'bootstrap_blueprint.py').read_bytes())}

    def prepare(self,f,work=None,**changes):
        options={'environment':f['environment'],'reader':f['store'].reader,'candidate_loader':f['loader'],
                 'source_root':f['source'],'owner':f['owner']};options.update(changes)
        return producer.prepare('original-producer',f['policy_path'],f['policy_sha'],work or f['root']/'blueprint',**options)

    def test_actual_canonical_creator_uses_original_artifacts_and_only_static_values(self):
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory);body=self.prepare(f)
            self.assertEqual(body['kind'],'rainbond-bootstrap-blueprint')
            self.assertEqual(body['chart_ref'],f['refs']['rainbond-6.13.0.tgz'])
            self.assertEqual(body['entrypoints_ref'],f['refs']['entrypoints.json'])
            self.assertNotIn('entrypoints_sha256',body)
            self.assertEqual(body['trust']['public_trust_sha256'],'d'*64)
            self.assertEqual(body['values']['offlineUpgrade']['runnerImage'],f['proof']['images']['rbd-api']['image'])
            self.assertEqual(body['values']['operator']['image'],f['proof']['images']['rainbond-operator']['image'])
            self.assertEqual(set(body['values']['Component']),{'rbd_api','rbd_app_ui','rbd_chaos','rbd_worker'})
            self.assertEqual(body['values']['mqRetention'],{'enabled':True})
            raw=(f['root']/'blueprint/bootstrap-blueprint.json').read_bytes()
            self.assertEqual(raw,canonical(body))
            self.assertNotIn('platform_deployed',body);self.assertNotIn('ready',body)
            self.assertNotIn('uid',json.dumps(body['values']).lower())
            self.assertEqual(len(f['owner_sha']),64)

    def test_policy_is_exact_git_raw_bytes_and_cannot_supply_images_trust_or_observations(self):
        for mutate in (lambda p:p.update(metadata={'uid':'not-an-observation'}),
                       lambda p:p['pvc'].update(uid='not-an-observation'),
                       lambda p:p['trust'].update(public_trust_sha256='e'*64),
                       lambda p:p['image_selection'].update(operator='unreviewed')):
            with self.subTest(mutate=mutate),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(directory);bad=copy.deepcopy(f['policy']);mutate(bad)
                # Build a separately tracked policy; no mutation of live source is accepted.
                other=Path(directory)/'other';other.mkdir();g=self.fixture(other,policy=bad)
                with self.assertRaises(ValueError):self.prepare(g)
                self.assertFalse((g['root']/'blueprint/bootstrap-blueprint.json').exists())
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory);(f['source']/f['policy_path']).write_bytes(b'{}')
            with self.assertRaises(ValueError):self.prepare(f)
            self.assertFalse((f['root']/'blueprint').exists())

    def test_missing_independent_context_or_real_owner_does_not_create_artifact(self):
        for field,value in (('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256',''),('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS',''),
                            ('GITHUB_REF','refs/heads/feature'),('GITHUB_EVENT_NAME','push'),('GITHUB_WORKFLOW_SHA','f'*40)):
            with self.subTest(field=field),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(directory);environment={**f['environment'],field:value}
                with self.assertRaises(ValueError):self.prepare(f,environment=environment)
                self.assertFalse((f['root']/'blueprint').exists())
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory)
            with patch.object(producer,'canonical_owner',side_effect=ValueError('canonical owner unavailable')):
                with self.assertRaises(ValueError):self.prepare(f,owner=None)
            self.assertFalse((f['root']/'blueprint').exists())

    def test_source_candidate_and_original_entrypoint_byte_changes_fail_closed(self):
        for change in ('source','candidate-source','producer-file','manifest','artifact','failed-parent','feed'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(directory)
                if change=='source':f['environment']['GITHUB_SHA']='f'*40
                elif change=='candidate-source':f['environment'].update(GITHUB_SHA='f'*40,GITHUB_WORKFLOW_SHA='f'*40)
                elif change=='producer-file':f['expected']['producer_file_sha256']='f'*64
                elif change=='manifest':f['expected']['entrypoints_sha256']='f'*64
                elif change=='artifact':f['store'].artifacts[f['refs']['entrypoints.json']['artifact_id']]['expired']=True
                elif change=='failed-parent':f['store'].runs[500,1]['conclusion']='failure'
                else:
                    f['proof']['registry_refs'][1]['reference']=f['proof']['registry_refs'][1]['reference'].rsplit('@',1)[0]+'@sha256:'+'f'*64
                with self.assertRaises(ValueError):self.prepare(f)
                self.assertFalse((f['root']/'blueprint/bootstrap-blueprint.json').exists())

    def test_after_upload_bind_proves_exact_body_same_running_job_and_original_refs(self):
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory);body=self.prepare(f);work=f['root']/'blueprint'
            name=producer.artifact_name(f['environment'])
            original=f['store'].add(name,{'bootstrap-blueprint.json':canonical(body)},run=700)['bootstrap-blueprint.json']
            row=producer.bind('original-producer',f['policy_path'],f['policy_sha'],work,original['artifact_id'],name,
                environment=f['environment'],reader=f['store'].reader,candidate_loader=f['loader'],source_root=f['source'],owner=f['owner'])
            self.assertEqual(set(row),{'blueprint_ref','producer','job_id'})
            self.assertEqual(row['blueprint_ref'],original);self.assertEqual(row['job_id'],701)
            self.assertEqual(row['producer']['workflow_path'],producer.CALLER)
            self.assertNotIn('blueprint_ref',body)
            f['store'].job_rows[700,1][0]['conclusion']='failure'
            with self.assertRaises(ValueError):producer.bind('original-producer',f['policy_path'],f['policy_sha'],work,original['artifact_id'],name,
                environment=f['environment'],reader=f['store'].reader,candidate_loader=f['loader'],source_root=f['source'],owner=f['owner'])

    def test_bind_rejects_wrong_upload_old_attempt_or_tampered_body(self):
        for change in ('upload-bytes','name','source','body'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as directory:
                f=self.fixture(directory);body=self.prepare(f);work=f['root']/'blueprint';name=producer.artifact_name(f['environment'])
                raw=canonical(body)if change!='upload-bytes'else b'{}'
                ref=f['store'].add(name,{'bootstrap-blueprint.json':raw},run=700)['bootstrap-blueprint.json']
                if change=='name':name=name.replace('.1','.2')
                if change=='source':f['store'].artifacts[ref['artifact_id']]['workflow_run']['head_sha']='f'*40
                if change=='body':
                    body['pvc']['name']='mutated';(work/'bootstrap-blueprint.json').write_bytes(canonical(body))
                with self.assertRaises(ValueError):producer.bind('original-producer',f['policy_path'],f['policy_sha'],work,ref['artifact_id'],name,
                    environment=f['environment'],reader=f['store'].reader,candidate_loader=f['loader'],source_root=f['source'],owner=f['owner'])

    def test_cli_upload_layout_and_encoded_outputs_are_the_actual_bound_reference(self):
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory);work=f['root']/'cli-blueprint';output=f['root']/'github-output'
            prepare=producer.prepare;bind=producer.bind
            options={'environment':f['environment'],'reader':f['store'].reader,'candidate_loader':f['loader'],
                     'source_root':f['source'],'owner':f['owner']}
            common=['--producer-ref-ap','original-producer','--policy-path',f['policy_path'],
                    '--policy-sha256',f['policy_sha'],'--work-dir',str(work)]
            with patch.object(producer,'prepare',side_effect=lambda *args:prepare(*args,**options)),patch('sys.stdout',new_callable=io.StringIO)as stdout:
                producer.main(['prepare',*common])
            raw=(work/producer.FILE).read_bytes();announced=json.loads(stdout.getvalue())
            self.assertEqual(announced,{'file':'bootstrap-blueprint.json','sha256':sha(raw),'size':len(raw)})
            name=producer.artifact_name(f['environment'])
            ref=f['store'].add(name,{producer.FILE:raw},run=700)[producer.FILE]
            with patch.object(producer,'bind',side_effect=lambda *args:bind(*args,**options)),patch.dict(os.environ,{'GITHUB_OUTPUT':str(output)}),patch('sys.stdout',new_callable=io.StringIO)as stdout:
                producer.main(['bind',*common,'--artifact-id',str(ref['artifact_id']),'--artifact-name',name])
            row=json.loads(stdout.getvalue());self.assertEqual(row['blueprint_ref'],ref)
            values=dict(line.split('=',1)for line in output.read_text().splitlines())
            self.assertEqual(set(values),{'bootstrap_blueprint_ref','bootstrap_input_ap'})
            self.assertEqual(producer.wire.decode_ref(values['bootstrap_blueprint_ref']),ref)
            self.assertEqual(json.loads(producer.wire.decode_bytes(values['bootstrap_input_ap'])),row)

    def test_real_owner_loader_and_explicit_existing_storage_are_supported(self):
        with tempfile.TemporaryDirectory()as directory:
            f=self.fixture(directory);policy=copy.deepcopy(f['policy'])
            policy['pvc'].update(storage_class='reviewed-existing',storage_class_policy='explicit-existing')
            second=Path(directory)/'explicit';second.mkdir()
            # Deliberately poison the outer cache; fixture loading must neither
            # borrow these modules nor leave its own temporary imports behind.
            cached_assets=object();cached_reader=object()
            with patch.dict(sys.modules,{'assets':cached_assets,'artifact_metadata':cached_reader}):
                g=self.fixture(second,policy=policy)
                self.assertIs(sys.modules['assets'],cached_assets)
                self.assertIs(sys.modules['artifact_metadata'],cached_reader)
                with patch.dict(sys.modules),patch.object(sys,'path',sys.path.copy()):
                    for name in('assets','artifact_metadata'):sys.modules.pop(name,None)
                    body=self.prepare(g,owner=None)
                    for name in('assets','artifact_metadata'):
                        self.assertEqual(Path(sys.modules[name].__file__).resolve(),
                            (g['source']/'hack/offline-acceptance-assets'/(name+'.py')).resolve())
            self.assertEqual(body['pvc']['storage_class'],'reviewed-existing')
            self.assertEqual(body['values']['offlineUpgrade']['storageClass'],'reviewed-existing')
            with self.assertRaisesRegex(ValueError,'candidate loader source is missing'):
                producer.candidate_source('original-producer',g['store'].reader,g['source'])


if __name__=='__main__':unittest.main()

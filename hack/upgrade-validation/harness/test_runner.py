import contextlib
import copy
import hashlib
import json
import tempfile
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('isolated_runner', Path(__file__).with_name('runner.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerBoundaryTests(unittest.TestCase):
    def test_never_uses_a_developer_or_customer_host(self):
        for env in ({}, {'RUNNER_ENVIRONMENT': 'self-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond'},
                    {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'someone/else'}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'start']), patch.object(runner, 'command') as call:
                with self.assertRaises(SystemExit): runner.main()
                call.assert_not_called()

    def test_actual_attempt_is_required_even_for_cleanup(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond'}
        with patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'cleanup']), patch.object(runner.subprocess, 'run') as call:
            with self.assertRaises(SystemExit): runner.main()
            call.assert_not_called()

    def test_cleanup_only_names_the_current_isolated_container(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2'}
        with patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'cleanup']), patch.object(runner.subprocess, 'run') as call:
            runner.main()
            self.assertEqual(call.call_args.args[0], ['docker', 'rm', '-f', 'cnb-upgrade-123-2'])

    def test_baseline_is_the_measured_official_612_index(self):
        self.assertEqual(runner.BASE, 'docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433')


# capability_id: rainbond.upgrade-validation.online-mq-process-retention
class MQRetentionRunnerTests(unittest.TestCase):
    def fixture(self):
        image='registry.example/rbd-mq:v6.12.0-release'
        container={'name':'rbd-mq','image':image,'env':[{'name':'PRIVATE_CONFIGURATION','value':'MQ_PRIVATE_SENTINEL'}]}
        documents={
            'namespace':{'metadata':{'name':'rbd-system','uid':'namespace-original'}},
            'rbdcomponent':{'metadata':{'name':'rbd-mq','uid':'component-original','generation':3},
                'spec':{'image':image,'replicas':1,'env':container['env']}},
            'deployment':{'metadata':{'name':'rbd-mq','uid':'deployment-original','generation':7},
                'spec':{'template':{'metadata':{'labels':{'name':'rbd-mq'}},
                    'spec':{'containers':[container,{'name':'sidecar','image':'sidecar:1'}]}}}},
            'replicasets':{'items':[{'metadata':{'name':'owned-rs','uid':'rs-original',
                'ownerReferences':[{'kind':'Deployment','uid':'deployment-original','controller':True}]}}]},
            'pods':{'items':[{'metadata':{'name':'rbd-mq-pod','uid':'pod-original',
                'ownerReferences':[{'kind':'ReplicaSet','uid':'rs-original','controller':True}]},
                'spec':{'nodeName':'native-1','containers':[container,{'name':'sidecar','image':'sidecar:1'}]},
                'status':{'phase':'Running','conditions':[{'type':'Ready','status':'True'}],
                    'containerStatuses':[{'name':'rbd-mq','containerID':'containerd://original-process',
                        'imageID':image+'@sha256:'+'a'*64,'state':{'running':{'startedAt':'2026-12-01T00:00:00Z'}},
                        'restartCount':0,'ready':True}, {'name':'sidecar','containerID':'containerd://sidecar-process',
                        'imageID':'sidecar@sha256:'+'b'*64,'state':{'running':{'startedAt':'2026-12-01T00:00:00Z'}},
                        'restartCount':2,'ready':True}]}}]}}
        calls=[]
        def kc(*args):
            calls.append(args)
            self.assertIn('get',args)
            self.assertFalse(any(value in args for value in ('patch','delete','exec','apply','dequeue')))
            return json.dumps(documents[args[args.index('get')+1]])
        return documents,kc,calls

    def test_capture_reads_owned_actual_objects_and_hashes_configuration_without_exposing_it(self):
        documents,kc,calls=self.fixture();snapshot=runner.capture_mq(kc)
        self.assertEqual(len(calls),5)
        self.assertEqual(snapshot['kind'],'rainbond-mq-retention-snapshot')
        self.assertEqual(snapshot['scope'],{'operation':'online-upgrade',
            'updated_components':['rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'],
            'retained_component':'rbd-mq','policy':'retain-original-process'})
        self.assertEqual(snapshot['namespace'],{'name':'rbd-system','uid':'namespace-original'})
        expected=lambda value:hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,
            separators=(',',':'),allow_nan=False).encode()).hexdigest()
        self.assertEqual(snapshot['component']['spec_sha256'],expected(documents['rbdcomponent']['spec']))
        self.assertEqual(snapshot['deployment']['template_sha256'],expected(documents['deployment']['spec']['template']))
        self.assertNotIn('MQ_PRIVATE_SENTINEL',json.dumps(snapshot))
        self.assertNotIn('env',snapshot['component']);self.assertNotIn('spec',snapshot['deployment'])
        self.assertEqual(runner.verify_mq_retention(snapshot,copy.deepcopy(snapshot)),
            {'rbd-mq':{'before':snapshot,'after':snapshot}})

    def test_real_primary_name_and_opaque_id_work_while_unrelated_sidecar_restart_is_not_mq_replacement(self):
        documents,kc,_=self.fixture()
        primary=documents['pods']['items'][0]
        primary['spec']['containers'][0]['name']='actual-queue-server'
        primary['status']['containerStatuses'][0]['name']='actual-queue-server'
        before=runner.capture_mq(kc)
        primary['status']['containerStatuses'][1].update(restartCount=3,containerID='containerd://new-sidecar')
        after=runner.capture_mq(kc)
        self.assertEqual(before['pods'][0]['container']['name'],'actual-queue-server')
        runner.verify_mq_retention(before,after)
        primary['spec']['containers'][1]['image']=documents['rbdcomponent']['spec']['image']
        with self.assertRaises(ValueError):runner.capture_mq(kc)

    def test_capture_filters_foreign_and_deleting_pods_using_replicaset_and_deployment_ownership(self):
        documents,kc,_=self.fixture();foreign=copy.deepcopy(documents['pods']['items'][0])
        foreign['metadata'].update(name='foreign',uid='foreign',
            ownerReferences=[{'kind':'ReplicaSet','uid':'unrelated-rs','controller':True}])
        documents['pods']['items'].append(foreign)
        self.assertEqual(len(runner.capture_mq(kc)['pods']),1)
        documents['pods']['items'][0]['metadata']['deletionTimestamp']='2026-12-10T00:00:00Z'
        with self.assertRaises(ValueError):runner.capture_mq(kc)

    def test_same_mq_image_with_changed_resource_or_process_identity_is_rejected(self):
        mutations=[lambda d:d['namespace']['metadata'].update(uid='new-cluster'),
            lambda d:d['rbdcomponent']['metadata'].update(uid='new-cr'),
            lambda d:d['rbdcomponent']['metadata'].update(generation=4),
            lambda d:d['rbdcomponent']['spec'].update(replicas=2),
            lambda d:d['deployment']['metadata'].update(uid='new-deployment'),
            lambda d:d['deployment']['metadata'].update(generation=8),
            lambda d:d['deployment']['spec']['template']['metadata'].update(annotations={'change':'true'}),
            lambda d:d['pods']['items'][0]['metadata'].update(uid='same-image-new-pod'),
            lambda d:d['pods']['items'][0]['status']['containerStatuses'][0].update(containerID='containerd://new-process'),
            lambda d:d['pods']['items'][0]['status']['containerStatuses'][0].update(imageID='old-mq@sha256:'+'c'*64),
            lambda d:d['pods']['items'][0]['status']['containerStatuses'][0]['state']['running'].update(startedAt='2026-12-10T00:00:00Z'),
            lambda d:d['pods']['items'][0]['status']['containerStatuses'][0].update(restartCount=1)]
        for index,mutate in enumerate(mutations):
            with self.subTest(changed=index):
                documents,kc,_=self.fixture();before=runner.capture_mq(kc);mutate(documents)
                with self.assertRaises(ValueError):runner.verify_mq_retention(before,runner.capture_mq(kc))

    def test_capture_rejects_unready_ambiguous_or_malformed_actual_process_evidence(self):
        for field in ('containerID','imageID','state','restartCount','ready'):
            documents,kc,_=self.fixture();del documents['pods']['items'][0]['status']['containerStatuses'][0][field]
            with self.subTest(missing=field),self.assertRaises(ValueError):runner.capture_mq(kc)
        documents,kc,_=self.fixture();documents['pods']['items'][0]['status']['phase']='Pending'
        with self.assertRaises(ValueError):runner.capture_mq(kc)
        documents,kc,_=self.fixture();documents['pods']['items'][0]['status']['conditions'][0]['status']='False'
        with self.assertRaises(ValueError):runner.capture_mq(kc)
        documents,kc,_=self.fixture();documents['rbdcomponent']['metadata']['generation']=True
        with self.assertRaises(ValueError):runner.capture_mq(kc)

    def test_cli_captures_before_and_only_writes_retained_result_after_actual_after_capture_matches(self):
        documents,kc,_=self.fixture()
        environment={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond',
            'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2'}
        with tempfile.TemporaryDirectory()as directory,patch.object(runner,'OUT',Path(directory)),             patch.dict(os.environ,environment,clear=True):
            (Path(directory)/'baseline-install.json').write_text(json.dumps({'standalone':runner.BASE,
                'architecture':'amd64','rbd_system_uid':'namespace-original'}))
            def command(argv,**kwargs):return kc(*argv[5:])
            with patch.object(runner,'command',side_effect=command),patch('sys.argv',['runner.py','capture-mq-before']):runner.main()
            with patch.object(runner,'command',side_effect=command),patch('sys.argv',['runner.py','verify-mq-retention']):runner.main()
            retained=json.loads((Path(directory)/'retained-components.json').read_text())
            self.assertEqual(retained['rbd-mq']['before'],retained['rbd-mq']['after'])
            self.assertNotIn('MQ_PRIVATE_SENTINEL',json.dumps(retained))
        with tempfile.TemporaryDirectory()as directory,patch.object(runner,'OUT',Path(directory)),             patch.dict(os.environ,environment,clear=True):
            (Path(directory)/'baseline-install.json').write_text(json.dumps({'standalone':runner.BASE,
                'architecture':'amd64','rbd_system_uid':'namespace-original'}))
            with patch.object(runner,'command',side_effect=command),patch('sys.argv',['runner.py','capture-mq-before']):runner.main()
            documents['pods']['items'][0]['status']['containerStatuses'][0]['restartCount']=1
            with patch.object(runner,'command',side_effect=command),patch('sys.argv',['runner.py','verify-mq-retention']),self.assertRaises(ValueError):runner.main()
            self.assertTrue((Path(directory)/'mq-after.json').exists())
            self.assertFalse((Path(directory)/'retained-components.json').exists())


    def test_official_baseline_still_waits_for_all_five_original_roles_including_mq(self):
        environment={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond',
            'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2'}
        calls=[]
        def command(argv,**kwargs):
            calls.append(argv)
            if argv==['hostname','-I']:return '10.0.0.2'
            if 'namespace' in argv or 'ns' in argv:return '{"metadata":{"uid":"baseline-namespace"}}'
            if 'get' in argv and 'pods' in argv:return '{"items":[]}'
            return 'ok'
        def process(argv,**kwargs):
            return SimpleNamespace(returncode=1,stdout=b'original chart')
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);environment['RUNNER_TEMP']=directory
            with patch.dict(os.environ,environment,clear=True),patch.object(runner,'ROOT',root),                 patch.object(runner,'OUT',root/'evidence'),patch('sys.argv',['runner.py','start']),                 patch.object(runner.platform,'system',return_value='Linux'),                 patch.object(runner.platform,'machine',return_value='x86_64'),                 patch.object(runner.os,'cpu_count',return_value=4),                 patch.object(runner.shutil,'disk_usage',return_value=SimpleNamespace(free=100*1024**3)),                 patch.object(runner.Path,'read_text',return_value='MemTotal: 16777216 kB\n'),                 patch.object(runner.subprocess,'run',side_effect=process),                 patch.object(runner.subprocess,'Popen',return_value=SimpleNamespace(pid=1234)),                 patch.object(runner.urllib.request,'urlopen',return_value=io.BytesIO(
                     b'{"data":{"bean":{"version":{"value":"v6.12.0-release"}}}}')),                 patch.object(runner,'command',side_effect=command):
                runner.main()
            ready={call[-2] for call in calls if 'rollout'in call}
            self.assertEqual(ready,{'deploy/rbd-api','deploy/rbd-app-ui','deploy/rbd-worker','deploy/rbd-mq','ds/rbd-chaos'})
            self.assertEqual(json.loads((root/'evidence/baseline-install.json').read_bytes())['standalone'],runner.BASE)

    def test_candidate_native_verification_updates_four_roles_without_requiring_or_touching_mq(self):
        targets={role:'docker.io/rainbond/'+('rainbond'if role=='rbd-app-ui'else role)+':v6.13.0-release@sha256:'+'a'*64
                 for role in ('rbd-api','rbd-app-ui','rbd-chaos','rbd-worker')}
        environment={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond',
            'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2','CANDIDATE_IMAGES':json.dumps(targets)}
        calls=[]
        def command(argv,**kwargs):
            calls.append(argv)
            self.assertNotIn('rbd-mq',argv)
            if argv[:4]==['docker','buildx','imagetools','inspect']:
                value={'config':{'digest':'sha256:'+'f'*64}}if argv[4].endswith('d'*64)else {
                    'manifests':[{'platform':{'os':'linux','architecture':'amd64'},'digest':'sha256:'+'d'*64}]}
                return json.dumps(value)
            args=argv[5:]
            if 'rollout'in args:return 'completed'
            resource=args[args.index('get')+1]
            if resource=='rbdcomponent':return json.dumps({'metadata':{'uid':'component'},'spec':{'image':targets[args[args.index(resource)+1]]}})
            if resource in ('deploy','ds'):
                role=args[args.index(resource)+1]
                return json.dumps({'spec':{'template':{'spec':{'containers':[{'name':role,'image':targets[role]}]}},
                    'selector':{'matchLabels':{'name':role}}}})
            if resource=='pods':
                role=args[args.index('-l')+1].split('=',1)[1]
                return json.dumps({'items':[{'metadata':{'uid':role+'-pod'},'status':{'containerStatuses':[
                    {'name':role,'ready':True,'imageID':'registry.example/image@sha256:'+'f'*64}]}}]})
            raise AssertionError(resource)
        with tempfile.TemporaryDirectory()as directory,patch.dict(os.environ,environment,clear=True),             patch.object(runner,'OUT',Path(directory)),patch('sys.argv',['runner.py','verify-images']),             patch.object(runner,'command',side_effect=command):
            (Path(directory)/'baseline-install.json').write_text('{"architecture":"amd64"}')
            runner.main()
            observed=json.loads((Path(directory)/'candidate-pods.json').read_bytes())
            self.assertEqual(set(observed),set(targets))
            self.assertTrue(all(row['native_digest']=='sha256:'+'d'*64 and row['pods']for row in observed.values()))

    def test_only_four_updated_target_roles_can_be_verified(self):
        expected={'rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'}
        images={role:'docker.io/rainbond/'+role+':v6.13.0-release@sha256:'+'a'*64 for role in expected}
        self.assertEqual(runner.updated_images(images),images)
        for extra in ('rbd-mq','rainbond-operator','other'):
            with self.subTest(extra=extra),self.assertRaises(ValueError):runner.updated_images(dict(images,**{extra:images['rbd-api']}))


if __name__ == '__main__':
    unittest.main()

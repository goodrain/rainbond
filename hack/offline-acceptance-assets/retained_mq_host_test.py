"""Synthetic host guard regressions; none of these fixtures prove platform success."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest import mock

import host_path as subject
import bootstrap_blueprint_test as blueprint_fixture


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


# capability_id: rainbond.offline.retained-mq-host
class RetainedMQHostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(directory.cleanup); self.root = Path(directory.name)
        self.observations = self.root / 'public'; self.observations.mkdir()
        self.now = int(time.time()); self.closed = (self.now - 60) * 1000
        source = blueprint_fixture.BootstrapBlueprintTests(); source.setUp()
        self.blueprint = source.make()
        self.chart = self.root / 'chart.tgz'; self.chart.write_bytes(b'fixture-chart-no-real-helm')
        self.blueprint['chart_ref']['sha256'] = sha(self.chart.read_bytes())
        self.expected = {**source.expected, 'platform_proof':source.proof, 'public_trust_sha256':source.trust_sha,
            'observation_root':str(self.observations)}
        self.blueprint_sha = sha(canonical(self.blueprint))
        self.expected['bootstrap_blueprint_sha256'] = self.blueprint_sha
        self.acceptance = {'repository':'goodrain/rainbond','run_id':11,'attempt':2,
            'source_sha':source.expected['source_commits']['rainbond'],
            'workflow_path':'.github/workflows/release-613-acceptance.yml'}
        self.binding = {'acceptance_producer':self.acceptance,'actor':'rbacc11a2-aabbccddeeff',
            'architecture':'amd64','cluster_uid':'kube-system-uid','rbd_system_uid':'rbd-system-uid'}
        self.expected.update(self.binding)
        self.ownership = {'owner':self.binding['actor'],'run_id':11,'run_attempt':2,
            'container_id':'actual-container','network_id':'actual-network','internal_network':True,
            'published_ports':[],'actor_container_ids':['actual-container'],
            'inner_namespaces':{k:'inner-'+k for k in ('net','pid','mnt','cgroup')},
            'outer_namespaces':{k:'outer-'+k for k in ('net','pid','mnt','cgroup')}}
        labels = {'app.kubernetes.io/managed-by':'Helm'}
        annotations = {'meta.helm.sh/release-name':'rainbond','meta.helm.sh/release-namespace':'rbd-system'}
        metadata = {'name':'rbd-mq','namespace':'rbd-system','uid':'mq-component','generation':1,
                    'labels':labels,'annotations':annotations,'ownerReferences':[],'finalizers':[]}
        self.live = {'cluster_uid':'kube-system-uid','rbd_system_uid':'rbd-system-uid',
            'namespace':'rbd-system','release':'rainbond',
            'mq_component':{'apiVersion':'rainbond.io/v1alpha1','kind':'RbdComponent','metadata':metadata,
                'spec':{'image':'ORIGINAL.example/mq:old','replicas':1,'raw':{'absent_image':None,'flag':False,'zero':0}}},
            'mq_deployment':{'apiVersion':'apps/v1','kind':'Deployment',
                'metadata':{'name':'rbd-mq','namespace':'rbd-system','uid':'mq-deployment','generation':1},
                'spec':{'replicas':1,'template':{'spec':{'containers':[{'name':'rbd-mq','image':'ORIGINAL.example/mq:old'}]}}}},
            'mq_service':{'apiVersion':'v1','kind':'Service',
                'metadata':{'name':'rbd-mq','namespace':'rbd-system','uid':'mq-service'},'spec':{'ports':[{'port':6300}]}},
            'mq_pods':[{'metadata':{'uid':'mq-pod'},'status':{'containerStatuses':[{
                'name':'rbd-mq','ready':True,'containerID':'containerd://mq-original','imageID':'sha256:'+'4'*64,
                'restartCount':0,
                'state':{'running':{'startedAt':'2026-12-10T00:00:00Z'}}}]}}],
            'components':{key:{'apiVersion':'rainbond.io/v1alpha1','kind':'RbdComponent',
                'metadata':{'name':key.replace('_','-'),'namespace':'rbd-system','uid':key},
                'spec':{'image':row['image']}} for key,row in self.blueprint['values']['Component'].items()},
            'operator_replica_sets':[{'metadata':{'uid':'operator-new-rs','ownerReferences':[
                {'controller':True,'kind':'Deployment','uid':'operator-deployment'}]}}],
            'native_images':{'operator':{'reference':self.blueprint['values']['operator']['image'],
                'native_manifest_digest':'sha256:'+'5'*64,'config_digest':'sha256:'+'6'*64}}}
        self.original_dict = {'Cluster':{'installVersion':'v6.13.0-release','custom':True},
                              'operator':{'name':'rainbond-operator'},'private':{'preserved':True}}
        self.original = self.write('original.json',canonical(self.original_dict))
        self.kubeconfig = self.write('kubeconfig',b'private-config-not-credentials')
        self.first = subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,scope='current-candidate')
        self.second = subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,2,scope='current-candidate')
        self.phase1 = self.write('phase1.json',canonical(self.first));self.phase2=self.write('phase2.json',canonical(self.second))
        self.mq = {'namespace':{'name':'rbd-system','uid':'rbd-system-uid'},
                   'component':{'uid':'mq-component','generation':1,'spec_sha256':sha(canonical(self.live['mq_component']['spec']))},
                   'deployment':{'uid':'mq-deployment','generation':1,'template_sha256':sha(canonical(self.live['mq_deployment']['spec']['template']))},
                   'pods':[{'uid':'mq-pod','container':{'name':'rbd-mq','container_id':'containerd://mq-original',
                    'image_id':'sha256:'+'4'*64,'restart_count':0,'ready':True,'running_started_at':'2026-12-10T00:00:00Z'}}]}
        self.current = {'binding':self.binding,'ownership':self.ownership,'mq_before':self.mq}
        self.verifier = types.SimpleNamespace(canonical_sha=lambda value:sha(canonical(value)),
            validate_snapshot=lambda value: subject.require(value['namespace']['uid']=='rbd-system-uid','bad namespace'),
            verify=lambda before,after: subject.require(before==after,'original MQ changed'))
        self.patcher = mock.patch.object(subject,'_load_retained_mq_verifier',return_value=self.verifier)
        self.patcher.start();self.addCleanup(self.patcher.stop)
        patcher=mock.patch.object(subject,'native_host');patcher.start();self.addCleanup(patcher.stop)
        patcher=mock.patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_REF':'refs/heads/main',
            'GITHUB_RUN_ID':'11','GITHUB_RUN_ATTEMPT':'2','GITHUB_WORKFLOW_SHA':self.acceptance['source_sha'],
            'GITHUB_WORKFLOW_REF':'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main'})
        patcher.start();self.addCleanup(patcher.stop)
        self.operator=self.operator_resource()
        self.calls=[];self.stages=[];self.mutation=None;self.secret='unit-private-canary-never-expose'
        self.recipe_template=b'FROM @@APP_BASE@@\nENTRYPOINT []\nWORKDIR /app\nCOPY app.py /app/controlled612.py\nEXPOSE 8080\nCMD ["python","/app/controlled612.py"]\n'
        self.recipe_reader=subject._retained_recipe_template
        patcher=mock.patch.object(subject,'_retained_recipe_template',return_value=self.recipe_template)
        patcher.start();self.addCleanup(patcher.stop)

    def write(self,name,raw):
        path=self.root/name;path.write_bytes(raw);return path

    def ref(self,name,value):
        raw=canonical(value);path=self.observations/name;path.write_bytes(raw)
        return {'path':str(path),'sha256':sha(raw),'size':len(raw)}

    def operator_resource(self):
        wire={**subject._retained_wire(self.first),'spec_sha256':'f'*64}
        return {'apiVersion':'apps/v1','kind':'Deployment','metadata':{
            'name':'rainbond-operator','namespace':'rbd-system','uid':'operator-deployment','generation':2},
            'spec':{'replicas':1,'strategy':{'type':'Recreate','rollingUpdate':None},'template':{'spec':{
                'containers':[{'name':'rainbond-operator','image':self.first['operator']['image'],
                               'env':[{'name':'MQ_RETENTION_CONFIG','value':canonical(wire).decode()}]}]}}},
            'status':{'observedGeneration':2,'replicas':1,'readyReplicas':1,'updatedReplicas':1,'availableReplicas':1}}

    def raw_render(self,phase):
        resources=[copy.deepcopy(self.operator)]
        if phase==2:
            mq=copy.deepcopy(self.live['mq_component'])
            mq['metadata']={k:v for k,v in mq['metadata'].items() if k not in ('uid','generation')}
            resources += [mq,*copy.deepcopy(list(self.live['components'].values()))]
        if self.mutation:self.mutation(phase,resources)
        return canonical({'apiVersion':'v1','kind':'List','items':resources})

    def runner(self,argv,**kwargs):
        self.calls.append((list(argv),kwargs))
        if argv[0]=='kubectl' and 'namespace' in argv:
            raw=b'kube-system-uid' if 'kube-system' in argv else b'rbd-system-uid'
        elif argv[:2]==['helm','template']:
            raw=self.raw_render(1 if '--show-only' in argv else 2)
        elif argv[:2]==['helm','upgrade'] and '--dry-run=server' in argv:
            raw=canonical({'manifest':self.raw_render(2).decode()})
        elif argv[0]=='kubectl' and 'apply' in argv and '--dry-run=server' in argv:
            raw=canonical(self.operator)
        else:raw=b'{}'
        return types.SimpleNamespace(returncode=0,stdout=raw)

    def observe(self,stage,*,dry_run_release=None):
        self.stages.append(stage);live=copy.deepcopy(self.live)
        live['operator_deployment']=copy.deepcopy(self.operator)
        old=stage=='before-phase1'
        pod={'metadata':{'uid':'operator-old' if old else 'operator-new','namespace':'rbd-system',
                         'ownerReferences':[{'controller':True,'kind':'ReplicaSet','uid':'operator-new-rs'}]},
             'spec':copy.deepcopy(self.operator['spec']['template']['spec']),
             'status':{'containerStatuses':[{'name':'rainbond-operator','ready':True,
                'imageID':'containerd://sha256:'+'5'*64,'containerID':'containerd://operator-new',
                'state':{'running':{'startedAt':'2026-12-10T00:00:01Z'}}}]}}
        result={'schema_version':1,'kind':'rainbond-retained-mq-host-observation','scope':'current-candidate',
            'stage':stage,'observed_at':int(time.time()),'cluster_uid':'kube-system-uid','rbd_system_uid':'rbd-system-uid',
            'live':live,'mq':copy.deepcopy(self.mq),'operator_pods':[pod]}
        return result

    def configure(self,**changes):
        kwargs={'blueprint':self.blueprint,'blueprint_sha256':self.blueprint_sha,
            'phase1_values':self.phase1,'phase1_values_sha256':sha(self.phase1.read_bytes()),
            'phase2_values':self.phase2,'phase2_values_sha256':sha(self.phase2.read_bytes()),
            'kubeconfig':self.kubeconfig,'expected':self.expected,'observation_reader':lambda ref:Path(ref['path']).read_bytes(),
            'observe':self.observe,'runner':self.runner,'scope':'current-candidate','current':self.current}
        kwargs.update(changes)
        return subject.configure_retained_capability(self.chart,sha(self.chart.read_bytes()),
            self.original,sha(self.original.read_bytes()),**kwargs)

    def test_two_actual_phases_only_operator_mutates_before_full_server_dryrun(self):
        result=self.configure()
        self.assertEqual(self.stages,['before-phase1','after-phase1','before-phase2','after-phase2'])
        templates=[a for a,_ in self.calls if a[:2]==['helm','template']]
        self.assertEqual(len(templates),2)
        self.assertTrue(all('--is-upgrade' in a for a in templates))
        self.assertTrue(all('--dry-run=server' in a for a in templates))
        self.assertNotIn('containerdRuntimePath',self.original_dict['Cluster'])
        self.assertNotIn('containerdRuntimePath',self.first['Cluster'])
        self.assertIn('--show-only',templates[0]);self.assertNotIn('--show-only',templates[1])
        applies=[a for a,_ in self.calls if a[0]=='kubectl' and 'apply' in a]
        self.assertEqual(len(applies),2);self.assertIn('--dry-run=server',applies[0])
        self.assertEqual(applies[0][:-3],applies[1])
        upgrades=[a for a,_ in self.calls if a[:2]==['helm','upgrade']]
        self.assertEqual(len(upgrades),2);self.assertEqual(upgrades[0],upgrades[1]+['--dry-run=server','--output=json'])
        self.assertTrue(result['configured'])
        for key in ('ready','platform_deployed','upgrade_passed','rollback_passed','signed_upgrade_passed'):
            self.assertFalse(result[key])
        for argv,_ in self.calls:
            for path in argv:
                if isinstance(path,str) and 'rainbond-retained-' in path:self.assertFalse(Path(path).exists())

    def test_wrapper_and_exact_live_rawspec_are_preserved_without_adoption(self):
        self.live['mq_component']['spec'].pop('image')
        values=subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,scope='current-candidate')
        self.assertEqual(values['mqRetention']['componentSpec'],self.live['mq_component']['spec'])
        self.assertEqual(values['mqRetention']['image'],'ORIGINAL.example/mq:old')
        self.assertEqual(values['private'],{'preserved':True})
        with self.assertRaises(ValueError):
            subject.derive_retained_mq_values(self.blueprint['values'],self.original_dict,self.live,1,scope='current-candidate')
        for section,key in (('labels','app.kubernetes.io/managed-by'),('annotations','meta.helm.sh/release-name'),
                            ('annotations','meta.helm.sh/release-namespace')):
            live=copy.deepcopy(self.live);live['mq_component']['metadata'][section].pop(key)
            with self.subTest(key=key),self.assertRaises(ValueError):
                subject.derive_retained_mq_values(self.blueprint,self.original_dict,live,2,scope='current-candidate')

    def test_lossless_boundary_and_phase1_old_version(self):
        original=copy.deepcopy(self.original_dict);original['Cluster']['installVersion']='v6.12.0-release'
        first=subject.derive_retained_mq_values(self.blueprint,original,self.live,1,scope='legacy-official612')
        second=subject.derive_retained_mq_values(self.blueprint,original,self.live,2,scope='legacy-official612')
        self.assertEqual(first['Cluster']['installVersion'],'v6.12.0-release')
        self.assertEqual(second['Cluster']['installVersion'],'v6.13.0-release')
        self.assertEqual(first['Component'],second['Component'])
        for number in (2**53,-2**53,float('inf')):
            live=copy.deepcopy(self.live);live['mq_component']['spec']['raw']['zero']=number
            with self.subTest(number=number),self.assertRaises(ValueError):
                subject.derive_retained_mq_values(self.blueprint,original,live,1,scope='legacy-official612')

    def test_phase1_extra_resource_wrong_strategy_and_missing_binding_never_apply(self):
        mutations=[lambda phase,rows:rows.append(copy.deepcopy(rows[0])),
            lambda phase,rows:rows[0]['spec'].update(strategy={'type':'RollingUpdate'}),
            lambda phase,rows:rows[0]['spec']['template']['spec']['containers'][0]['env'].clear()]
        for mutation in mutations:
            self.calls=[];self.mutation=mutation
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):self.configure()
            self.assertFalse(any('apply' in a for a,_ in self.calls))

    def test_full_actual_manifest_rejects_changed_or_missing_mq_and_four_pins(self):
        for change in ('spec','owner','missing','four-image','duplicate'):
            self.calls=[]
            def mutate(phase,rows):
                if phase!=2:return
                if change=='spec':rows[1]['spec']['raw']['zero']=1
                elif change=='owner':rows[1]['metadata']['annotations']['meta.helm.sh/release-name']='other'
                elif change=='missing':rows.pop(1)
                elif change=='four-image':rows[2]['spec']['image']='other/image:mutable'
                else:rows.append(copy.deepcopy(rows[1]))
            self.mutation=mutate
            with self.subTest(change=change),self.assertRaises(ValueError):self.configure()
            self.assertFalse(any(a[:2]==['helm','upgrade'] and '--dry-run=server' not in a for a,_ in self.calls))

    def test_observer_changes_old_process_or_rollout_block_full_mutation(self):
        for change in ('mq','old-pod','image','env','owner','generation','stale','namespace'):
            self.calls=[]
            def observe(stage,**kwargs):
                value=self.observe(stage,**kwargs)
                if stage!='before-phase1':
                    if change=='mq':value['mq']['pods'][0]['container']['container_id']='replacement'
                    elif change=='old-pod':value['operator_pods'][0]['metadata']['uid']='operator-old'
                    elif change=='image':value['operator_pods'][0]['status']['containerStatuses'][0]['imageID']='sha256:'+'0'*64
                    elif change=='env':value['operator_pods'][0]['spec']['containers'][0]['env'][0]['value']='{}'
                    elif change=='owner':value['live']['operator_replica_sets'][0]['metadata']['ownerReferences'][0]['uid']='foreign'
                    elif change=='generation':value['live']['operator_deployment']['status']['observedGeneration']=1
                    elif change=='stale':value['observed_at']-=90
                    else:value['rbd_system_uid']='foreign'
                return value
            with self.subTest(change=change),self.assertRaises(ValueError):self.configure(observe=observe)
            self.assertFalse(any(a[:2]==['helm','upgrade'] for a,_ in self.calls))

    def test_private_observer_runner_yaml_and_json_exceptions_are_redacted(self):
        def bad(*args,**kwargs):raise RuntimeError(self.secret)
        for kwargs in ({'observe':bad},{'runner':bad}):
            with self.assertRaises(ValueError) as error:self.configure(**kwargs)
            self.assertNotIn(self.secret,str(error.exception));self.assertTrue(error.exception.__suppress_context__)
        for raw in (('secret: ['+self.secret).encode(),('{"secret":"'+self.secret+'",').encode()):
            with self.assertRaises(ValueError) as error:subject._retained_documents(raw)
            self.assertNotIn(self.secret,str(error.exception));self.assertTrue(error.exception.__suppress_context__)
            with self.assertRaises(ValueError) as error:subject._retained_json(raw)
            self.assertNotIn(self.secret,str(error.exception))

    def test_snapshots_isolate_reopened_chart_values_and_kubeconfig_from_observer(self):
        original=self.observe
        def observe(stage,**kwargs):
            value=original(stage,**kwargs)
            if stage=='after-phase1':
                for path in (self.chart,self.original,self.phase1,self.phase2,self.kubeconfig):path.write_bytes(b'changed-after-snapshot')
            return value
        result=self.configure(observe=observe)
        self.assertTrue(result['configured'])
        for argv,_ in self.calls:
            self.assertFalse(any(str(path) in argv for path in (self.chart,self.original,self.phase1,self.phase2,self.kubeconfig)))

    def test_duplicate_json_yaml_and_noncanonical_private_phase_values_rejected(self):
        for raw in (b'a: 1\na: 2\n',b'{"kind":"List","kind":"Secret","items":[]}'):
            with self.assertRaises(ValueError):subject._retained_documents(raw)
        self.phase2.write_bytes(canonical({**self.second,'unreviewed':True}))
        with self.assertRaises(ValueError):self.configure()
        self.assertEqual(self.calls,[])

    def test_wrong_environment_blueprint_hash_cluster_and_current_oldledger_are_closed(self):
        with mock.patch.dict(os.environ,{'GITHUB_RUN_ID':'99'}),self.assertRaises(ValueError):self.configure()
        with self.assertRaises(ValueError):self.configure(blueprint_sha256='0'*64)
        with self.assertRaises(ValueError):self.configure(journey={'pretend':'old'})
        def runner(argv,**kwargs):
            result=self.runner(argv,**kwargs)
            if argv[0]=='kubectl' and 'namespace' in argv:result.stdout=b'foreign'
            return result
        self.calls=[]
        with self.assertRaises(ValueError):self.configure(runner=runner)
        self.assertFalse(any('apply' in a for a,_ in self.calls))

    def test_actual_api_defaults_and_nil_rolling_update_are_legal(self):
        def runner(argv,**kwargs):
            result=self.runner(argv,**kwargs)
            if argv[0]=='kubectl' and 'apply' in argv and '--dry-run=server' in argv:
                value=json.loads(result.stdout)
                value['spec']['strategy'].pop('rollingUpdate')
                value['spec']['revisionHistoryLimit']=10
                result.stdout=canonical(value)
            return result
        def observe(stage,**kwargs):
            value=self.observe(stage,**kwargs)
            value['live']['operator_deployment']['spec']['strategy'].pop('rollingUpdate')
            return value
        self.assertTrue(self.configure(runner=runner,observe=observe)['configured'])
        def no_explicit_clear(phase,rows):rows[0]['spec']['strategy'].pop('rollingUpdate')
        self.mutation=no_explicit_clear;self.calls=[]
        with self.assertRaises(ValueError):self.configure()
        self.assertFalse(any('apply' in a for a,_ in self.calls))

    def test_server_admission_must_not_change_reviewed_operator_or_reveal_secret(self):
        def runner(argv,**kwargs):
            result=self.runner(argv,**kwargs)
            if argv[0]=='kubectl' and 'apply' in argv and '--dry-run=server' in argv:
                value=json.loads(result.stdout);value['spec']['template']['spec']['containers'][0]['image']='foreign/operator:tag'
                result.stdout=canonical(value)
            return result
        with self.assertRaises(ValueError):self.configure(runner=runner)
        self.assertFalse(any(a[0]=='kubectl' and 'apply' in a and '--dry-run=server' not in a for a,_ in self.calls))

    def test_actual_docker_pullable_imageids_preserve_rawbytes_and_bound_native_digest(self):
        for digest in ('sha256:'+'5'*64,'sha256:'+'6'*64):
            def observe(stage,**kwargs):
                value=self.observe(stage,**kwargs)
                value['operator_pods'][0]['status']['containerStatuses'][0]['imageID']='docker-pullable://registry.example/operator@'+digest
                return value
            with self.subTest(digest=digest):self.assertTrue(self.configure(observe=observe)['configured'])
        for image_id in ('docker-pullable://registry.example/operator@sha256:'+'0'*64,
                         'unknown://sha256:'+'5'*64,'prefix-sha256:'+'5'*64):
            def observe(stage,**kwargs):
                value=self.observe(stage,**kwargs)
                value['operator_pods'][0]['status']['containerStatuses'][0]['imageID']=image_id
                return value
            with self.subTest(image_id=image_id),self.assertRaises(ValueError):self.configure(observe=observe)
        journey,expected,facts,seal=self.legacy_fixture()
        ref=facts['completed_work']['build_jobs'][0]['roles_used']['buildkit']['evidence_ref']
        raw=json.loads(Path(ref['path']).read_bytes());raw['image_id']='docker-pullable://registry.example/buildkit@'+raw['native_manifest_digest']
        ref.update(self.ref('actual-role.json',raw));seal()
        self.assertEqual(subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)['known_work_completed'],1)
        raw['image_id']='docker-pullable://registry.example/buildkit@sha256:'+'0'*64
        ref.update(self.ref('actual-role.json',raw));seal()
        with self.assertRaises(ValueError):subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)

    def test_current_tag_to_approved_cross_index_alias_uses_original_primary_native_graph(self):
        role='rbd-api';key='rbd_api';image=self.blueprint['values']['Component'][key]['image']
        primary=self.expected['platform_proof']['images'][role]['image']
        self.assertNotEqual(image.split('@')[-1],primary.split('@')[-1])
        self.live['components'][key]['spec']['image']='docker.io/rainbond/rbd-api:v6.13.0-release'
        self.live['native_images'][key]={'reference':primary,'native_manifest_digest':'sha256:'+'a'*64,
            'config_digest':'sha256:'+'b'*64,'approved_references':self.blueprint['registry_refs']}
        self.live['component_pods']={key:[{'metadata':{'namespace':'rbd-system','uid':'actual-current-api'},
            'spec':{'containers':[{'name':'rbd-api','image':'docker.io/rainbond/rbd-api:v6.13.0-release'}]},
            'status':{'containerStatuses':[{'name':'rbd-api','ready':True,'imageID':'containerd://sha256:'+'a'*64,
                'state':{'running':{'startedAt':'2026-12-10T00:00:00Z'}}}]}}]}
        values=subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,scope='current-candidate')
        self.assertEqual(values['Component'][key]['image'],image)
        bad=copy.deepcopy(self.blueprint);bad['registry_refs']=[row for row in bad['registry_refs'] if row['reference']!=image]
        with self.assertRaises(ValueError):subject.derive_retained_mq_values(bad,self.original_dict,self.live,1,scope='current-candidate')

    def test_all_four_current_runtime_repo_imageids_accept_only_native_or_config(self):
        roles={'rbd_api':'rbd-api','rbd_worker':'rbd-worker','rbd_chaos':'rbd-chaos','rbd_app_ui':'rainbond'}
        self.live['component_pods']={}
        for key,role in roles.items():
            primary=self.expected['platform_proof']['images'][role]['image']
            self.live['components'][key]['spec']['image']='docker.io/rainbond/'+role+':v6.13.0-release'
            self.live['native_images'][key]={'reference':primary,'native_manifest_digest':'sha256:'+'a'*64,'config_digest':'sha256:'+'b'*64}
            self.live['component_pods'][key]=[{'metadata':{'namespace':'rbd-system','uid':'actual-'+key},
                'spec':{'containers':[{'name':key.replace('_','-'),'image':'docker.io/rainbond/'+role+':v6.13.0-release'}]},
                'status':{'containerStatuses':[{'name':key.replace('_','-'),'ready':True,
                    'imageID':'docker-pullable://docker.io/rainbond/'+role+'@sha256:'+'a'*64,
                    'state':{'running':{'startedAt':'2026-12-10T00:00:00Z'}}}]}}]
        self.assertEqual(subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,
            scope='current-candidate')['Component'],self.blueprint['values']['Component'])
        for key in roles:
            pod=self.live['component_pods'][key][0];status=pod['status']['containerStatuses'][0];old=status['imageID']
            status['imageID']='docker-pullable://registry.example/foreign@sha256:'+'0'*64
            with self.subTest(key=key),self.assertRaises(ValueError):
                subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,scope='current-candidate')
            status['imageID']=old

    def test_actual_closed_get_put_post_head_and_old_executor_pod_are_legal(self):
        journey,expected,facts,seal=self.legacy_fixture()
        facts['admission']['old_user_actions']=[{'method':method,'path':'/actual/'+method,'status':404 if method=='GET' else 200,
            'started_at_ms':self.closed-21000,'finished_at_ms':self.closed-20000,'closed':True}
            for method in ('GET','PUT','POST','HEAD')]
        job=facts['completed_work']['build_jobs'][0]
        job['resource_kind']='Pod';job['uid']='old-build-pod'
        facts['admission']['build_jobs']['completed_uids']=['old-build-pod']
        reference=job['roles_used']['buildkit']['evidence_ref']
        raw=json.loads(Path(reference['path']).read_bytes());raw['job_uid']='old-build-pod'
        reference.update(self.ref('actual-role.json',raw));seal()
        self.assertEqual(subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)['known_work_completed'],1)

    def legacy_fixture(self):
        candidate={**self.acceptance,'run_id':10,'workflow_path':'.github/workflows/release.yml'}
        binding={**self.binding,'candidate_core_sha':self.acceptance['source_sha'],'candidate_producer':candidate,
            **{k:sha(k.encode()) for k in ('producer_file_sha256','cnb_manifest_sha256','lock_sha256','entrypoints_sha256',
                'baseline_lock_sha256','baseline_install_receipt_sha256')}}
        images={role:{'reference':'registry.example/'+role+'@sha256:'+sha(role.encode()),
                       'native_manifest_digest':'sha256:'+sha((role+'native').encode()),
                       'config_digest':'sha256:'+sha((role+'config').encode())} for role in ('buildkit','app-base')}
        images['buildkit']['configured_reference']='registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0'
        profile={'schema_version':1,'kind':'rainbond-official612-sourcebuild-materials','complete':True,
            'core_commit':'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c','architecture':'amd64','strategy':'dockerfile',
            'producer':candidate,'job_id':123,'folder_inventory_sha256':'8'*64,'sdk_inventory_sha256':None,'images':images,
            'archives':[{'archive_ref':{'artifact_id':321},'sha256':'9'*64,'size':123}],
            'recipe':{'template_path':'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in',
                'template_sha256':'aed3dbceb1a3397aadc13e18aad66b358d9655df3cf49071ca9d2eb08ce6a9af',
                'app_base_reference':images['app-base']['reference'],'original_dockerfile_sha256':'a'*64}}
        profile['recipe']['original_dockerfile_sha256']=sha(self.recipe_template.replace(b'@@APP_BASE@@',images['app-base']['reference'].encode()))
        profile_ref=self.ref('source-profile.json',profile)
        binding['baseline_sourcebuild_receipt_sha256']=profile_ref['sha256']
        alias='registry.internal:5000/accepted-base@'+images['app-base']['native_manifest_digest']
        generated_sha=sha(self.recipe_template.replace(b'@@APP_BASE@@',alias.encode()))
        manifest_ref=self.ref('actual-source-manifest.json',{'source_commit':'b'*40,'source_files':{'Dockerfile':generated_sha},
            'recipe':{**profile['recipe'],'build_base_reference':alias,'native_manifest_digest':images['app-base']['native_manifest_digest'],
                'same_native_manifest_digest':True,'generated_dockerfile_sha256':generated_sha}})
        role_ref=self.ref('actual-role.json',{'role':'buildkit','reference':images['buildkit']['reference'],
            'native_manifest_digest':images['buildkit']['native_manifest_digest'],'config_digest':images['buildkit']['config_digest'],
            'pod_uid':'old-build-pod','job_uid':'old-job','container_id':'containerd://old-build',
            'image_id':'containerd://'+images['buildkit']['native_manifest_digest'],'source_manifest_ref':manifest_ref})
        roles={'buildkit':{**{k:images['buildkit'][k] for k in ('native_manifest_digest','config_digest')},
                          'basis':'buildkit-pod','evidence_ref':role_ref}}
        accepted={'event_id':'event','service_id':'service','build_version':'version','request_kind':'source-build',
                  'source_commit':'b'*40,'submitted_at_ms':self.closed-20000}
        completed={k:v for k,v in accepted.items() if k!='request_kind'}
        completed.update(actual_deploy_version='version',status='success',finished_at_ms=self.closed-1000,
            terminal_build_pod_uids=['old-build-pod'],actual_app_pod_uid='old-app-pod',http_marker_sha256='c'*64,roles_used=roles)
        admission={'cluster_uid':binding['cluster_uid'],'scope_owner':binding['actor'],'old_source_window_closed':True,
            'new_legacy_requests_allowed':False,'actor_writes_blocked':True,'sealed_at_ms':self.closed,
            'old_user_actions':[{'method':'POST','path':'/actual-build','status':202,'started_at_ms':self.closed-21000,
                                'finished_at_ms':self.closed-20000,'closed':True}],
            'source_handlers':{'active':0,'completed_request_ids':['event']},
            'build_jobs':{'active_uids':[],'completed_uids':['old-job']},**dict.fromkeys(subject.RETAINED_CLAIMS,False)}
        facts={'ownership':self.ownership,'admission':admission,
            'accepted_work':{'cluster_uid':binding['cluster_uid'],'scope_owner':binding['actor'],'requests':[accepted],'sealed_at_ms':self.closed},
            'completed_work':{'cluster_uid':binding['cluster_uid'],'scope_owner':binding['actor'],'requests':[completed],
                'build_jobs':[{'uid':'old-job','build_pod_uids':['old-build-pod'],'succeeded':True,
                    'completed_at_ms':self.closed-2000,'roles_used':roles,'consumer_uid':'old-chaos-pod'}],
                'old_consumers':[{'uid':'old-chaos-pod','imageID':'containerd://actual-official612-chaos'}]},
            'mq_before':self.mq}
        journey={'schema_version':1,'kind':'rainbond-official612-retained-mq-journey','scope':'disposable-official612-owned-workload',
            'binding':binding,'baseline_sourcebuild_ref':profile_ref,'sealed_at_ms':self.closed,
            **dict.fromkeys(subject.RETAINED_CLAIMS,False),'raw_refs':{}}
        expected={**binding,'observation_root':str(self.observations),'baseline_sourcebuild_profile':profile}
        def seal():
            for kind,value in facts.items():
                envelope={'schema_version':1,'kind':'rainbond-retained-612-'+kind,'source':'trusted-disposable-runtime/v1',
                    'binding_sha256':sha(canonical(binding)),'observed_at':self.now-50,'facts':value}
                journey['raw_refs'][kind]=self.ref(kind+'.json',envelope)
        seal()
        return journey,expected,facts,seal

    def test_real_ledger_shape_dockerfile_null_sdk_full_actor_separate_uid(self):
        journey,expected,_,_=self.legacy_fixture()
        result=subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)
        self.assertEqual(result['known_work_completed'],1)
        self.assertTrue(all(result[k] is False for k in subject.RETAINED_CLAIMS))
        self.assertEqual(subject.SUPPORTED_LEGACY_QUEUE_SOURCES,frozenset())
        with self.assertRaises(ValueError):subject.validate_legacy_drain(journey)

    def test_ledger_closed_after_last_write_no_omission_or_oldconsumer_gap(self):
        for change in ('seal','handler','job','consumer','version','completed','claims','role-hash-only','run-only'):
            journey,expected,facts,seal=self.legacy_fixture()
            if change=='seal':journey['sealed_at_ms']=self.closed-30000
            elif change=='handler':facts['admission']['source_handlers']['completed_request_ids'].append('unclosed')
            elif change=='job':facts['admission']['build_jobs']['completed_uids'].append('unclosed')
            elif change=='consumer':facts['completed_work']['old_consumers'].append({'uid':'unclosed-consumer','imageID':'native'})
            elif change=='version':facts['completed_work']['requests'][0]['actual_deploy_version']='other'
            elif change=='completed':facts['completed_work']['requests'].clear()
            elif change=='claims':facts['admission']['legacy_mq_empty_claimed']=True
            elif change=='role-hash-only':
                role=facts['completed_work']['build_jobs'][0]['roles_used']['buildkit']
                role['evidence_ref']['sha256']='0'*64
            else:facts['completed_work']['build_jobs'][0]['roles_used'].clear()
            seal()
            with self.subTest(change=change),self.assertRaises(ValueError):
                subject.validate_retained_612_journey(journey,expected=expected,
                    observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)

    def test_actual_seal_is_retained_and_later_readonly_capture_is_legal(self):
        journey,expected,facts,seal=self.legacy_fixture()
        facts['admission']['old_user_actions'].append({'method':'GET','path':'/known-work','status':200,
            'started_at_ms':self.closed+1000,'finished_at_ms':self.closed+2000,'closed':True})
        seal()
        validate=lambda:subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)
        self.assertEqual(validate()['known_work_completed'],1)
        for change in ('admission-seal','accepted-seal','late-write','future-read'):
            original=copy.deepcopy(facts)
            if change=='admission-seal':facts['admission']['sealed_at_ms']-=1
            elif change=='accepted-seal':facts['accepted_work']['sealed_at_ms']-=1
            elif change=='late-write':facts['admission']['old_user_actions'][-1]['method']='PUT'
            else:facts['admission']['old_user_actions'][-1]['finished_at_ms']=self.now*1000
            seal()
            with self.subTest(change=change),self.assertRaises(ValueError):validate()
            facts.clear();facts.update(original)

    def test_role_rawbytes_path_hash_executor_and_job_identity_cannot_be_relabelled(self):
        journey,expected,facts,seal=self.legacy_fixture()
        role=facts['completed_work']['build_jobs'][0]['roles_used']['buildkit']
        reference=role['evidence_ref'];raw=json.loads(Path(reference['path']).read_bytes());raw['job_uid']='foreign'
        changed=self.ref('actual-role.json',raw);reference.update(changed);seal()
        with self.assertRaises(ValueError):
            subject.validate_retained_612_journey(journey,expected=expected,
                observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)

    def test_reader_error_and_private_exception_never_leak(self):
        journey,expected,_,_=self.legacy_fixture()
        def reader(ref):raise RuntimeError(self.secret)
        with self.assertRaises(ValueError) as error:
            subject.validate_retained_612_journey(journey,expected=expected,observation_reader=reader,now=self.now)
        self.assertNotIn(self.secret,str(error.exception));self.assertTrue(error.exception.__suppress_context__)

    def test_internal_alias_appbase_binds_original_and_generated_source_bytes(self):
        journey,expected,facts,seal=self.legacy_fixture()
        profile=expected['baseline_sourcebuild_profile'];job=facts['completed_work']['build_jobs'][0]
        original_role=json.loads(Path(job['roles_used']['buildkit']['evidence_ref']['path']).read_bytes())
        manifest_ref=original_role['source_manifest_ref'];manifest=json.loads(Path(manifest_ref['path']).read_bytes())
        raw={'role':'app-base','reference':profile['images']['app-base']['reference'],
             **{k:profile['images']['app-base'][k] for k in ('native_manifest_digest','config_digest')},
             'source_manifest_ref':manifest_ref,'dockerfile_sha256':manifest['source_files']['Dockerfile'],
             'original_dockerfile_sha256':profile['recipe']['original_dockerfile_sha256'],
             'build_base_reference':manifest['recipe']['build_base_reference']}
        self.assertNotEqual(raw['dockerfile_sha256'],raw['original_dockerfile_sha256'])
        job['roles_used']['app-base']={**{k:raw[k] for k in ('native_manifest_digest','config_digest')},
            'basis':'dockerfile-from','evidence_ref':self.ref('actual-app-base.json',raw)}
        seal()
        validate=lambda:subject.validate_retained_612_journey(journey,expected=expected,
            observation_reader=lambda ref:Path(ref['path']).read_bytes(),now=self.now)
        self.assertEqual(validate()['known_work_completed'],1)
        for field in ('generated_dockerfile_sha256','native_manifest_digest','original_dockerfile_sha256'):
            changed=copy.deepcopy(manifest);changed['recipe'][field]='0'*64
            manifest_ref.update(self.ref('actual-source-manifest.json',changed));seal()
            with self.subTest(field=field),self.assertRaises(ValueError):validate()
        manifest_ref.update(self.ref('actual-source-manifest.json',manifest));seal()
        Path(manifest_ref['path']).write_bytes(b'{}')
        with self.assertRaises(ValueError):validate()

    def test_actual_recipe_reader_rechecks_full_tracked_path_and_raw_hash(self):
        _,expected,_,_=self.legacy_fixture();profile=expected['baseline_sourcebuild_profile']
        template=self.root/profile['recipe']['template_path'];template.parent.mkdir(parents=True)
        template.write_bytes(self.recipe_template)
        self.assertEqual(sha(self.recipe_template),profile['recipe']['template_sha256'])
        with mock.patch.object(subject,'__file__',str(self.root/'hack/offline-acceptance-assets/host_path.py')):
            self.assertEqual(self.recipe_reader(profile),self.recipe_template)
            template.write_bytes(b'changed source')
            with self.assertRaises(ValueError):self.recipe_reader(profile)

    def test_legacy_adapter_uses_same_real_two_phases_without_borrowing_current_context(self):
        journey,legacy_expected,facts,_=self.legacy_fixture()
        self.expected.update(legacy_expected)
        self.expected['platform_proof']['producer']=copy.deepcopy(legacy_expected['candidate_producer'])
        for key in ('cnb_manifest_sha256','lock_sha256'):
            self.expected['platform_proof'][key]=self.expected[key]
        for key in ('candidate_producer','producer_file_sha256','cnb_manifest_sha256','lock_sha256'):
            self.blueprint[key]=copy.deepcopy(self.expected[key])
        for key in ('chart_ref','entrypoints_ref'):
            self.blueprint[key]['run_id']=self.expected['candidate_producer']['run_id']
        self.blueprint_sha=sha(canonical(self.blueprint));self.expected['bootstrap_blueprint_sha256']=self.blueprint_sha
        self.original_dict['Cluster']['installVersion']='v6.12.0-release'
        self.original.write_bytes(canonical(self.original_dict))
        self.first=subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,1,scope='legacy-official612')
        self.second=subject.derive_retained_mq_values(self.blueprint,self.original_dict,self.live,2,scope='legacy-official612')
        self.phase1.write_bytes(canonical(self.first));self.phase2.write_bytes(canonical(self.second))
        def observe(stage,**kwargs):
            value=self.observe(stage,**kwargs);value['scope']='legacy-official612'
            value['admission']=copy.deepcopy(facts['admission']);return value
        result=self.configure(scope='legacy-official612',journey=journey,current=None,observe=observe)
        self.assertTrue(result['configured']);self.assertEqual(result['scope'],'legacy-official612')
        self.assertFalse(result['signed_upgrade_passed'])


if __name__=='__main__':unittest.main()

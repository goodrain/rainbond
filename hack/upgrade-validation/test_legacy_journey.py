"""Synthetic protocol checks; these tests do not install or migrate a platform."""
import copy
import importlib.util
from pathlib import Path
import unittest
import tempfile
import json
import os
import io
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('legacy_journey', Path(__file__).with_name('legacy_journey.py'))
legacy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(legacy)


# capability_id: rainbond.upgrade-validation.controlled612-retained-mq-journey
class Controlled612JourneyTests(unittest.TestCase):
    def host_fixture(self, root):
        output=root/'evidence';output.mkdir();private=root/'private';private.mkdir(mode=0o700)
        producer={'repository':'goodrain/rainbond','run_id':123,'attempt':1,'source_sha':'c'*40,
                  'workflow_path':'.github/workflows/release-613-acceptance.yml'}
        expected={'version':'v6.13.0-release','candidate_producer':dict(producer,run_id=99,workflow_path='.github/workflows/release.yml'),
                  'producer_file_sha256':'a'*64,'source_commits':{'rainbond':'c'*40},'cnb_manifest_sha256':'b'*64,
                  'lock_sha256':'d'*64,'entrypoints_sha256':'e'*64,'registry_refs':[]}
        installed=output/'installation.json';installed.write_bytes(b'{"actual_installation":true}\n')
        profile={'schema_version':1,'kind':'rainbond-official612-sourcebuild-materials','complete':True,
                 'core_commit':legacy.BASELINE,'architecture':'amd64','strategy':'dockerfile','sdk_inventory_sha256':None}
        template=(Path(__file__).parent/'fixtures/controlled-612.Dockerfile.in').read_bytes()
        origin='outside/python@sha256:'+'d'*64;alias='goodrain.me/controlled@sha256:'+'d'*64
        checksum=lambda raw:legacy.hashlib.sha256(raw).hexdigest()
        profile['images']={'buildkit':{'reference':'outside/buildkit:v0.12.0@sha256:'+'b'*64,'configured_reference':'outside/buildkit:v0.12.0',
            'native_manifest_digest':'sha256:'+'b'*64,'config_digest':'sha256:'+'c'*64},
            'app-base':{'reference':origin,'native_manifest_digest':'sha256:'+'d'*64,'config_digest':'sha256:'+'e'*64}}
        profile['recipe']={'template_path':'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in','template_sha256':checksum(template),
            'app_base_reference':origin,'original_dockerfile_sha256':checksum(template.replace(b'@@APP_BASE@@',origin.encode()))}
        source=root/'sourcebuild.json';source.write_bytes(json.dumps(profile).encode()+b'\n')
        ownership={**self.isolation(),'run_id':123,'run_attempt':1,'owner':'rbacc123a1-abcdef123456',
                   'cluster_uid':'kube-system-uid','rbd_system_uid':'rbd-system-uid'}
        context={'output':str(output),'private_root':str(private),'expected':expected,'producer':producer,
                 'architecture':'amd64','owner':ownership['owner'],'ownership':ownership,
                 'baseline_sourcebuild':{'receipt_path':str(source),'receipt_sha256':legacy.runtime.file_sha(source),
                     'original_profile':profile,'recipe':profile['recipe'],'app_base':{'reference':alias,'origin_reference':origin,'native_manifest_digest':'sha256:'+'d'*64}}}
        paths=[]
        def register(name,value):
            path=output/name;legacy.write(path,value);paths.append(path);return path
        def register_original(name,body):
            path=output/name;legacy.write_original(path,body);paths.append(path);return path
        context.update(register_evidence=register,register_original_evidence=register_original)
        accepted={'event_id':'actual-event','service_id':'actual-service','build_version':'100',
                  'request_kind':'source-build','source_commit':'f'*40,'submitted_at_ms':1000}
        base={'cluster_uid':'kube-system-uid','scope_owner':ownership['owner']}
        facts={'admission':{**base,'actor_writes_blocked':True,'old_source_window_closed':True,'new_legacy_requests_allowed':False,
                            'external_traffic_denied':True,'sealed_at_ms':3000,
                            'old_user_actions':[{'method':'POST','path':'/build','status':200,'started_at_ms':1000,'finished_at_ms':2000,'closed':True}],
                            'source_handlers':{'active':0,'completed_request_ids':['actual-event']},
                            'build_jobs':{'active_uids':[],'completed_uids':['old-build']},**dict.fromkeys(legacy.CLAIMS,False)},
               'accepted_work':{**base,'sealed_at_ms':3000,'requests':[accepted]},
               'completed_work':{**base,'requests':[{**accepted,'actual_deploy_version':'100','status':'success','finished_at_ms':2000}],
                                 'build_jobs':[{'uid':'old-build','phase':'Succeeded'}],
                                 'old_consumers':[{'component':'rbd-chaos','uid':'old-consumer','imageID':'containerd://sha256:'+'1'*64}]}}
        facts['completed_work']['requests'][0].pop('request_kind')
        facts['completed_work']['requests'][0].update(terminal_build_pod_uids=['old-build'],actual_app_pod_uid='old-app',http_marker_sha256='2'*64)
        context['test_before']={'source_manifest':{'source_commit':'f'*40,'source_files':{'Dockerfile':checksum(template.replace(b'@@APP_BASE@@',alias.encode()))},
                'recipe':{**profile['recipe'],'build_base_reference':alias,'native_manifest_digest':'sha256:'+'d'*64,
                          'same_native_manifest_digest':True,'generated_dockerfile_sha256':checksum(template.replace(b'@@APP_BASE@@',alias.encode()))}},
            'dockerfile_builds':[{'actual_build_pod_uid':'old-build','configured_reference':'outside/buildkit:v0.12.0',
                                'request_identity':{key:accepted[key] for key in ('event_id','service_id','build_version')},
                                'imageID':'containerd://sha256:'+'b'*64,'container_id':'containerd://old-executor','finished_at_ms':1800}]}
        context['host']=SimpleNamespace(validate_retained_612_journey=lambda journey,**kw:{'binding':journey['binding'],
            'binding_sha256':legacy.mq_retention.canonical_sha(journey['binding']),'known_work_completed':1})
        return context,SimpleNamespace(request=lambda op:copy.deepcopy(facts)),facts,{'sha256':'1'*64},installed,paths

    def test_journey_preserves_bound_original_profiles_and_sealed_independent_raw_facts(self):
        with tempfile.TemporaryDirectory() as temporary:
            context,actor,facts,baseline,installed,paths=self.host_fixture(Path(temporary).resolve())
            journey=legacy.build_host_journey(context,actor,context['test_before'], {'original_mq_snapshot':True},baseline,installed)
            self.assertEqual(journey['binding']['actor'],context['owner'])
            self.assertEqual(journey['binding']['rbd_system_uid'],'rbd-system-uid')
            self.assertEqual(journey['baseline_sourcebuild_ref']['sha256'],context['baseline_sourcebuild']['receipt_sha256'])
            self.assertGreaterEqual(len(paths),7)
            binding_sha=legacy.mq_retention.canonical_sha(journey['binding'])
            for kind,ref in journey['raw_refs'].items():
                raw=json.loads(legacy.read_observation(context,ref))
                self.assertEqual(raw['kind'],'rainbond-retained-612-'+kind)
                self.assertEqual(raw['binding_sha256'],binding_sha)
                if kind=='accepted_work':self.assertEqual(raw['facts']['requests'],facts[kind]['requests'])
            self.assertEqual(context['retained_expected']['baseline_sourcebuild_profile'],context['baseline_sourcebuild']['original_profile'])
            outside=Path(temporary)/'outside.json';outside.write_text('{}')
            with self.assertRaises(ValueError):legacy.read_observation(context,{'path':str(outside),'sha256':legacy.runtime.file_sha(outside),'size':2})
            private=Path(context['private_root'])/'do-not-read.json';private.write_text('{}')
            traversing=str(Path(context['output'])/'..'/'private'/'do-not-read.json')
            with self.assertRaises(ValueError):legacy.read_observation(context,{'path':traversing,'sha256':legacy.runtime.file_sha(private),'size':2})

    def test_unsealed_foreign_or_changed_source_observations_never_form_a_journey(self):
        for fault in ('unsealed','foreign','changed-profile','foreign-executor'):
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as temporary:
                context,actor,facts,baseline,installed,paths=self.host_fixture(Path(temporary).resolve())
                if fault=='unsealed':facts['accepted_work']['sealed_at_ms']=500
                if fault=='foreign':facts['admission']['scope_owner']='another-owner'
                if fault=='changed-profile':Path(context['baseline_sourcebuild']['receipt_path']).write_text('{}')
                if fault=='foreign-executor':context['test_before']['dockerfile_builds'][0]['request_identity']['event_id']='different-event'
                with self.assertRaises(ValueError):legacy.build_host_journey(context,actor,context['test_before'], {},baseline,installed)

    def test_source_bound_host_validation_failure_remains_a_mandatory_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            context,actor,facts,baseline,installed,paths=self.host_fixture(Path(temporary).resolve())
            def reject(*args,**kwargs): raise ValueError('fixture host gate rejected original facts')
            context['host'].validate_retained_612_journey=reject
            with self.assertRaises(ValueError):
                legacy.build_host_journey(context,actor,context['test_before'],{},baseline,installed)
            self.assertNotIn('retained_validation',context)
            self.assertFalse((Path(context['output'])/'retained-612-journey.json').exists())

    def test_two_phase_configuration_passes_the_full_blueprint_and_keeps_raw_values_private(self):
        import retained_live
        with tempfile.TemporaryDirectory() as temporary:
            context,actor,facts,baseline,installed,paths=self.host_fixture(Path(temporary).resolve())
            journey=legacy.build_host_journey(context,actor,context['test_before'],{},baseline,installed)
            private=Path(context['private_root']);original=private/'original-values.json'
            original.write_text(json.dumps({'Cluster':{'installVersion':'v6.12.0-release'},'original_setting':'private-only-canary'}))
            context.update(kc=lambda *a:None,kubeconfig=str(private/'kubeconfig'),assets={},
                original_values={'path':str(original),'sha256':legacy.runtime.file_sha(original)})
            blueprint={'schema_version':1,'kind':'rainbond-bootstrap-blueprint','values':{'Cluster':{'installVersion':'v6.13.0-release'}}}
            source=private.parent/'blueprint.json';source.write_text(json.dumps(blueprint))
            digest=legacy.runtime.file_sha(source)
            context['materials']={'bootstrap_blueprint':str(source),'bootstrap_blueprint_sha256':digest}
            prepared={'blueprint':blueprint,'preparation':{'bootstrap_blueprint_sha256':digest,'public_trust_source_sha256':'9'*64,'ready_for_package_api':False}}
            calls=[]
            def derive(value,original_values,live,phase,*,scope):
                self.assertIs(value,blueprint);self.assertEqual(scope,'legacy-official612')
                return {**original_values,'phase':phase}
            def configure(*args,**kwargs):
                self.assertIs(kwargs['blueprint'],blueprint)
                self.assertEqual(kwargs['scope'],'legacy-official612');self.assertIsNone(kwargs['current'])
                self.assertEqual(kwargs['journey'],journey)
                for key in ('phase1_values','phase2_values'):
                    path=Path(kwargs[key]);self.assertEqual(path.stat().st_mode&0o777,0o600)
                    self.assertTrue(private in path.parents)
                    self.assertEqual(kwargs[key+'_sha256'],legacy.runtime.file_sha(path))
                calls.append(kwargs)
                return {'configured':True,'ready':False,'platform_deployed':False}
            host=SimpleNamespace(derive_retained_mq_values=derive,configure_retained_capability=configure)
            bound={'chart':Path('/original/chart.tgz'),'chart_sha256':'8'*64,'sha256':'e'*64}
            with patch.object(legacy.runtime,'prepare_capability_inputs',return_value=prepared), \
                 patch.object(legacy.runtime,'verify_capability_inputs',return_value={'ready_for_package_api':True}) as ready, \
                 patch.object(retained_live,'capture_retained_live',return_value={'cluster_uid':'kube-system-uid'}), \
                 patch.object(retained_live,'make_retained_observer',return_value=lambda *a,**kw:{}) as observer:
                value=legacy.configure_capability(context,bound,journey,host)
            self.assertTrue(value['configured']);ready.assert_called_once();observer.assert_called_once()
            self.assertEqual(len(calls),1)
            for path in paths:self.assertNotIn('private-only-canary',path.read_text())

    def test_actual_old_handler_metric_is_required_and_never_proves_queue_empty(self):
        raw='# HELP builder_exporter_builder_current_concurrent_task Number of tasks\nbuilder_exporter_builder_current_concurrent_task 0\n'
        self.assertEqual(legacy.old_handler_metric(raw),('builder_exporter_builder_current_concurrent_task 0',0))
        self.assertEqual(legacy.old_handler_metric(raw.replace('task 0','task 1'))[1],1)
        for value in ('',raw+raw,raw.replace('task 0','task NaN'),raw.replace('task 0','task -1'),
                      'acp_mq_exporter_queue_message_number{topic="builder"} 0\n'):
            with self.subTest(value=value),self.assertRaises(ValueError):legacy.old_handler_metric(value)
    def test_actual_source_manifest_binds_reviewed_recipe_and_native_internal_alias(self):
        template = (Path(__file__).parent / 'fixtures/controlled-612.Dockerfile.in').read_bytes()
        origin='external.example/python@sha256:'+'a'*64;native='sha256:'+'b'*64;alias='goodrain.me/base@'+native
        digest=lambda data:legacy.hashlib.sha256(data).hexdigest()
        recipe={'template_path':'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in',
                'template_sha256':digest(template),'app_base_reference':origin,
                'original_dockerfile_sha256':digest(template.replace(b'@@APP_BASE@@',origin.encode()))}
        inputs={'recipe':recipe,'app_base':{'reference':alias,'origin_reference':origin,'native_manifest_digest':native}}
        observed={'source_commit':'c'*40,'source_files':{'Dockerfile':digest(template.replace(b'@@APP_BASE@@',alias.encode()))},
                  'recipe':{**recipe,'build_base_reference':alias,'native_manifest_digest':native,
                            'same_native_manifest_digest':True,'generated_dockerfile_sha256':digest(template.replace(b'@@APP_BASE@@',alias.encode()))}}
        legacy.verify_source_manifest(inputs,observed)
        for key in ('template_sha256','app_base_reference','original_dockerfile_sha256','build_base_reference','native_manifest_digest','generated_dockerfile_sha256'):
            changed=copy.deepcopy(observed);changed['recipe'][key]='wrong'
            with self.subTest(key=key),self.assertRaises(ValueError):legacy.verify_source_manifest(inputs,changed)
        changed=copy.deepcopy(observed);changed['source_files']['Dockerfile']='d'*64
        with self.assertRaises(ValueError):legacy.verify_source_manifest(inputs,changed)
    def test_real_scope_adapter_success_preserves_bindings_for_the_strict_composer(self):
        """Native services are simulated; the real adapter/orchestrator/composer run."""
        import acceptance_receipt
        import scenario_composition as composition
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
               'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': 'c' * 40,
               'GITHUB_WORKFLOW_SHA': 'c' * 40, 'GITHUB_EVENT_NAME': 'workflow_dispatch'}
        producer = acceptance_receipt.identity(env)
        expected = {'version': 'v6.13.0-release', 'candidate_producer': dict(producer, run_id=99),
                    'producer_file_sha256': 'd' * 64, 'source_commits': {'rainbond': 'c' * 40},
                    'cnb_manifest_sha256': 'e' * 64, 'lock_sha256': 'f' * 64, 'registry_refs': [],
                    'entrypoints_sha256': '1' * 64, 'execution_scenario': 'controlled-official612', 'platform_images': {}}
        owner = {**self.isolation(), 'run_id': 123, 'run_attempt': 1, 'owner': 'rbacc123a1-abcdef123456'}
        class Point: pass
        class FakeActor:
            def __init__(self,context,private): self.context=context;self.blocked=False
            def start(self): return {'old_app': {}, 'source_manifest': {'synthetic_unit_fixture': True}, 'dockerfile_builds': []}
            def close(self): pass
            def request(self,op,**values):
                if op=='set-writes': self.blocked=values['blocked'];return {'blocked':self.blocked,'owner':values['gate_owner'] if self.blocked else None}
                if op=='known-work':
                    value=self.context['test_known_work'];return {**value,'scope_owner':self.context['owner'],'actor_writes_blocked':self.blocked}
                if op=='candidate-business':return {'original_service_id_preserved':True,'original_pvc_watermark_preserved':True,'new_request_completed':True,'current_app':{},'new_accepted':{},'new_completed':{}}
                return {}
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve();private=root/'private';private.mkdir(mode=0o700);current=root/'current';current.mkdir()
            baseline=root/'baseline';(baseline/'offline-packages').mkdir(parents=True);(baseline/'offline-packages/rainbond.tgz').write_bytes(b'old-chart')
            ctx=SimpleNamespace()
            materials={'baseline_folder':str(baseline),'baseline_sums_sha256':'2'*64,'current_folder':str(current)}
            assets={key:expected[key] for key in legacy.BINDINGS};assets.update(complete=True,closure_only=True,platform_deployed=False,materialized=materials)
            source={'archives':[],'buildkit':{'configured_reference':'inside/old:tag','reference':'inside/old:tag@sha256:'+'a'*64},
                    'app_base':{'reference':'inside/base@sha256:'+'b'*64}}
            native=[{'component':role,'pod_uid':role+'-pod','imageID':'containerd://sha256:'+'a'*64} for role in legacy.ROLES]
            baseline_lock={'sha256':'2'*64,'value':{'kubernetes':{'version':'v1.30.4+rke2r1'},'architectures':{'amd64':{'platform_archive':{'images':{}}}}}}
            def cmd(argv,**kwargs):
                if 'namespace' in argv:
                    name=argv[argv.index('namespace')+1];return json.dumps({'metadata':{'uid':name+'-actual-unit-uid'}})
                if 'helm' in argv and 'values' in argv:return '{}'
                return ''
            originals_exists=Path.exists
            cold={'/etc/rancher/rke2','/var/lib/rancher/rke2','/grdata'}
            # The adapter creates the real context. Only physical boundaries are mocked.
            original_run=legacy.run_legacy
            def with_owned_test_facts(context): context['test_known_work']=self.known_work();return original_run(context)
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ,{},clear=True))
                stack.enter_context(patch.object(Path,'exists',lambda path:False if str(path) in cold else originals_exists(path)))
                stack.enter_context(patch.object(legacy.runtime,'host_identity',return_value='rbacc123a1'))
                stack.enter_context(patch.object(legacy.runtime,'assert_inner_namespace'))
                stack.enter_context(patch.object(legacy.os,'readlink',side_effect=lambda path:owner['inner_namespaces'][path.rsplit('/',1)[-1]]))
                stack.enter_context(patch.object(legacy.business,'command',return_value='c'*40))
                stack.enter_context(patch.object(legacy.runtime,'command',side_effect=cmd))
                stack.enter_context(patch.object(legacy,'verified_baseline',return_value=baseline_lock))
                stack.enter_context(patch.object(legacy.runtime,'trusted_host_helper',return_value=(SimpleNamespace(install=lambda *a,**k:{'exit_code':0},configure_retained_capability=lambda *a,**k:{}),Path('/approved/host.py'))))
                stack.enter_context(patch.object(legacy.runtime,'bound_entrypoints',return_value={'targets':self.targets(),'sha256':'1'*64}))
                stack.enter_context(patch.object(legacy,'old_sourcebuild_inputs',return_value=source))
                stack.enter_context(patch.object(legacy,'verify_native_platform',return_value=native))
                versions=iter(['v6.12.0-release','v6.13.0-release'])
                stack.enter_context(patch.object(legacy.runtime,'http_json',side_effect=lambda *a,**k:{'data':{'bean':{'version':{'value':next(versions)}}}}))
                stack.enter_context(patch.object(legacy.runtime,'container_node_ip',return_value='10.0.0.2'))
                stack.enter_context(patch.object(legacy.mq_retention,'capture',return_value={'snapshot':'original'}))
                stack.enter_context(patch.object(legacy.mq_retention,'verify',return_value={'retained':True}))
                stack.enter_context(patch.object(legacy,'retained_broker_routes',return_value={'mq_service_uid':'original-service'}))
                stack.enter_context(patch.object(legacy,'import_archives'))
                stack.enter_context(patch.object(legacy.business,'local_image_inventory',side_effect=lambda ref,arch:{'reference':source['buildkit']['reference'] if ref==source['buildkit']['configured_reference'] else ref}))
                stack.enter_context(patch.object(legacy,'seed_independent_base',return_value={'reference':source['app_base']['reference']}))
                stack.enter_context(patch.object(legacy,'verify_source_manifest',side_effect=lambda inputs,observed:observed))
                stack.enter_context(patch.object(legacy,'observe_old_handlers',return_value={'active':0,'observed_at_ms':1}))
                from contextlib import nullcontext
                stack.enter_context(patch.object(legacy.business,'business_servers',side_effect=lambda *a:nullcontext([])))
                stack.enter_context(patch.object(legacy,'Actor',FakeActor))
                import network_probe
                stack.enter_context(patch.object(network_probe,'run',return_value={'complete':True}))
                restore=SimpleNamespace(PrivateRestorePoint=Point,capture_restore_point=lambda c:Point(),restore_and_verify=lambda c,p:{'rollback_passed':True})
                stack.enter_context(patch.dict('sys.modules',{'restore_journey':restore}))
                stack.enter_context(patch.object(legacy.runtime,'package_metadata',return_value={'assets':[{'name':'offline-packages/rainbond-images-amd64.tar.zst','sha256':'a'*64,'bytes':1}]}))
                stack.enter_context(patch.object(legacy,'build_host_journey',return_value={}))
                stack.enter_context(patch.object(legacy,'configure_capability',return_value={'ready':False}))
                stack.enter_context(patch.object(legacy.business,'resolve_buildkit_configuration',return_value={'reference':'inside/new'}))
                stack.enter_context(patch.object(legacy,'run_legacy',side_effect=with_owned_test_facts))
                value=legacy.run(current,'amd64',expected,root/'evidence',environment=env,assets=assets,entrypoints={},
                                 business_context={'private_root':str(private)},ownership=owner)
            self.assertTrue(value['scenario_ready'], value)
            self.assertEqual(value['legacy_claims'],dict.fromkeys(legacy.CLAIMS,False))
            for key in legacy.BINDINGS:self.assertEqual(value[key],expected[key])
            value['child_exit_code']=0 # The successful driver exit is a separate measured boundary.
            bindings={key:expected[key] for key in legacy.BINDINGS}
            composition.validate_scope(value,'controlled-official612',composition.LEGACY_CHECKS,bindings,'amd64',producer)
    def test_rollout_requires_observed_generation_and_all_real_replicas(self):
        deployment = {'metadata': {'generation': 2}, 'spec': {'replicas': 2},
                      'status': {'observedGeneration': 2, 'replicas': 2, 'updatedReplicas': 2, 'readyReplicas': 2, 'availableReplicas': 2}}
        self.assertTrue(legacy.workload_ready(deployment, 'deployment'))
        for field in ('observedGeneration', 'replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'):
            changed = copy.deepcopy(deployment); changed['status'][field] = 1
            with self.subTest(field=field): self.assertFalse(legacy.workload_ready(changed, 'deployment'))
        changed = copy.deepcopy(deployment); changed['spec']['replicas'] = 0
        self.assertFalse(legacy.workload_ready(changed, 'deployment'))
        daemon = {'metadata': {'generation': 2}, 'status': {'observedGeneration': 2, 'desiredNumberScheduled': 1,
                  'currentNumberScheduled': 1, 'updatedNumberScheduled': 1, 'numberReady': 1, 'numberAvailable': 1, 'numberUnavailable': 0}}
        self.assertTrue(legacy.workload_ready(daemon, 'daemonset'))
        daemon['status']['updatedNumberScheduled'] = 0
        self.assertFalse(legacy.workload_ready(daemon, 'daemonset'))
    def test_partial_failure_keeps_all_scope_checks_false_and_does_not_write_existing_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary).resolve()
            (output / 'existing.json').write_text('{}')
            before = sorted(path.name for path in output.iterdir())
            result = legacy.run_legacy({'environment': {}, 'architecture': 'amd64', 'expected': {}, 'output': str(output)})
            self.assertEqual(result['scenario'], 'controlled-official612')
            self.assertEqual(result['network_isolation_basis'], 'docker_internal+readonly_pod_probes')
            for field in ('scenario_ready', 'upgrade_passed', 'rollback_passed', 'network_isolated', 'cold_cache',
                          'old_work_completed', 'old_mq_new_business_compatible', 'mq_process_retained'):
                self.assertIs(result[field], False, field)
            self.assertEqual(sorted(path.name for path in output.iterdir()), before)

    def test_actual_driver_identity_binds_run_attempt_and_unique_nonce_exactly(self):
        env = {'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1'}
        value = {**self.isolation(), 'run_id': 123, 'run_attempt': 1, 'owner': 'rbacc123a1-abcdef123456'}
        legacy.validate_isolation(value, env)
        for changed in (dict(value, run_attempt=10), dict(value, owner='rbacc123a10-abcdef123456'),
                        dict(value, owner='rbacc123a1'), dict(value, run_id=True),
                        dict(value, scope_owner='rbacc123a1-123456abcdef')):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                legacy.validate_isolation(changed, env)
    def targets(self):
        return {role: 'registry.internal/' + role + ':v6.13.0-release@sha256:' + str(index) * 64
                for index, role in enumerate(('rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker'), 1)}

    def isolation(self):
        return {'schema_version': 1, 'kind': 'rainbond-controlled612-isolation', 'source': 'owned-driver-inspection',
                'container_id': 'a' * 64, 'network_id': 'b' * 64,
                'internal_network': True, 'published_ports': [], 'actor_container_ids': ['a' * 64],
                'outer_namespaces': {'net': 'net:[101]', 'pid': 'pid:[102]', 'mnt': 'mnt:[103]', 'cgroup': 'cgroup:[104]'},
                'inner_namespaces': {'net': 'net:[201]', 'pid': 'pid:[202]', 'mnt': 'mnt:[203]', 'cgroup': 'cgroup:[204]'}}

    def known_work(self):
        return {'kind': 'rainbond-known-harness-work', 'scope_owner': 'controlled612-fixture-run',
                'submissions_blocked': True, 'actor_writes_blocked': True, 'all_known_requests_terminal': True,
                'requests': [{'event_id': 'accepted-a', 'service_id': 'synthetic-python', 'build_version': '100', 'status': 'success'}],
                'jobs': [{'uid': 'actual-old-build-pod-a', 'status': 'Succeeded'}],
                'unknown_queues_observed': False, 'legacy_mq_empty_claimed': False, 'old_messages_new_freeze_claimed': False}

    def test_targets_are_exactly_four_pinned_roles_and_never_trim_mq(self):
        value = self.targets()
        original = copy.deepcopy(value)
        legacy.validate_targets(value)
        self.assertEqual(value, original)
        cases = [dict(value, **{'rbd-mq': 'registry.internal/rbd-mq:v6.13.0-release@sha256:' + 'a' * 64}),
                 {name: ref for name, ref in value.items() if name != 'rbd-worker'},
                 dict(value, **{'unexpected': value['rbd-api']}),
                 dict(value, **{'rbd-api': 'registry.internal/rbd-api:v6.13.0-release'}),
                 dict(value, **{'rbd-api': 'registry.internal/rbd-api@sha256:' + 'a' * 63}),
                 {}, None, [], {'rbd-api': 123}]
        for changed in cases:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                legacy.validate_targets(changed)

    def test_targets_reject_transport_credentials_and_whitespace(self):
        for reference in ('https://user:synthetic@registry.internal/rbd-api@sha256:' + 'a' * 64,
                          ' registry.internal/rbd-api@sha256:' + 'a' * 64,
                          'registry.internal/rbd-api@sha256:' + 'a' * 64 + '\n'):
            value = self.targets()
            value['rbd-api'] = reference
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                legacy.validate_targets(value)

    def test_single_actor_private_isolation_accepts_distinct_real_namespace_shapes(self):
        value = self.isolation()
        original = copy.deepcopy(value)
        legacy.validate_isolation(value)
        self.assertEqual(value, original)

    def test_published_ports_external_actors_and_untrusted_isolation_sources_reject(self):
        cases = [dict(self.isolation(), source='manual'),
                 dict(self.isolation(), internal_network=False),
                 dict(self.isolation(), internal_network=1),
                 dict(self.isolation(), published_ports=[{'HostPort': '7070'}]),
                 dict(self.isolation(), actor_container_ids=['a' * 64, 'c' * 64]),
                 dict(self.isolation(), actor_container_ids=['a' * 64, 'a' * 64]),
                 dict(self.isolation(), actor_container_ids=['c' * 64]),
                 dict(self.isolation(), actor_container_ids=[]),
                 dict(self.isolation(), container_id='partial'),
                 dict(self.isolation(), network_id='partial'),
                 dict(self.isolation(), schema_version=True)]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                legacy.validate_isolation(value)

    def test_all_four_inner_namespaces_must_differ_and_be_observed(self):
        for kind in ('net', 'pid', 'mnt', 'cgroup'):
            value = self.isolation()
            value['inner_namespaces'][kind] = value['outer_namespaces'][kind]
            with self.subTest(kind=kind, changed='same'), self.assertRaises(ValueError):
                legacy.validate_isolation(value)
            value = self.isolation()
            value['inner_namespaces'].pop(kind)
            with self.subTest(kind=kind, changed='absent'), self.assertRaises(ValueError):
                legacy.validate_isolation(value)
            value = self.isolation()
            value['inner_namespaces'][kind] = 'manual-observation'
            with self.subTest(kind=kind, changed='invalid'), self.assertRaises(ValueError):
                legacy.validate_isolation(value)

    def test_closed_finite_known_work_is_valid_without_any_queue_empty_claim(self):
        value = self.known_work()
        original = copy.deepcopy(value)
        legacy.validate_known_work(value)
        self.assertEqual(value, original)

    def test_known_jobs_allow_observed_pod_and_internal_success_case_without_relaxing_requests(self):
        for state in ('Succeeded', 'succeeded'):
            value = self.known_work()
            value['jobs'][0]['status'] = state
            legacy.validate_known_work(value)
        value = self.known_work()
        value['requests'][0]['status'] = 'Succeeded'
        with self.assertRaises(ValueError):
            legacy.validate_known_work(value)

    def test_open_actions_nonterminal_requests_or_jobs_cannot_authorize_migration(self):
        changes = [lambda v: v.update(submissions_blocked=False),
                   lambda v: v.update(actor_writes_blocked=False),
                   lambda v: v.update(all_known_requests_terminal=False),
                   lambda v: v.update(all_known_requests_terminal=1),
                   lambda v: v.update(scope_owner=''),
                   lambda v: v['requests'][0].update(status='pending'),
                   lambda v: v['requests'][0].update(status='failure'),
                   lambda v: v['jobs'][0].update(status='Running'),
                   lambda v: v['jobs'][0].update(status='Failed'),
                   lambda v: v.update(requests=[]),
                   lambda v: v.update(jobs=[])]
        for change in changes:
            value = self.known_work()
            change(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                legacy.validate_known_work(value)

    def test_request_identity_cannot_be_missing_or_reused_to_close_work(self):
        for key in ('event_id', 'service_id', 'build_version'):
            value = self.known_work()
            value['requests'][0].pop(key)
            with self.subTest(key=key), self.assertRaises(ValueError):
                legacy.validate_known_work(value)
        value = self.known_work()
        value['requests'].append(copy.deepcopy(value['requests'][0]))
        with self.assertRaises(ValueError):
            legacy.validate_known_work(value)
        value = self.known_work()
        value['jobs'].append(copy.deepcopy(value['jobs'][0]))
        with self.assertRaises(ValueError):
            legacy.validate_known_work(value)

    def test_known_work_never_claims_unknown_queue_drain_or_old_message_freezing(self):
        for claim in ('unknown_queues_observed', 'legacy_mq_empty_claimed', 'old_messages_new_freeze_claimed'):
            for state in (True, 0, 'false', None):
                value = self.known_work()
                value[claim] = state
                with self.subTest(claim=claim, state=state), self.assertRaises(ValueError):
                    legacy.validate_known_work(value)
            value = self.known_work()
            value.pop(claim)
            with self.subTest(claim=claim, state='missing'), self.assertRaises(ValueError):
                legacy.validate_known_work(value)
        value = self.known_work()
        value['legacy_queued_request_count'] = 0
        with self.assertRaises(ValueError):
            legacy.validate_known_work(value)


class LegacyTransportBoundaryTests(unittest.TestCase):
    """Small synthetic transports exercise real byte/hash and filesystem guards."""

    @staticmethod
    def body(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()

    @staticmethod
    def digest(value):
        return 'sha256:' + legacy.hashlib.sha256(value).hexdigest()

    class Response(io.BytesIO):
        def __init__(self, status=200, body=b'', headers=None):
            super().__init__(body); self.status=status; self.headers=headers or {}

    def seed_fixture(self, root, *, fault=None, indexed=False, cached=False):
        config=self.body({'os':'linux','architecture':'amd64' if fault=='architecture' else 'arm64'})
        layer=b'original-small-layer';config_id=self.digest(config);layer_id=self.digest(layer)
        media='unsupported/manifest' if fault=='media' else 'application/vnd.docker.distribution.manifest.v2+json'
        manifest=self.body({'schemaVersion':2,'mediaType':media,'config':{'digest':config_id,'size':len(config)},
                            'layers':[{'digest':layer_id,'size':len(layer)}]})
        native=self.digest(manifest);origin=native;blobs={config_id:config,layer_id:layer,native:manifest}
        if indexed:
            children=[{'digest':native,'platform':{'architecture':'arm64','os':'linux'}}]
            if fault=='ambiguous-index':children.append(copy.deepcopy(children[0]))
            index=self.body({'schemaVersion':2,'manifests':children});origin=self.digest(index);blobs[origin]=index
        context={'architecture':'arm64','private_root':str(root),'ownership':{'container_id':'a'*64}}
        inputs={'app_base':{'reference':'outside.example/python@'+origin}}
        calls=[];uploaded=[]
        def kc(*args):
            if 'exec' in args:return 'goodrain.me\n\n\n'
            self.assertIn('get',args)
            return json.dumps({'metadata':{'uid':'original-registry'},'spec':{'clusterIP':'10.43.0.12','ports':[{'port':5000}]}})
        context['kc']=kc
        def ctr(argv,**kwargs):
            self.assertEqual(argv[-3:-1],['content','get'])
            raw=blobs[argv[-1]]
            return raw+b'changed' if fault=='content-hash' and argv[-1]==origin else raw
        def copy_blob(argv,**kwargs):
            raw=blobs[argv[-1]]
            kwargs['stdout'].write(raw+b'changed' if fault=='blob-hash' else raw)
            return SimpleNamespace(returncode=0)
        owner=self
        class Opener:
            def open(self,request,timeout):
                url=request.full_url;method=request.get_method();calls.append((method,url))
                owner.assertTrue(url.startswith('http://10.43.0.12:5000/v2/'))
                owner.assertFalse(any(name.lower()=='authorization' for name in request.headers))
                if method=='HEAD':
                    if fault=='registry-denied':raise legacy.urllib.error.HTTPError(url,401,'fixture denied',{},io.BytesIO())
                    if cached:return owner.Response(200)
                    raise legacy.urllib.error.HTTPError(url,404,'fixture missing',{},io.BytesIO())
                if method=='POST':
                    prefix=url.split('/blobs/uploads/')[0]
                    location=prefix+'/blobs/uploads/fixture?state=fixture'
                    if fault=='upload-path':location='http://elsewhere.invalid/v2/other/blobs/uploads/fixture'
                    return owner.Response(202,headers={'Location':location})
                if method=='PUT' and '/blobs/uploads/' in url:
                    raw=request.data.read();uploaded.append(raw)
                    owner.assertEqual(int(request.get_header('Content-length')),len(raw))
                    return owner.Response(201)
                if method=='PUT':owner.assertEqual(request.data,manifest);return owner.Response(201)
                return owner.Response(200,manifest+b'changed' if fault=='manifest-hash' else manifest)
        return context,inputs,ctr,copy_blob,Opener(),calls,uploaded,native,config_id

    def test_native_and_indexed_base_seed_push_only_original_bytes_to_existing_registry(self):
        for indexed,cached in ((False,False),(True,False),(False,True)):
            with self.subTest(indexed=indexed,cached=cached),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve();context,inputs,ctr,copy_blob,opener,calls,uploaded,native,config_id=self.seed_fixture(root,indexed=indexed,cached=cached)
                with patch.object(legacy.business,'command',side_effect=ctr), \
                     patch.object(legacy.subprocess,'run',side_effect=copy_blob) as copied, \
                     patch.object(legacy.urllib.request,'build_opener',return_value=opener):
                    result=legacy.seed_independent_base(context,inputs)
                self.assertEqual(result['native_manifest_digest'],native)
                self.assertEqual(result['config_digest'],config_id)
                self.assertTrue(result['manifest_bytes_preserved'])
                self.assertFalse(result['new_identity_generated']);self.assertFalse(result['current_cnb_environment_used'])
                self.assertEqual(result['origin_reference'],inputs['app_base']['reference'])
                self.assertEqual(result['reference'],'goodrain.me/controlled612-base-aaaaaaaaaaaa@'+native)
                self.assertEqual(len(uploaded),0 if cached else 2)
                self.assertEqual(copied.call_count,0 if cached else 2)
                self.assertEqual(list(root.iterdir()),[])

    def test_corrupt_content_blobs_upload_locations_native_arch_and_registry_fail_closed(self):
        for fault in ('content-hash','blob-hash','upload-path','architecture','media','registry-denied','manifest-hash','ambiguous-index'):
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve();context,inputs,ctr,copy_blob,opener,calls,uploaded,_,_=self.seed_fixture(root,fault=fault,indexed=fault=='ambiguous-index')
                with patch.object(legacy.business,'command',side_effect=ctr), \
                     patch.object(legacy.subprocess,'run',side_effect=copy_blob), \
                     patch.object(legacy.urllib.request,'build_opener',return_value=opener),self.assertRaises(ValueError):
                    legacy.seed_independent_base(context,inputs)
                self.assertEqual(list(root.iterdir()),[])
                if fault in ('content-hash','architecture','ambiguous-index'):self.assertFalse(calls)

    def registry_fixture(self, *, fault=None):
        manifest=self.body({'schemaVersion':2,'fixture':'original-pushed-image'})
        checksum=self.digest(manifest);calls=[];reads=[]
        actor=SimpleNamespace(request=lambda operation:{'reference':'goodrain.me/synthetic@'+checksum,
                              'namespace':'synthetic-team','image_pull_secrets':['empty-public-fixture']})
        def kc(*args):
            reads.append(args);kind=args[args.index('get')+1]
            if kind=='service':return json.dumps({'metadata':{'uid':'registry-uid'},'spec':{
                'clusterIP':'8.8.8.8' if fault=='outside' else '10.43.0.12','ports':[{'port':5000}]}})
            if kind=='endpoints':return json.dumps({'subsets':[] if fault=='no-endpoints' else [{'addresses':[{'ip':'10.42.0.1'}]}]})
            return json.dumps({'data':{}})
        owner=self
        class Opener:
            def open(self,request,timeout):
                calls.append(request.full_url)
                owner.assertTrue(request.full_url.startswith('http://10.43.0.12:5000/v2/'))
                if fault=='transport':raise legacy.urllib.error.URLError('PRIVATE_TRANSPORT_CANARY')
                if request.full_url.endswith('/v2/'):return owner.Response(200)
                return owner.Response(200,manifest+b'changed' if fault=='hash' else manifest)
        return {'kc':kc},actor,Opener(),calls,reads,checksum

    def test_registry_verification_reads_original_endpoint_and_exact_manifest_without_public_auth(self):
        context,actor,opener,calls,reads,checksum=self.registry_fixture()
        with patch.object(legacy.urllib.request,'build_opener',return_value=opener):result=legacy.registry_observer(context,actor)
        self.assertEqual(result['manifest_digest'],checksum);self.assertTrue(result['manifest_verified'])
        self.assertEqual(result['service_uid'],'registry-uid');self.assertEqual(len(calls),2)
        self.assertEqual([args[args.index('get')+1] for args in reads],['service','endpoints','secret'])
        self.assertNotIn('auth',json.dumps(result).lower())

    def test_registry_unavailable_or_wrong_manifest_never_authorizes_restore_and_hides_transport(self):
        for fault in ('outside','no-endpoints','hash','transport'):
            with self.subTest(fault=fault):
                context,actor,opener,calls,_,_=self.registry_fixture(fault=fault)
                with patch.object(legacy.urllib.request,'build_opener',return_value=opener),self.assertRaises(ValueError) as failure:
                    legacy.registry_observer(context,actor)
                self.assertNotIn('PRIVATE_TRANSPORT_CANARY',str(failure.exception))

    def handler_fixture(self, *, fault=None):
        image='legacy.example/rbd-chaos:v6.12.0-release';image_id='containerd://sha256:'+'a'*64
        pod={'metadata':{'uid':'original-chaos','name':'rbd-chaos-fixture'},'spec':{'containers':[
            {'name':'rbd-chaos','image':image,'ports':[{'name':'metrics','containerPort':9998}]}]},
            'status':{'containerStatuses':[{'name':'rbd-chaos','ready':True,'imageID':image_id}]}}
        before={'completed_work':[{'roles_used':[{'component':'rbd-chaos','uid':'original-chaos','imageID':image_id}]}],
                'accepted_work':[{'event_id':'old-accepted'}]}
        calls=[];count={'metric':0,'pod':0}
        def kc(*args):
            calls.append(args);self.assertIn('get',args)
            if '--raw' in args:
                count['metric']+=1
                if fault=='missing-metric':return 'different_metric 0\n'
                return 'builder_exporter_builder_current_concurrent_task '+('1' if count['metric']==1 or fault=='busy' else '0')+'\n'
            kind=args[args.index('get')+1]
            if kind=='service':return json.dumps({'spec':{'ports':[{'targetPort':'unresolved'},{'targetPort':0},{'targetPort':'metrics'}]}})
            count['pod']+=1;observed=copy.deepcopy(pod)
            if fault=='uid':observed['metadata']['uid']='replacement'
            if fault=='image' and count['pod']>1:observed['status']['containerStatuses'][0]['imageID']='replacement'
            if fault=='deleting':observed['metadata']['deletionTimestamp']='2026-12-10T00:00:00Z'
            return json.dumps({'items':[observed]})
        return {'kc':kc,'owner':'rbacc123a1-aaaaaaaaaaaa'},before,calls,count

    def test_known_handler_busy_to_zero_is_readonly_and_brackets_the_original_pod(self):
        context,before,calls,count=self.handler_fixture()
        with patch.object(legacy.time,'sleep') as sleep:result=legacy.observe_old_handlers(context,before)
        self.assertEqual(count['metric'],2);self.assertGreaterEqual(count['pod'],3)
        self.assertEqual(result['known_request_ids'],['old-accepted']);self.assertEqual(result['active'],0)
        self.assertEqual(result['metrics_sha256'],legacy.hashlib.sha256(b'builder_exporter_builder_current_concurrent_task 0\n').hexdigest())
        self.assertTrue(all(result[name] is False for name in legacy.CLAIMS));sleep.assert_called_once_with(1)
        self.assertTrue(all('dequeue' not in str(args) and 'topics' not in str(args) for args in calls))

    def test_missing_original_handler_proof_or_nonzero_deadline_cannot_claim_closure(self):
        for fault in ('missing-metric','uid','image','deleting','busy'):
            with self.subTest(fault=fault):
                context,before,_,_=self.handler_fixture(fault=fault)
                with patch.object(legacy.time,'sleep'),self.assertRaises(ValueError):legacy.observe_old_handlers(context,before,timeout=0 if fault=='busy' else 1)

    def native_fixture(self, *, current=False, fault=None):
        documents={};graph={};targets={}
        for component,role in {'rbd-api':'rbd-api','rbd-app-ui':'rainbond','rbd-chaos':'rbd-chaos','rbd-worker':'rbd-worker'}.items():
            tag='inside.example/'+role+':v6.12.0-release';native=self.digest(role.encode());config=self.digest((role+'config').encode());index=self.digest((role+'index').encode())
            image=tag+'@'+index if current else tag;targets[component]=image
            graph[role if current else tag]={'children':{'arm64':tag+'@'+native},'configs':{'arm64':config}} if current else {'index_digest':index,'manifest_digest':native,'config_digest':config}
            kind='daemonset' if component=='rbd-chaos' else 'deployment'
            status={'observedGeneration':2,'desiredNumberScheduled':1,'currentNumberScheduled':1,'updatedNumberScheduled':1,'numberReady':1,'numberAvailable':1} if kind=='daemonset' else {'observedGeneration':2,'replicas':1,'updatedReplicas':1,'readyReplicas':1,'availableReplicas':1}
            documents[(component,'rbdcomponent')]={'metadata':{'uid':component+'-cr'},'spec':{'image':image}}
            container={'name':component,'image':image}
            documents[(component,kind)]={'metadata':{'generation':2},'spec':{'replicas':1,'selector':{'matchLabels':{'app':component}},'template':{'spec':{'containers':[container]}}},'status':status}
            documents[(component,'pods')]={'items':[{'metadata':{'uid':component+'-pod'},'spec':{'containers':[container]},'status':{'containerStatuses':[{'name':component,'ready':True,'imageID':'docker-pullable://inside.example/'+role+'@'+native}]}}]}
        if fault=='native':documents[('rbd-api','pods')]['items'][0]['status']['containerStatuses'][0]['imageID']='containerd://sha256:'+'f'*64
        if fault=='missing':documents[('rbd-api','pods')]['items']=[]
        if fault=='stale':documents[('rbd-api','deployment')]['status']['observedGeneration']=1
        if fault=='old-image':documents[('rbd-api','pods')]['items'][0]['spec']['containers']=[{'name':'rbd-api','image':'old:tag'}]
        def kc(*args):
            kind=args[args.index('get')+1]
            component=args[args.index('-l')+1].split('=')[1] if kind=='pods' else args[args.index('get')+2]
            return json.dumps(documents[(component,kind)])
        return kc,graph,targets

    def test_original_and_current_native_graphs_require_all_real_ready_targets(self):
        for current in (False,True):
            kc,graph,targets=self.native_fixture(current=current)
            result=legacy.verify_native_platform(kc,graph,'arm64',targets if current else None)
            self.assertEqual({row['component'] for row in result},set(legacy.ROLES))
            self.assertTrue(all(row['ready'] is True for row in result))
        for fault in ('native','missing','stale','old-image'):
            with self.subTest(fault=fault):
                kc,graph,targets=self.native_fixture(current=True,fault=fault)
                with self.assertRaises(ValueError):legacy.verify_native_platform(kc,graph,'arm64',targets)

    def broker_fixture(self, *, fault=None):
        pods=[]
        for component in ('rbd-api','rbd-chaos','rbd-worker'):
            container={'name':component,'image':'inside.example/'+component+':v6.13.0-release'}
            if component=='rbd-api':container.update(command=['sh','-c',component+' --mq-api=http://$(MQ_HOST):6300'],env=[{'name':'MQ_HOST','value':'rbd-mq'}])
            if component=='rbd-chaos':container['args']=['--mq-api','http://rbd-mq:6300']
            pods.append({'metadata':{'uid':component+'-pod'},'spec':{'containers':[container]},
                         'status':{'containerStatuses':[{'name':component,'ready':True,'imageID':'containerd://sha256:'+'a'*64}]}})
        if fault=='external':pods[1]['spec']['containers'][0]['args']=['--mq-api','http://external.invalid:6300']
        if fault=='ambiguous':pods[1]['spec']['containers'][0]['args']=['--mq-api','http://rbd-mq:6300','--mq-api=http://rbd-mq:6300']
        if fault=='unresolved':pods[0]['spec']['containers'][0].pop('env')
        original={'pods':[{'uid':'original-mq'}]};calls=[]
        def kc(*args):
            calls.append(args);self.assertIn('get',args);kind=args[args.index('get')+1]
            if kind=='service':return json.dumps({'metadata':{'uid':'original-service'},'spec':{'clusterIP':'10.43.0.13','ports':[{'port':6300}]}})
            if kind=='endpoints':return json.dumps({'subsets':[{'addresses':[{'targetRef':{'uid':'replacement-mq' if fault=='endpoint' else 'original-mq'}}]}]})
            return json.dumps({'items':pods})
        return {'kc':kc},original,calls

    def test_effective_core_routes_use_only_the_actual_original_broker_endpoints(self):
        context,original,calls=self.broker_fixture()
        source='flags.StringVar(&sc.MQAPI, "mq-api", "http://rbd-mq:6300", "MQ")'
        with patch.object(legacy.business,'command',return_value=source):result=legacy.retained_broker_routes(context,original,'a'*40)
        self.assertEqual(result['ready_endpoint_pod_uids'],['original-mq']);self.assertFalse(result['queue_contents_read'])
        self.assertEqual(len(result['clients']),3)
        self.assertEqual([row['source'] for row in result['clients']],['explicit-arg','explicit-arg','fixed-core-default'])
        self.assertTrue(all('dequeue' not in str(args) for args in calls))
        for fault in ('external','ambiguous','unresolved','endpoint'):
            with self.subTest(fault=fault):
                context,original,_=self.broker_fixture(fault=fault)
                with patch.object(legacy.business,'command',return_value=source),self.assertRaises(ValueError):
                    legacy.retained_broker_routes(context,original,'a'*40)

    def test_actor_starts_only_the_source_bound_pinned_script_and_private_context(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve();private=root/'actor'
            context={'business_context':{'private_root':str(root),'session_file':str(root/'session.json')},
                'expected':{'source_commits':{'rainbond':'a'*40}},'output':str(root/'evidence'),
                'node_ip':'10.42.0.2','kubeconfig':str(root/'inner-kubeconfig'),'owner':'rbacc123a1-aaaaaaaaaaaa',
                'baseline_sourcebuild':{},'baseline_lock':{'value':{'architectures':{'arm64':{'platform_archive':{'images':{}}}}}},
                'architecture':'arm64','ownership':{'cluster_uid':'original-cluster'},'environment':{'PATH':'/usr/bin','PRIVATE_TRANSPORT_CANARY':'private'}}
            actor=legacy.Actor(context,private);script=(Path(legacy.ROOT)/'harness/controlled-612.mjs').read_bytes()
            process=SimpleNamespace(poll=lambda:None)
            with patch.object(legacy.business,'command',return_value=script), \
                 patch.object(legacy.subprocess,'Popen',return_value=process) as spawned, \
                 patch.object(actor,'wait_file',return_value={'old_ready':True}) as wait:
                self.assertEqual(actor.start(),{'old_ready':True})
            self.assertEqual((private/'context.json').stat().st_mode&0o777,0o600)
            self.assertEqual(private.stat().st_mode&0o777,0o700)
            self.assertNotIn('PRIVATE_TRANSPORT_CANARY',spawned.call_args.kwargs['env'])
            self.assertEqual(spawned.call_args.kwargs['env']['BUSINESS_RUN_MODE'],'controlled-612')
            wait.assert_called_once_with(private/'old-ready.json',1800)
            second=legacy.Actor(context,root/'other-actor')
            with patch.object(legacy.business,'command',return_value=b'changed source'), \
                 patch.object(legacy.subprocess,'Popen') as forbidden,self.assertRaises(ValueError):second.start()
            forbidden.assert_not_called()

    def test_actor_response_binds_actual_sequence_owner_and_success_before_returning(self):
        for fault in (None,'sequence','owner','success'):
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as temporary:
                private=Path(temporary).resolve();owner='rbacc123a1-aaaaaaaaaaaa';actor=legacy.Actor({'owner':owner},private)
                def response(file,timeout):
                    value={'sequence':actor.sequence,'owner':owner,'success':True,'value':{'actual_reply':True}}
                    if fault=='sequence':value['sequence']+=1
                    if fault=='owner':value['owner']='other-actor'
                    if fault=='success':value['success']=False
                    return value
                with patch.object(actor,'wait_file',side_effect=response):
                    if fault is None:self.assertEqual(actor.request('known-work'),{'actual_reply':True})
                    else:
                        with self.assertRaises(ValueError):actor.request('known-work')
                command=json.loads((private/'command.json').read_bytes())
                self.assertEqual(command,{'sequence':1,'owner':owner,'operation':'known-work'})
                self.assertEqual((private/'command.json').stat().st_mode&0o777,0o600)

    def test_actor_wait_and_cleanup_never_leave_a_timed_out_owned_process_running(self):
        with tempfile.TemporaryDirectory() as temporary:
            private=Path(temporary).resolve();actor=legacy.Actor({'owner':'rbacc123a1-aaaaaaaaaaaa'},private)
            path=private/'actual.json';path.write_text('{"observed":true}')
            actor.process=SimpleNamespace(poll=lambda:None)
            self.assertEqual(actor.wait_file(path,1),{'observed':True})
            actor.process=SimpleNamespace(poll=lambda:1)
            with self.assertRaises(ValueError):actor.wait_file(private/'absent.json',1)
            with patch.object(legacy.time,'monotonic',side_effect=[0,1]),self.assertRaises(ValueError):
                actor.wait_file(private/'absent.json',0)
            class Process:
                waits=0;killed=False
                def poll(self):return None
                def wait(self,timeout=None):
                    self.waits+=1
                    if self.waits==1:raise legacy.subprocess.TimeoutExpired('synthetic-actor',30)
                    return 0
                def kill(self):self.killed=True
            process=Process();actor.process=process
            with patch.object(actor,'request',return_value={'finished':True}) as finish:actor.close()
            finish.assert_called_once_with('finish');self.assertTrue(process.killed);self.assertEqual(process.waits,2)


if __name__ == '__main__':
    unittest.main()

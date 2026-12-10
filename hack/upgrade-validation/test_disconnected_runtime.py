import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('disconnected_runtime', Path(__file__).with_name('disconnected_runtime.py'))
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


# capability_id: rainbond.upgrade-validation.disconnected-runtime-boundaries
class RuntimeBoundaryTests(unittest.TestCase):
    def test_fence_refuses_outer_or_unproven_namespace_before_any_rule_change(self):
        with patch.dict(runtime.os.environ, {}, clear=True), patch.object(runtime, 'command') as call:
            with self.assertRaises(ValueError):
                runtime.NetworkFence('rbacc123a1', '192.0.2.10').__enter__()
            call.assert_not_called()
        with patch.dict(runtime.os.environ, {'ACCEPTANCE_CONTAINER_OUTER_NETNS': 'net:[10]'}), \
             patch.object(runtime.Path, 'is_file', return_value=True), patch.object(runtime.os, 'readlink', return_value='net:[10]'):
            with self.assertRaises(ValueError):
                runtime.assert_inner_namespace()

    def environment(self, root):
        return {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
                'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_REF': 'refs/heads/main',
                'GITHUB_WORKFLOW_REF': 'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main',
                'RUNNER_TEMP': str(root)}

    def test_developer_and_customer_hosts_cannot_reach_mutating_commands(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for override in ({'RUNNER_ENVIRONMENT': 'self-hosted'}, {'GITHUB_REPOSITORY': 'other/rainbond'},
                             {'GITHUB_REF': 'refs/heads/feature'}, {'GITHUB_RUN_ATTEMPT': '0'}):
                env = {**self.environment(root), **override}
                with self.subTest(override=override), patch.object(runtime, 'command') as call:
                    with self.assertRaises(ValueError):
                        runtime.run(root/'folder', 'arm64', {}, root/'output', environment=env)
                    call.assert_not_called()

    def test_native_architecture_and_linux_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            env = self.environment(Path(temporary))
            for system, machine in [('Darwin', 'arm64'), ('Linux', 'x86_64')]:
                with self.subTest(system=system), patch.object(runtime.platform, 'system', return_value=system), patch.object(runtime.platform, 'machine', return_value=machine):
                    with self.assertRaises(ValueError):
                        runtime.host_identity(env, 'arm64')

    def test_package_and_evidence_must_remain_in_actual_runner_temporary_directory(self):
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as other:
            root=Path(temporary)
            (root/'folder').mkdir()
            with self.assertRaises(ValueError):
                runtime.safe_locations(root/'folder', Path(other)/'out', root)
            (root/'link').symlink_to(root/'folder', target_is_directory=True)
            with self.assertRaises(ValueError):
                runtime.safe_locations(root/'link', root/'out', root)

    def test_missing_complete_asset_closure_blocks_before_host_install_or_firewall_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            (root/'folder').mkdir()
            env=self.environment(root)
            with patch.object(runtime.platform,'system',return_value='Linux'), patch.object(runtime.platform,'machine',return_value='aarch64'), patch.object(runtime,'command') as call:
                result=runtime.run(root/'folder','arm64',{},root/'output',environment=env)
            call.assert_not_called()
            self.assertFalse(result['ready'])
            self.assertFalse(result['platform_deployed'])
            self.assertEqual(result['blocked_reason'],'acceptance_assets_failed')
            self.assertTrue((root/'output/runtime-result.json').is_file())

    def test_materialized_asset_envelope_is_consumed_and_top_level_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            folder=root/'current'
            folder.mkdir()
            expected={'version':'v6.13.0-release','source_commits':{'rainbond':'a'*40}}
            materialized={name:'present' for name in ('baseline_folder','environment_a','environment_b','fixture_root','mirror_sources','platform','public_trust','bootstrap_blueprint')}
            materialized['bootstrap_blueprint_sha256']='d'*64
            materialized.update(current_folder=str(folder),current_sums_sha256='b'*64,baseline_sums_sha256='c'*64)
            envelope={**expected,'complete':True,'closure_only':True,'platform_deployed':False,'materialized':materialized}
            self.assertEqual(runtime.validated_assets(envelope,folder,expected),materialized)
            with self.assertRaises(ValueError):
                runtime.validated_assets({**envelope,'materialized':{},**materialized},folder,expected)
            with self.assertRaises(ValueError):
                runtime.validated_assets({**envelope,'source_commits':{'rainbond':'d'*40}},folder,expected)

    def test_missing_reviewed_values_cannot_invoke_helm_or_claim_first_upgrade(self):
        with patch.object(runtime,'command') as call:
            with self.assertRaises(ValueError):
                runtime.bootstrap_from_entrypoints(SimpleNamespace(),{}, {}, {},Path('/private'),Path('/kubeconfig'),None)
        call.assert_not_called()


class MeasurementTests(unittest.TestCase):
    def test_online_negative_gate_requires_both_real_cases_and_never_borrows_offline_success(self):
        import online_negative_scenarios
        value = {'ready': True, 'online_negative_cases_passed': True,
                 'required_cases': {key: True for key in online_negative_scenarios.REQUIRED_CASES}}
        self.assertEqual(runtime.validated_online_cases(value), value['required_cases'])
        for changed in ({'ready': False}, {'online_negative_cases_passed': False},
                        {'required_cases': {}}, {'required_cases': {key: True for key in online_negative_scenarios.REQUIRED_CASES[:-1]}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                runtime.validated_online_cases({**value, **changed})

    def test_current_scope_can_complete_without_borrowing_official612_or_restore_work(self):
        import scenario_composition
        value = runtime.empty_result('arm64')
        value.update(platform_deployed=True, network_rules_restored=True,
                     **{name: True for name in scenario_composition.CURRENT_CHECKS})
        runtime.finish_current_scope(value)
        self.assertTrue(value['scenario_ready'])
        self.assertFalse(value['ready'])
        self.assertEqual(value['missing_checks'], ['upgrade_passed', 'rollback_passed'])
        self.assertEqual(value['scenario_missing_checks'], [])
        for name in (*scenario_composition.CURRENT_CHECKS, 'network_rules_restored'):
            altered = dict(value); altered[name] = False
            runtime.finish_current_scope(altered)
            self.assertFalse(altered['scenario_ready'], name)
        value['blocked_reason'] = 'actual-stage-failed'
        runtime.finish_current_scope(value)
        self.assertFalse(value['scenario_ready'])

    def test_cni_accept_before_fence_is_rejected_even_when_own_jump_still_exists(self):
        fence = runtime.NetworkFence('rbacc123a1', '192.0.2.10')
        fence.created = ['iptables', 'ip6tables']
        def command(argv, **kwargs):
            if '-S' in argv:
                hook = argv[-1]
                return '-P '+hook+' ACCEPT\n-A '+hook+' -j ACCEPT\n-A '+hook+' -j rbacc123a1\n'
            return ''
        with patch.object(runtime, 'command', side_effect=command):
            with self.assertRaisesRegex(ValueError, 'first effective'):
                fence.verify_priority()

    def test_inner_node_ip_comes_from_validated_carrier_and_actual_interface_not_default_route(self):
        env = {'ACCEPTANCE_CONTAINER_NODE_IP': '172.25.0.2'}
        address = '[{"addr_info":[{"family":"inet","local":"172.25.0.2"}]}]'
        with patch.object(runtime, 'command', return_value=address):
            self.assertEqual(runtime.container_node_ip(env), '172.25.0.2')
            with self.assertRaises(ValueError): runtime.container_node_ip({'ACCEPTANCE_CONTAINER_NODE_IP': '172.25.0.3'})
        with self.assertRaises(ValueError): runtime.container_node_ip({})

    def test_entrypoint_chart_and_feed_are_original_bound_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            ref='registry.example/rbd-api:v6.13.0-release@sha256:'+'a'*64
            mapping={'rbd-api':'rbd-api','rbd-app-ui':'rainbond','rbd-chaos':'rbd-chaos','rbd-worker':'rbd-worker'}
            targets={name:ref.replace('rbd-api:',role+':') for name,role in mapping.items()}
            raw_files={'install.sh':b'original installer','rainbond-6.13.0.tgz':b'original chart','chart.patch':b'',
                       'upgrade-versions.json':json.dumps([{'version':'v6.13.0-release','images':targets}]).encode()}
            expected={'version':'v6.13.0-release','source_commits':{'rainbond':'b'*40},'candidate_producer':{'run_id':1},
                      'producer_file_sha256':'c'*64,'registry_refs':[{'role':mapping[name],'reference':image} for name,image in targets.items()]}
            manifest={'schema_version':1,'kind':'rainbond-release-entrypoints','ready':True,'test_only':False,
                      'version':expected['version'],'source_commits':expected['source_commits'],'producer':expected['candidate_producer'],
                      'producer_file_sha256':expected['producer_file_sha256'],
                      'files':{name:{'sha256':hashlib.sha256(body).hexdigest(),'size':len(body)} for name,body in raw_files.items()}}
            for name,body in raw_files.items():
                (root/name).write_bytes(body)
            raw=json.dumps(manifest).encode()
            (root/'entrypoints.json').write_bytes(raw)
            expected['entrypoints_sha256']=hashlib.sha256(raw).hexdigest()
            bound=runtime.bound_entrypoints({'directory':str(root),'manifest':manifest,'sha256':expected['entrypoints_sha256']},expected)
            self.assertEqual(bound['chart'],root/'rainbond-6.13.0.tgz')
            self.assertEqual(bound['targets'],targets)
            (root/'upgrade-versions.json').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                runtime.bound_entrypoints({'directory':str(root),'manifest':manifest,'sha256':expected['entrypoints_sha256']},expected)

    def test_original_roi_install_and_addon_use_their_actual_distinct_option_names(self):
        with patch.object(runtime,'command') as call:
            runtime.install_platform(Path('/native/folder'), Path('/native/temporary/cluster.yaml'),'a'*64,Path('/candidate/hack/offline-acceptance-assets/host_path.py'),'arm64')
        self.assertEqual(call.call_args_list[0].args[0],['sudo','-n',runtime.sys.executable,Path('/candidate/hack/offline-acceptance-assets/host_path.py'),'install',
            '--folder',Path('/native/folder'),'--architecture','arm64','--cluster-config',Path('/native/temporary/cluster.yaml'),'--sums-sha256','a'*64])
        self.assertEqual(call.call_args_list[1].args[0],['sudo','-n',Path('/native/folder/roi'),'addon','sourcebuild','--config',Path('/native/temporary/cluster.yaml')])

    def test_import_that_implicitly_activates_is_rejected_before_explicit_activation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            archive=root/'a.tar'
            archive.write_bytes(b'fixed archive')
            target='a'*64
            host=SimpleNamespace(upload=lambda *args:{'id':'package-a','kind':'build-environment','manifest_sha256':target},
                                 execute=lambda *args:{'status':'succeeded'}, activate=unittest.mock.Mock())
            client=SimpleNamespace(request=lambda *args:{'can_execute':True,'snapshot_id':target})
            before={'id':'b'*64,'revision':'revision-before','sha256':'c'*64}
            after={'id':target,'revision':'revision-after','sha256':'d'*64}
            environment={'archive':str(archive),'archive_ref':{'sha256':runtime.file_sha(archive)}}
            with patch.object(runtime,'snapshot_state',side_effect=[before,after]):
                with self.assertRaisesRegex(ValueError,'import activated'):
                    runtime.exercise_environment_imports(host,client,None,{'environment_a':environment},root,runtime.empty_result('arm64'))
            host.activate.assert_not_called()

    def test_stored_asset_inventory_and_lock_do_not_claim_global_buildkit_selection(self):
        environment={'lock_sha256':'a'*64,'languages':{'nodejs':[{'version':'24.1.0','default':True}]},
                     'images':{role:'registry.test/'+role+'@sha256:'+digest*64 for role,digest in [('builder','b'),('run','c'),('buildkit','d')]}}
        snapshot={'lock_sha256':environment['lock_sha256'],'languages':environment['languages'],
                  'images':{role:image.replace('registry.test/','goodrain.me/') for role,image in environment['images'].items()}}
        runtime.require_snapshot_inventory({'snapshot':snapshot},environment)
        with self.assertRaises(ValueError):
            runtime.require_snapshot_inventory({'snapshot':{**snapshot,'images':{**snapshot['images'],'buildkit':'goodrain.me/buildkit@sha256:'+'e'*64}}},environment)
        with self.assertRaises(ValueError):
            runtime.require_snapshot_inventory({'snapshot':{**snapshot,'lock_sha256':'f'*64}},environment)

    def test_old_healthy_pods_do_not_prove_candidate_installed(self):
        image='docker.io/rainbond/rbd-api:v6.13.0-release@sha256:'+'a'*64
        images={'rbd-api':{'image':image,'children':{'amd64':image.rsplit('@',1)[0]+'@sha256:'+'b'*64}, 'configs':{'amd64':'sha256:'+'c'*64}}}
        pods={'items':[{'metadata':{'name':'api','uid':'uid'},'spec':{'containers':[{'name':'api','image':image}]},
                        'status':{'phase':'Running','containerStatuses':[{'name':'api','ready':True,'image':image,'imageID':'containerd://sha256:'+'d'*64}]}}]}
        with self.assertRaises(ValueError):
            runtime.pod_evidence(pods, images, 'amd64', required_roles={'rbd-api'})
        pods['items'][0]['status']['containerStatuses'][0]['imageID']='containerd://sha256:'+'c'*64
        actual=runtime.pod_evidence(pods,images,'amd64',required_roles={'rbd-api'})
        self.assertEqual(actual[0]['role'],'rbd-api')
        self.assertTrue(actual[0]['ready'])

    def test_missing_and_terminating_pods_cannot_pass_installation(self):
        with self.assertRaises(ValueError):
            runtime.pod_evidence({'items':[]},{},'arm64',required_roles={'rbd-api'})

    def test_unexecuted_business_checks_remain_false(self):
        result=runtime.empty_result('amd64')
        self.assertFalse(result['ready'])
        self.assertFalse(result['platform_deployed'])
        self.assertEqual(set(result['missing_checks']),set(runtime.CHECKS))
        self.assertTrue(all(result[name] is False for name in runtime.CHECKS))

    def test_network_restore_removes_only_own_jump_and_chain(self):
        calls=[]
        def call(argv, **kwargs):
            calls.append(argv)
            return ''
        with patch.object(runtime,'command',side_effect=call), patch.object(runtime,'assert_inner_namespace',return_value={}):
            fence=runtime.NetworkFence('rbacc123a1','192.0.2.10')
            fence.__enter__()
            fence.__exit__(None,None,None)
        self.assertFalse(any('-F' in args and len(args)==3 for args in calls))
        self.assertTrue(any('-D' in args and 'OUTPUT' in args and 'rbacc123a1' in args for args in calls))
        self.assertTrue(any('ip6tables' in args and 'DROP' in args for args in calls))
        docker_dns = next(index for index, args in enumerate(calls) if '127.0.0.11/32' in args)
        loopback = next(index for index, args in enumerate(calls) if '127.0.0.0/8' in args)
        self.assertLess(docker_dns, loopback)

    def test_live_public_connection_disqualifies_network_isolation(self):
        fence=runtime.NetworkFence('rbacc123a1','192.0.2.10')
        fence.created=['iptables','ip6tables']
        with patch.object(runtime,'command'), patch.object(runtime.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
            with self.assertRaisesRegex(ValueError,'egress remained available'):
                fence.verify()

    def test_partial_network_setup_failure_removes_only_created_rules(self):
        calls=[]
        def call(argv, **kwargs):
            calls.append(argv)
            if 'ip6tables' in argv and '-N' in argv:
                raise ValueError('IPv6 firewall unavailable')
            return ''
        with patch.object(runtime,'command',side_effect=call), patch.object(runtime,'assert_inner_namespace',return_value={}):
            with self.assertRaises(ValueError):
                runtime.NetworkFence('rbacc123a1','192.0.2.10').__enter__()
        self.assertTrue(any('iptables' in row and '-D' in row and 'OUTPUT' in row for row in calls))
        self.assertFalse(any('ip6tables' in row and '-D' in row for row in calls))


class CurrentRetainedConfigurationTests(unittest.TestCase):
    def test_current_configuration_calls_two_phases_with_actual_binding_and_keeps_private_values_private(self):
        import retained_live
        import mq_retention
        import acceptance_receipt
        from unittest.mock import Mock
        env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
               'GITHUB_RUN_ID': '12', 'GITHUB_RUN_ATTEMPT': '3', 'GITHUB_SHA': 'a'*40}
        expected = {'version': 'v6.13.0-release', 'source_commits': {'rainbond': 'a'*40}}
        blueprint = {'schema_version': 1, 'kind': 'rainbond-bootstrap-blueprint',
                     'values': {'Cluster': {'installVersion': expected['version']}}}
        assets = {'materialized': {'bootstrap_blueprint_sha256': 'b'*64},
                  'original_inputs': {'public_trust_ref': {'sha256': 'c'*64}}}
        fields = ('owner', 'run_id', 'run_attempt', 'container_id', 'network_id', 'internal_network',
                  'published_ports', 'actor_container_ids', 'inner_namespaces', 'outer_namespaces')
        ownership = dict.fromkeys(fields, 'actual'); ownership['owner'] = 'rbacc12a3-123456789abc'
        live = {'cluster_uid': 'actual-cluster', 'rbd_system_uid': 'actual-rbd', 'operator_pods': []}
        bound = {'version': expected['version'], 'chart': '/original/chart.tgz', 'chart_sha256': 'd'*64,
                 'sha256': 'e'*64, 'targets': {}}
        def derive(value, original, captured, phase, **kwargs):
            self.assertIs(value, blueprint)
            self.assertIs(captured, live)
            return {**original, 'derived_phase': phase}
        def configured(*args, **kwargs):
            self.assertIs(kwargs['blueprint'], blueprint)
            self.assertEqual(kwargs['scope'], 'current-candidate')
            self.assertIsNone(kwargs['journey'])
            self.assertEqual(kwargs['current']['ownership'], ownership)
            self.assertEqual(kwargs['current']['binding']['acceptance_producer'], acceptance_receipt.identity(env))
            self.assertEqual(kwargs['expected']['cluster_uid'], live['cluster_uid'])
            for phase in (1, 2):
                path = Path(kwargs['phase'+str(phase)+'_values'])
                self.assertEqual(runtime.file_sha(path), kwargs['phase'+str(phase)+'_values_sha256'])
                self.assertEqual(json.loads(path.read_bytes())['derived_phase'], phase)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            return {'configured': True, 'scope': 'current-candidate', 'upgrade_passed': False, 'rollback_passed': False}
        host = SimpleNamespace(derive_retained_mq_values=derive, configure_retained_capability=Mock(side_effect=configured))
        original = {'Cluster': {'installVersion': expected['version']}, 'custom': 'original-fixture-setting'}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(); private = root/'private'; private.mkdir(); output = root/'evidence'; output.mkdir()
            with patch.object(runtime, 'command', return_value=json.dumps(original)) as command, \
                 patch.object(runtime, 'prepare_capability_inputs', return_value={'blueprint': blueprint, 'preparation': {'ready_for_package_api': False}}), \
                 patch.object(runtime, 'verify_capability_inputs', return_value={'ready_for_package_api': True}), \
                 patch.object(retained_live, 'capture_retained_live', return_value=live), \
                 patch.object(retained_live, 'make_retained_observer', return_value=lambda *args, **kwargs: None, create=True), \
                 patch.object(mq_retention, 'capture', return_value={'scope': {'operation': 'current'}}), \
                 patch.object(mq_retention, 'verify', return_value={'retained': True}):
                result = runtime.configure_current_capability(bound, assets, private, lambda *args: '',
                    host=host, expected=expected, architecture='arm64', ownership=ownership, environment=env,
                    output=output, original_mq={'scope': {'operation': 'current'}})
            self.assertTrue(result['configured'])
            self.assertFalse(result['upgrade_passed'])
            self.assertFalse(result['rollback_passed'])
            self.assertNotIn('original-fixture-setting', json.dumps(result))
            host.configure_retained_capability.assert_called_once()
            self.assertEqual(command.call_count, 1)  # Only get-values; host owns all approved mutations.


if __name__ == '__main__':
    unittest.main()

import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('release_acceptance', ROOT / 'release_acceptance.py')
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


# capability_id: rainbond.upgrade-validation.release-runtime-gate
class ReleaseAcceptanceTests(unittest.TestCase):
    def test_outer_first_metadata_reads_use_the_bounded_coartifact_adapter(self):
        import business_scenarios
        reference = {'kind': 'github_artifact', 'artifact_id': 7}
        base = SimpleNamespace(read=lambda _: (_ for _ in ()).throw(AssertionError('old whole ZIP read forbidden')),
                               api=lambda _: {'size_in_bytes': 128*1024**2})
        called = []
        adapter = SimpleNamespace(read=lambda reader, ref: called.append((reader, ref)) or b'{"source":"original"}')
        with patch.object(business_scenarios, 'trusted_module', return_value=adapter) as trusted:
            reader = acceptance.MetadataReader(base)
            self.assertEqual(reader.read(reference), b'{"source":"original"}')
            self.assertEqual(reader.api('/metadata')['size_in_bytes'], 128*1024**2)
            self.assertEqual(called, [(base, reference)])
            trusted.assert_called_once_with('artifact_metadata.py', 'rainbond_acceptance_artifact_metadata')

    def test_baseline_source_materials_use_an_independent_verified_input_before_install(self):
        import baseline_sourcebuild
        with patch.object(acceptance, 'ensure_baseline_source') as source, \
             patch.object(baseline_sourcebuild, 'materialize', return_value={'closure_only': True}) as materialize:
            self.assertIsNone(acceptance.load_baseline_sourcebuild('', object(), {}, 'arm64', Path('/run'), {}))
            source.assert_not_called()
            reader, expected, environment = object(), {'source_commits': {'rainbond': 'a'*40}}, {'GITHUB_SHA': 'a'*40}
            result = acceptance.load_baseline_sourcebuild('real-ref', reader, expected, 'arm64', Path('/run'), environment)
            self.assertEqual(result, {'closure_only': True})
            source.assert_called_once_with(expected, environment)
            materialize.assert_called_once_with('real-ref', expected, 'arm64', Path('/run/baseline-sourcebuild'),
                                               environment=environment, reader=reader)

    def test_live_runtime_is_only_called_through_container_and_private_helpers_are_cleaned(self):
        import business_scenarios as business
        import isolated_container as container
        import disconnected_runtime
        import scenario_composition as composition
        args = SimpleNamespace(architecture='arm64')
        prepared = {'prepared': 'public tool paths'}
        expected = {key: 'bound' for key in composition.BINDINGS}
        expected['source_commits'] = {'rainbond': 'a' * 40}
        assets = {'materialized': {'fixture_root': '/inputs/fixtures'}}
        environment = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                       'GITHUB_SHA': 'a'*40, 'GITHUB_RUN_ID': '8', 'GITHUB_RUN_ATTEMPT': '1'}
        results = []
        for name, checks in [('current-candidate', composition.CURRENT_CHECKS), ('controlled-official612', composition.LEGACY_CHECKS)]:
            results.append({**expected, 'scenario': name, 'scenario_ready': True, 'child_exit_code': 0,
                            'schema_version': 1, 'kind': ('rainbond-disconnected-runtime-evidence' if name == 'current-candidate'
                                                         else 'rainbond-controlled612-first-migration'),
                            'platform_deployed': True, 'architecture': 'arm64', 'container_id': name,
                            'cluster_uid': name, 'rbd_system_uid': name,
                            'producer': __import__('acceptance_receipt').identity(environment),
                            **{check: True for check in checks}})
            if name == 'current-candidate':
                results[-1].update(online_negative_cases_passed=True, online_negative_required_cases={
                    'counterfactual_target_not_completed': True, 'rejected_upgrade_preserves_state': True})
        with patch.object(business, 'prepare_business', return_value=prepared), \
             patch.object(business, 'cleanup_business') as cleanup, \
             patch.object(container, 'prepare_container', return_value={'container': 'own'}), \
             patch.object(container, 'run_in_container', side_effect=results) as run, \
             patch.object(composition, 'write_combined', return_value={'ready': True}) as combined, \
             patch.object(disconnected_runtime, 'run', side_effect=AssertionError('outer runtime forbidden')) as outer:
            with tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary)
                result = acceptance.run_prepared_runtime(args, expected, assets, {}, Path('/inputs/folder'), output, environment)
            self.assertTrue(result['ready'])
            self.assertEqual([call.args[1]['expected']['execution_scenario'] for call in run.call_args_list],
                             ['current-candidate', 'controlled-official612'])
            self.assertNotEqual(run.call_args_list[0].args[1]['output'], run.call_args_list[1].args[1]['output'])
            self.assertNotEqual(run.call_args_list[0].args[1]['business_context']['output'], run.call_args_list[1].args[1]['business_context']['output'])
            self.assertEqual(prepared, {'prepared': 'public tool paths'})
            self.assertEqual(combined.call_args.args[:2], tuple(results))
            outer.assert_not_called()
            cleanup.assert_called_once_with(prepared, environment=environment)
        with patch.object(business, 'prepare_business', return_value=prepared), \
             patch.object(business, 'cleanup_business') as cleanup, \
             patch.object(container, 'prepare_container', side_effect=ValueError('no tools')):
            with tempfile.TemporaryDirectory() as temporary, self.assertRaises(ValueError):
                acceptance.run_prepared_runtime(args, expected, assets, {}, Path('/inputs/folder'), Path(temporary), environment)
            cleanup.assert_called_once()

    def test_failed_current_instance_cannot_start_legacy_or_emit_combined_evidence(self):
        import business_scenarios as business
        import isolated_container as container
        import scenario_composition as composition
        expected = {key: 'bound' for key in composition.BINDINGS}
        expected['source_commits'] = {'rainbond': 'a' * 40}
        environment = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                       'GITHUB_SHA': 'a'*40, 'GITHUB_RUN_ID': '8', 'GITHUB_RUN_ATTEMPT': '1'}
        with patch.object(business, 'prepare_business', return_value={}), \
             patch.object(business, 'cleanup_business') as cleanup, \
             patch.object(container, 'prepare_container', return_value={}) as prepare, \
             patch.object(container, 'run_in_container', return_value={'scenario_ready': False}) as run, \
             patch.object(composition, 'write_combined') as combined:
            with tempfile.TemporaryDirectory() as temporary, self.assertRaises(ValueError):
                acceptance.run_prepared_runtime(SimpleNamespace(architecture='arm64'), expected,
                    {'materialized': {}}, {}, Path('/inputs/folder'), Path(temporary), environment)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(prepare.call_count, 1)
            cleanup.assert_called_once()
            combined.assert_not_called()

    def test_rejects_developer_hosts_and_emulated_architecture(self):
        environment = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'RUNNER_ENVIRONMENT': 'github-hosted',
                       'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REF': 'refs/heads/main'}
        for changed in ({'RUNNER_ENVIRONMENT': 'self-hosted'}, {'GITHUB_REF': 'refs/heads/test'},
                        {'GITHUB_EVENT_NAME': 'pull_request'}, {'GITHUB_REPOSITORY': 'someone/fork'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                acceptance.validate_host({**environment, **changed}, 'arm64', 'Linux', 'aarch64')
        with self.assertRaises(ValueError):
            acceptance.validate_host(environment, 'amd64', 'Linux', 'aarch64')
        with self.assertRaises(ValueError):
            acceptance.validate_host(environment, 'arm64', 'Darwin', 'arm64')

    def test_refuses_partial_runtime_even_if_it_claims_ready(self):
        for missing in acceptance.CHECKS:
            value = {key: True for key in acceptance.CHECKS}
            value.update(ready=True, platform_deployed=True)
            value[missing] = False
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                acceptance.validate_measurements(value)
        with self.assertRaises(ValueError):
            acceptance.validate_measurements({'ready': True, 'platform_deployed': False})

    def test_refuses_test_consumer_as_real_deployment(self):
        value = {key: True for key in acceptance.CHECKS}
        value.update(ready=True, platform_deployed=True, execution_test_only=True)
        with self.assertRaises(ValueError):
            acceptance.validate_measurements(value)

    def test_resource_limits_are_not_lowered_for_local_testing(self):
        for cpu, memory, disk in [(3, 16 * 1024**3, 40 * 1024**3),
                                  (4, 11 * 1024**3, 40 * 1024**3),
                                  (4, 16 * 1024**3, 34 * 1024**3)]:
            with self.subTest(cpu=cpu, memory=memory, disk=disk), self.assertRaises(ValueError):
                acceptance.validate_resources(cpu, memory, disk)

    def test_output_refuses_existing_evidence_and_linked_parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / 'new'
            acceptance.fresh_output(output)
            with self.assertRaises(ValueError):
                acceptance.fresh_output(output)
            (root / 'link').symlink_to(output, target_is_directory=True)
            with self.assertRaises(ValueError):
                acceptance.fresh_output(root / 'link' / 'nested')

    def test_asset_closure_cannot_be_used_as_deployment_evidence(self):
        assets = {'kind': 'rainbond-offline-acceptance-assets', 'complete': True, 'platform_deployed': False}
        with self.assertRaises(ValueError):
            acceptance.validate_measurements(assets)

    def test_verified_asset_input_refs_are_preserved_for_the_controlled_baseline(self):
        import offline_wire
        inputs = {'baseline_lock_ref': {'kind': 'github_artifact', 'sha256': 'a'*64}}
        raw = json.dumps(inputs).encode()
        reference = {'kind': 'https', 'url': 'https://buildpack.rainbond.com/cnb/'+hashlib.sha256(raw).hexdigest()+'/inputs.json',
                     'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        expected = {'candidate_producer': {'run_id': 9}, 'cnb_manifest_sha256': 'b'*64, 'lock_sha256': 'c'*64}
        args = SimpleNamespace(producer_ref_ap='producer', offline_set_ref_ap='offline', architecture='arm64')
        def verified(*args, **kwargs):
            output = Path(args[0][args[0].index('--output')+1]); output.mkdir()
            (output/'assets.json').write_text(json.dumps({**expected, 'complete': True, 'platform_deployed': False, 'materialized': {}}))
            return SimpleNamespace(returncode=0)
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(acceptance.subprocess, 'run', side_effect=verified), \
             patch.object(acceptance.Path, 'is_file', return_value=True):
            value = acceptance.load_assets(offline_wire.encode_ref(reference), None,
                SimpleNamespace(read=lambda _: raw), args, Path('/materials'), Path(temporary).resolve(), expected, {})
            self.assertEqual(value['original_inputs'], inputs)
            self.assertEqual(value['acceptance_inputs_ref'], reference)
            self.assertEqual(value['acceptance_inputs_sha256'], hashlib.sha256(raw).hexdigest())

    def test_actual_offline_result_accepts_both_original_ref_transports_and_rejects_drift(self):
        import offline_wire
        expected = {'version': 'v6.13.0-release', 'candidate_producer': {'run_id': 42}, 'source_commits': {'rainbond': '1' * 40},
                    'producer_file_sha256': 'a' * 64, 'cnb_manifest_sha256': 'b' * 64, 'lock_sha256': 'c' * 64}
        provenance = {'kind': 'original-producer'}
        reference = {'offline_inputs': {'platform': {'provenance': provenance}}}
        descriptor = {'kind': 'rainbond-offline-continuation', 'mode': 'production', 'roi_assets_test_only': False,
                      'release': expected['version'], 'original_online_manifest_sha256': 'b' * 64,
                      'original_lock_sha256': 'c' * 64, 'platform_provenance_sha256': 'a' * 64,
                      'original_platform_provenance': provenance}
        bodies = {}
        def add(value, transport):
            raw = json.dumps(value).encode()
            digest = hashlib.sha256(raw).hexdigest()
            ref = {'kind': transport, 'sha256': digest, 'size': len(raw)}
            if transport == 'https':
                ref['url'] = 'https://buildpack.rainbond.com/cnb/' + digest + '/metadata.json'
            else:
                ref.update(repository='goodrain/rainbond', run_id=1, attempt=1, artifact_id=2, name='original', file='continuation-result.json')
            bodies[digest] = raw
            return ref
        descriptor_ref = add(descriptor, 'https')
        identity = {'repository': 'goodrain/rainbond', 'run_id': 11, 'attempt': 1, 'source_sha': '1' * 40,
                    'workflow_path': '.github/workflows/cnb-offline-continuation.yml'}
        result = {'schema_version': 2, 'kind': 'rainbond-offline-continuation-result', 'state': 'verified', 'ready': True,
                  'original_platform_provenance': provenance, 'original_platform_producer': expected['candidate_producer'],
                  'offline_descriptor': descriptor_ref, 'native_consumers': {}}
        jobs = []
        for number, arch in enumerate(('amd64', 'arm64'), 1):
            body = {'kind': 'rainbond-offline-native-consumer', 'architecture': arch, 'platform_deployed': False,
                    'execution_test_only': True, 'fixture_only': False, 'offline_continuation_sha256': descriptor_ref['sha256'],
                    'original_online_manifest_sha256': 'b' * 64, 'original_lock_sha256': 'c' * 64,
                    'platform_provenance_sha256': 'a' * 64}
            result['native_consumers'][arch] = {'producer': identity, 'job_id': number, 'receipt': add(body, 'https')}
            jobs.append({'id': number, 'name': 'offline-consume (' + arch + ')', 'run_id': 11, 'run_attempt': 1,
                         'status': 'completed', 'conclusion': 'success'})
        class Reader:
            def read(self, ref):
                return bodies[ref['sha256']]
            def records(self, producer):
                return {'run': {'id': 11, 'run_attempt': 1, 'head_sha': '1' * 40, 'head_branch': 'main',
                                'path': identity['workflow_path'], 'event': 'workflow_dispatch', 'status': 'completed',
                                'conclusion': 'success', 'repository': {'full_name': 'goodrain/rainbond'}}, 'jobs': jobs}
        for transport in ('github_artifact', 'https'):
            with self.subTest(transport=transport):
                origin = add(result, transport)
                self.assertEqual(acceptance.resolve_descriptor(offline_wire.encode_ref(origin), Reader(), reference, expected)[0], origin)
        drift = {**result, 'original_platform_producer': {'run_id': 999}}
        with self.assertRaises(ValueError):
            acceptance.resolve_descriptor(offline_wire.encode_ref(add(drift, 'https')), Reader(), reference, expected)
        jobs[0]['conclusion'] = 'failure'
        with self.assertRaises(ValueError):
            acceptance.resolve_descriptor(offline_wire.encode_ref(add(result, 'https')), Reader(), reference, expected)
        jobs[0]['conclusion'] = 'success'
        result['fixture_only'] = True
        with self.assertRaises(ValueError):
            acceptance.resolve_descriptor(offline_wire.encode_ref(add(result, 'https')), Reader(), reference, expected)
        result.pop('fixture_only')
        descriptor['roi_assets_test_only'] = True
        result['offline_descriptor'] = add(descriptor, 'https')
        with self.assertRaises(ValueError):
            acceptance.resolve_descriptor(offline_wire.encode_ref(add(result, 'https')), Reader(), reference, expected)


if __name__ == '__main__':
    unittest.main()

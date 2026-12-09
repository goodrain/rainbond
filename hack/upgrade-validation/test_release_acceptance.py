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
    def test_live_runtime_is_only_called_through_container_and_private_helpers_are_cleaned(self):
        import business_scenarios as business
        import isolated_container as container
        import disconnected_runtime
        args = SimpleNamespace(architecture='arm64')
        prepared = {'prepared': 'public tool paths'}
        expected = {'source_commits': {'rainbond': 'a' * 40}}
        assets = {'materialized': {'fixture_root': '/inputs/fixtures'}}
        with patch.object(business, 'prepare_business', return_value=prepared), \
             patch.object(business, 'cleanup_business') as cleanup, \
             patch.object(container, 'prepare_container', return_value={'container': 'own'}), \
             patch.object(container, 'run_in_container', return_value={'ready': False}) as run, \
             patch.object(disconnected_runtime, 'run', side_effect=AssertionError('outer runtime forbidden')) as outer:
            result = acceptance.run_prepared_runtime(args, expected, assets, {}, Path('/inputs/folder'), Path('/run/output'), {})
            self.assertFalse(result['ready'])
            self.assertIs(run.call_args.args[1]['business_context'], prepared)
            outer.assert_not_called()
            cleanup.assert_called_once_with(prepared, environment={})
        with patch.object(business, 'prepare_business', return_value=prepared), \
             patch.object(business, 'cleanup_business') as cleanup, \
             patch.object(container, 'prepare_container', side_effect=ValueError('no tools')):
            with self.assertRaises(ValueError):
                acceptance.run_prepared_runtime(args, expected, assets, {}, Path('/inputs/folder'), Path('/run/output'), {})
            cleanup.assert_called_once()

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

import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('freeze_scenarios', Path(__file__).with_name('freeze_scenarios.py'))
freeze = importlib.util.module_from_spec(spec)
spec.loader.exec_module(freeze)


# capability_id: rainbond.upgrade-validation.frozen-build-execution
class FrozenExecutionTests(unittest.TestCase):
    def buildkit(self):
        return {'configured_reference': 'global/moby:reviewed', 'reference': 'global/moby:reviewed@sha256:' + 'd' * 64,
                'digests': ['sha256:' + 'd' * 64, 'sha256:' + 'e' * 64], 'configuration_sha256': 'f' * 64,
                'source': {'kind': 'explicit-arg', 'flag': '--buildkit-image', 'core_source_sha': '1' * 40},
                'controller_uid': 'actual-chaos-controller', 'cnb_activation_controls_buildkit': False}

    def test_global_buildkit_is_checked_at_every_transition_not_just_the_endpoints(self):
        value = self.buildkit()
        record = {'baseline': copy.deepcopy(value), **{name: copy.deepcopy(value) for name in
                    ('before_a', 'after_a', 'after_api_restart', 'after_b', 'after_chaos_restart', 'finished')}}
        self.assertTrue(freeze.validate_buildkit_observations(record))
        for name in ('after_a', 'after_api_restart', 'after_b', 'after_chaos_restart'):
            changed = copy.deepcopy(record)
            changed[name]['reference'] = 'archived/buildkit@sha256:' + 'a' * 64
            with self.subTest(point=name), self.assertRaises(ValueError):
                freeze.validate_buildkit_observations(changed)
        incomplete = copy.deepcopy(record); del incomplete['after_a']
        with self.assertRaises(ValueError):
            freeze.validate_buildkit_observations(incomplete)

    def test_same_tag_cannot_hide_changed_resolved_digest_or_configuration_source(self):
        config = self.buildkit()
        for key, value in [('digests', ['sha256:' + 'a' * 64]), ('configuration_sha256', 'a' * 64),
                           ('source', {'kind': 'compiled-default'}), ('configured_reference', 'new/platform-default')]:
            changed = copy.deepcopy(config); changed[key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                freeze.require_same_buildkit(changed, config)

    def test_buildkit_change_after_a_is_rejected_before_b_can_restore_it(self):
        original = self.buildkit()
        changed = copy.deepcopy(original); changed['reference'] = 'other/buildkit@sha256:' + 'a' * 64
        changed['digests'] = ['sha256:' + 'a' * 64, 'sha256:' + 'e' * 64]
        changed['configuration_sha256'] = 'a' * 64
        context = {'kubeconfig': '/isolated/config', 'architecture': 'amd64',
                   'expected': {'source_commits': {'rainbond': '1' * 40}}, 'buildkit_baseline': original}
        business = Mock(); business.resolve_buildkit_configuration.side_effect = [original, changed, original]
        observed = {}
        freeze.observe_buildkit(business, context, observed, 'before_a')
        with self.assertRaises(ValueError):
            freeze.observe_buildkit(business, context, observed, 'after_a')
        self.assertEqual(business.resolve_buildkit_configuration.call_count, 2)
        self.assertEqual(observed['global_buildkit']['after_a']['reference'], changed['reference'])
        self.assertEqual(observed['global_buildkit']['baseline_origin'], 'caller-original-platform-observation')

    def test_original_platform_buildkit_anchor_cannot_be_replaced_with_an_already_switched_b_baseline(self):
        context = {'kubeconfig': '/isolated/config', 'architecture': 'amd64',
                   'expected': {'source_commits': {'rainbond': '1' * 40}}}
        business = Mock(); business.resolve_buildkit_configuration.return_value = self.buildkit()
        with self.assertRaises(ValueError):
            freeze.observe_buildkit(business, context, {}, 'before_a')
        business.resolve_buildkit_configuration.assert_not_called()

    def test_completed_child_can_exit_after_publishing_its_final_observation(self):
        process = Mock(); process.poll.return_value = 0
        expected = {'phase': 'complete'}
        self.assertEqual(freeze.wait(lambda: expected, process=process, timeout=1), expected)
        with self.assertRaises(ValueError):
            freeze.wait(lambda: None, process=process, timeout=1)
    def test_cnb_inventory_does_not_claim_a_global_buildkit_hot_switch(self):
        a = {'builder': 'public/builder@sha256:' + 'a' * 64, 'run': 'public/run@sha256:' + 'b' * 64,
             'buildkit': 'global/explicit@sha256:' + 'c' * 64}
        b = {'builder': 'internal/builder@sha256:' + 'a' * 64, 'run': 'internal/run@sha256:' + 'b' * 64,
             'buildkit': 'archived/asset@sha256:' + 'd' * 64}
        self.assertTrue(freeze.same_cnb_images(a, b))
        b['run'] = 'internal/run@sha256:' + 'e' * 64
        self.assertFalse(freeze.same_cnb_images(a, b))
    def test_developer_host_is_rejected_before_any_cluster_operation(self):
        kc = Mock()
        with patch.object(freeze.platform, 'system', return_value='Darwin'), self.assertRaises(ValueError):
            freeze.run_freeze({'architecture': 'arm64', 'kc': kc, 'environment': {
                'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
                'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1'}})
        kc.assert_not_called()

    def test_resource_bound_uses_one_actual_counter_not_a_guessed_capacity(self):
        self.assertEqual(freeze.capacity('builder_exporter_builder_max_concurrent_task 8\n'), 8)
        self.assertEqual(freeze.capacity('builder_exporter_builder_max_concurrent_task_total 16\n'), 16)
        for raw in ('', 'builder_exporter_builder_max_concurrent_task 0\n',
                    'builder_exporter_builder_max_concurrent_task 1000\n',
                    'builder_exporter_builder_max_concurrent_task 8\nbuilder_exporter_builder_max_concurrent_task 8\n',
                    'builder_exporter_builder_max_concurrent_task NaN\n'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                freeze.capacity(raw)

    def test_queue_observation_never_consumes_or_treats_zero_as_a_queued_request(self):
        self.assertEqual(freeze.positive_queue('acp_mq_exporter_queue_message_number{topic="builder"} 1\n'), 1)
        for raw in ('', 'acp_mq_exporter_queue_message_number{topic="builder"} 0\n',
                    'acp_mq_exporter_queue_message_number{topic="worker"} 10\n'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                freeze.positive_queue(raw)

    def test_existing_foreign_maintenance_cannot_be_overwritten(self):
        calls = []
        def kc(*args):
            calls.append(args)
            return json.dumps({'metadata': {'uid': 'foreign', 'resourceVersion': '1'},
                               'data': {'paused': 'true', 'operation_id': 'production-operation'}})
        with tempfile.TemporaryDirectory() as temporary, self.assertRaises(ValueError):
            freeze.Maintenance(kc, 'freeze-test', Path(temporary)).pause()
        self.assertEqual(len(calls), 1)

    def test_maintenance_restore_checks_uid_and_operation_before_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = {'metadata': {'uid': 'owned', 'resourceVersion': '2'},
                     'data': {'paused': 'true', 'operation_id': 'foreign-now'}}
            calls = []
            def kc(*args):
                calls.append(args)
                return json.dumps(state)
            maintenance = freeze.Maintenance(kc, 'freeze-test', Path(temporary))
            maintenance.uid = 'owned'
            maintenance.original = None
            with self.assertRaises(ValueError):
                maintenance.resume()
            self.assertEqual(len(calls), 1)

    def test_partial_or_message_only_results_never_prove_frozen_execution(self):
        with self.assertRaises(ValueError):
            freeze.validate_result({'complete': True, 'frozen_requests_preserved': True}, {}, {})
        with self.assertRaises(ValueError):
            freeze.validate_result({'schema_version': 1, 'kind': 'rainbond-frozen-build-execution',
                                    'complete': True, 'cases': {'queued': {'snapshot_id': 'a' * 64}}}, {}, {})

    def fixture(self):
        snapshots = {label: {'id': label * 64, 'runtime_architecture': 'amd64',
            'dependency_mirrors': {'amd64': 'file://../../../../grdata/cnb/releases/' + label * 64 + '/amd64'},
            'accepted_images': {'builder': {
            'reference': 'internal/builder@sha256:' + label * 64, 'digests': ['sha256:' + label * 64]},
            'run': {'reference': 'internal/run@sha256:' + ('c' if label == 'a' else 'd') * 64}}}
            for label in ('a', 'b')}
        def build(label, number):
            mount = {'mount_path': '/grdata/cnb/releases/' + label * 64 + '/amd64',
                     'host_path': '/opt/rainbond/grdata/cnb/releases/' + label * 64 + '/amd64', 'read_only': True, 'architecture': 'amd64'}
            mirror = snapshots[label]['dependency_mirrors']['amd64']
            return {'actual_build_status': 'success', 'snapshot_id': label * 64,
                    'requested_snapshot_id': label * 64, 'observed_snapshot_id': label * 64,
                    'observed_dependency_mirror': mirror, 'observed_dependency_mount': mount,
                    'dependency_marker_verified': True, 'runtime_version_verified': True,
                    'builder_run_verified': True, 'new_pod_pull_verified': True,
                    'event_id': 'event-' + str(number), 'service_id': 'service-' + str(number), 'build_version': 'version-' + str(number),
                    'request_identity': {'event_id': 'event-' + str(number), 'service_id': 'service-' + str(number), 'build_version': 'version-' + str(number)},
                    'pod_uid': 'pod-' + str(number), 'imageID': 'sha256:' + 'c' * 64,
                    'build_pod': {'image': snapshots[label]['accepted_images']['builder']['reference'],
                                  'imageID': 'containerd://sha256:' + label * 64, 'pod_uid': 'build-' + str(number),
                                  'pod_name': 'service-' + str(number) + '-version-' + str(number),
                                  'observed_build_version': 'version-' + str(number), 'observed_service_id': 'service-' + str(number),
                                  'observed_snapshot_id': label * 64, 'observed_dependency_mirror': mirror,
                                  'observed_dependency_mount': mount, 'dependency_mounts': [{**mount, 'sub_path': None}],
                                  'run_image': snapshots[label]['accepted_images']['run']['reference'], 'skip_restore': True}}
        value = {'schema_version': 1, 'kind': 'rainbond-frozen-build-execution', 'complete': True, 'test_only': False,
                 'cases': {'in_flight': build('a', 1), 'source_fetch': [build('a', 2)],
                           'queued': build('a', 3), 'new_request': build('b', 4)},
                 'retry_kind': 'accepted-request-maintenance-requeue', 'new_build_post_count': 4}
        observations = {'queue_before_switch': 1, 'queue_during_pause': 1, 'queue_after_consumer_restart': 1,
                        'configured_source_capacity': 2, 'in_flight_build_pod_uid': 'build-1', 'all_consumers_acknowledged': True,
                        'maintenance_restored': True, 'source_fetch_gates_verified': True, 'in_flight_gate_verified': True,
                        'api_restart_with_accepted_work': {'actual_ready_candidate_verified': True},
                        'chaos_restart_with_queued_work': {'actual_ready_candidate_verified': True}}
        config = self.buildkit()
        observations['global_buildkit'] = {'baseline': config, **{name: copy.deepcopy(config) for name in
            ('before_a', 'after_a', 'after_api_restart', 'after_b', 'after_chaos_restart', 'finished')}}
        observations['accepted_requests'] = {'in_flight': copy.deepcopy(value['cases']['in_flight']['request_identity']),
            'source_fetch': [copy.deepcopy(value['cases']['source_fetch'][0]['request_identity'])],
            'queued': copy.deepcopy(value['cases']['queued']['request_identity'])}
        observations['new_request_identity'] = copy.deepcopy(value['cases']['new_request']['request_identity'])
        return value, snapshots, observations

    def test_later_successful_event_cannot_substitute_the_original_accepted_request(self):
        value, snapshots, observations = self.fixture()
        for case in ('queued', 'in_flight', 'new_request'):
            for key in ('event_id', 'build_version', 'service_id'):
                changed = copy.deepcopy(value)
                changed['cases'][case][key] = 'a-later-success'
                changed['cases'][case]['request_identity'][key] = 'a-later-success'
                with self.subTest(case=case, field=key), self.assertRaises(ValueError):
                    freeze.validate_result(changed, snapshots, observations)

    def test_actual_snapshot_mirror_and_readonly_sdk_namespace_cannot_be_replaced_by_requested_id(self):
        value, snapshots, observations = self.fixture()
        for field, change in [('observed_snapshot_id', 'b' * 64), ('observed_dependency_mirror', 'file:///shared-old-cache'),
                               ('observed_dependency_mount', {}), ('requested_snapshot_id', 'b' * 64)]:
            changed = copy.deepcopy(value); changed['cases']['queued'][field] = change
            with self.subTest(field=field), self.assertRaises(ValueError):
                freeze.validate_result(changed, snapshots, observations)
        for field, change in [('read_only', False), ('host_path', '/opt/rainbond/grdata'), ('sub_path', 'other-environment')]:
            changed = copy.deepcopy(value); changed['cases']['queued']['build_pod']['dependency_mounts'][0][field] = change
            with self.subTest(mount_field=field), self.assertRaises(ValueError):
                freeze.validate_result(changed, snapshots, observations)
        changed = copy.deepcopy(value)
        changed['cases']['queued']['build_pod']['observed_snapshot_id'] = 'b' * 64
        with self.assertRaises(ValueError):
            freeze.validate_result(changed, snapshots, observations)

    def test_matching_builder_run_images_are_allowed_when_actual_sdk_namespaces_differ(self):
        value, snapshots, observations = self.fixture()
        snapshots['b']['accepted_images'] = copy.deepcopy(snapshots['a']['accepted_images'])
        new = value['cases']['new_request']['build_pod']
        new['image'] = snapshots['a']['accepted_images']['builder']['reference']
        new['imageID'] = 'containerd://sha256:' + 'a' * 64
        new['run_image'] = snapshots['a']['accepted_images']['run']['reference']
        self.assertTrue(freeze.validate_result(value, snapshots, observations))

    def test_success_requires_live_old_a_and_new_b_builds_without_republish(self):
        value, snapshots, observations = self.fixture()
        self.assertTrue(freeze.validate_result(value, snapshots, observations))
        for field, changed in [('new_build_post_count', 5), ('retry_kind', 'manually-republished-task')]:
            altered = copy.deepcopy(value); altered[field] = changed
            with self.subTest(field=field), self.assertRaises(ValueError):
                freeze.validate_result(altered, snapshots, observations)
        altered = copy.deepcopy(value)
        altered['cases']['queued']['build_pod']['imageID'] = 'containerd://sha256:' + 'b' * 64
        with self.assertRaises(ValueError):
            freeze.validate_result(altered, snapshots, observations)
        for field in observations:
            altered = dict(observations); altered[field] = False
            with self.subTest(field=field), self.assertRaises(ValueError):
                freeze.validate_result(value, snapshots, altered)

    def test_maintenance_round_trip_preserves_existing_unpaused_data(self):
        state = {'metadata': {'uid': 'kept', 'resourceVersion': '1'},
                 'data': {'paused': 'false', 'operation_id': 'old-operation', 'extra': 'preserved'}}
        original = copy.deepcopy(state['data'])
        calls = []
        def kc(*args):
            calls.append(args)
            if 'patch' in args:
                changes = json.loads(args[-1])
                self.assertEqual(changes[0]['value'], state['metadata']['uid'])
                self.assertEqual(changes[1]['value'], state['metadata']['resourceVersion'])
                state['data'] = changes[-1]['value']
                state['metadata']['resourceVersion'] = str(int(state['metadata']['resourceVersion']) + 1)
            return json.dumps(state)
        with tempfile.TemporaryDirectory() as temporary:
            maintenance = freeze.Maintenance(kc, 'freeze-owned', Path(temporary))
            maintenance.pause()
            self.assertEqual(state['data']['operation_id'], 'freeze-owned')
            maintenance.resume()
            self.assertEqual(state['data'], original)
            self.assertTrue(maintenance.restored)

    def test_created_maintenance_delete_is_atomic_and_only_targets_its_own_uid(self):
        state = None
        def kc(*args):
            nonlocal state
            if args[0] == 'create':
                state = json.loads(Path(args[-1]).read_bytes())
                state['metadata'].update(uid='new-owned', resourceVersion='1')
            elif 'patch' in args:
                changes = json.loads(args[-1]); state['data'] = changes[-1]['value']
                state['metadata']['resourceVersion'] = '2'
            elif args[0] == 'delete':
                self.assertIn('/api/v1/namespaces/rbd-system/configmaps/' + freeze.CONFIGMAP, args)
                options = json.loads(Path(args[-1]).read_bytes())
                self.assertEqual(options['preconditions'], {'uid': 'new-owned', 'resourceVersion': '2'})
                state = None
            return json.dumps(state) if state is not None else ''
        with tempfile.TemporaryDirectory() as temporary:
            maintenance = freeze.Maintenance(kc, 'freeze-owned', Path(temporary))
            maintenance.pause()
            maintenance.resume()
            self.assertIsNone(state)
            self.assertTrue(maintenance.restored)


if __name__ == '__main__':
    unittest.main()

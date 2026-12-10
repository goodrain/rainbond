"""Synthetic readonly observations; no cluster or deployment acceptance."""
import copy
import json
import unittest
from unittest.mock import patch

import retained_live as subject


class RetainedLiveTests(unittest.TestCase):
    def fixture(self):
        documents, expected, pods, replicasets = {}, {'platform_images': {}, 'registry_refs': []}, [], []
        def meta(name, uid=None):
            return {'name': name, 'namespace': 'rbd-system', 'uid': uid or name+'-uid', 'generation': 2}
        def owner(kind, uid): return [{'kind': kind, 'uid': uid, 'controller': True}]
        def add(name, image, digest, kind='Deployment'):
            container = {'name': name, 'image': image, 'env': [{'name': 'PRIVATE_TEST_CONFIGURATION', 'value': 'RAW_PRIVATE_CANARY'}]}
            labels = {'app': name}
            workload = {'apiVersion': 'apps/v1', 'kind': kind, 'metadata': meta(name, name+'-'+kind.lower()+'-uid'),
                'spec': {'replicas': 1, 'selector': {'matchLabels': labels}, 'template': {'metadata': {'labels': labels}, 'spec': {'containers': [container]}}},
                'status': {'observedGeneration': 2, 'replicas': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1,
                           'desiredNumberScheduled': 1, 'currentNumberScheduled': 1, 'updatedNumberScheduled': 1, 'numberReady': 1, 'numberAvailable': 1}}
            if kind == 'Deployment':
                rs = {'apiVersion': 'apps/v1', 'kind': 'ReplicaSet', 'metadata': {**meta(name+'-rs'), 'ownerReferences': owner(kind, workload['metadata']['uid'])}}
                replicasets.append(rs); parent_kind, parent_uid = 'ReplicaSet', rs['metadata']['uid']
            else: parent_kind, parent_uid = kind, workload['metadata']['uid']
            pod = {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {**meta(name+'-pod'), 'labels': labels, 'ownerReferences': owner(parent_kind, parent_uid)},
                'spec': {'nodeName': 'native-node', 'containers': [copy.deepcopy(container)]},
                'status': {'phase': 'Running', 'containerStatuses': [{'name': name, 'ready': True,
                    'containerID': 'containerd://'+name+'-process', 'imageID': 'docker-pullable://registry.example/'+name+'@'+digest,
                    'restartCount': 0,
                    'state': {'running': {'startedAt': '2026-12-10T00:00:00Z'}}}]}}
            pods.append(pod); documents[(kind.lower(), name)] = workload
            return workload, pod
        for index, (name, role) in enumerate(subject.ROLE_MAPPING.items(), 1):
            native, config = 'sha256:'+str(index)*64, 'sha256:'+str(index+4)*64
            image = 'registry.example/'+role+':current'
            documents[('rbdcomponent', name)] = {'apiVersion': 'rainbond.io/v1alpha1', 'kind': 'RbdComponent',
                'metadata': meta(name), 'spec': {'image': image}}
            add(name, image, native, 'DaemonSet' if name == 'rbd-chaos' else 'Deployment')
            primary = 'registry.example/'+role+'@sha256:'+('a' if index == 1 else str(index))*64
            expected['platform_images'][role] = {'image': primary, 'children': {'arm64': 'registry.example/'+role+'@'+native},
                                                'configs': {'arm64': config}}
        mq_image = 'legacy.example/rbd-mq:v6.12.0-release'
        mq, _ = add('rbd-mq', mq_image, 'sha256:'+'b'*64)
        documents[('rbdcomponent', 'rbd-mq')] = {'apiVersion': 'rainbond.io/v1alpha1', 'kind': 'RbdComponent',
            'metadata': meta('rbd-mq'), 'spec': {'image': mq_image, 'env': [{'name': 'PRIVATE_TEST_CONFIGURATION', 'value': 'RAW_PRIVATE_CANARY'}]}}
        operator, operator_pod = add('actual-operator', 'legacy.example/rainbond-operator:v6.12.0-release', 'sha256:'+'c'*64)
        operator['metadata']['labels'] = {'control-plane': 'actual-operator'}
        operator['spec']['selector']['matchLabels'] = {'control-plane': 'actual-operator'}
        operator['spec']['template']['metadata']['labels'] = {'control-plane': 'actual-operator'}
        operator_pod['metadata']['labels'] = {'control-plane': 'actual-operator'}
        expected['platform_images']['rainbond-operator'] = {'image': 'registry.example/rainbond-operator@sha256:'+'f'*64,
            'children': {'arm64': 'registry.example/rainbond-operator@sha256:'+'d'*64}, 'configs': {'arm64': 'sha256:'+'e'*64}}
        documents[('namespace', 'kube-system')] = {'kind': 'Namespace', 'metadata': {'name': 'kube-system', 'uid': 'cluster-uid'}}
        documents[('namespace', 'rbd-system')] = {'kind': 'Namespace', 'metadata': {'name': 'rbd-system', 'uid': 'rbd-namespace-uid'}}
        documents[('service', 'rbd-mq')] = {'kind': 'Service', 'metadata': meta('rbd-mq','mq-service-uid'), 'spec': {'clusterIP': '10.43.0.2'}}
        calls = []
        def kc(*arguments):
            calls.append(arguments)
            self.assertEqual(arguments[arguments.index('get')], 'get')
            self.assertFalse(any(word in arguments for word in ('patch', 'apply', 'exec', 'create', 'delete')))
            at = arguments.index('get'); kind = arguments[at+1]; name = arguments[at+2] if arguments[at+2] != '-o' else None
            if name is not None: value = documents[(kind, name)]
            elif kind == 'deployments':
                values = [copy.deepcopy(row) for (kind_, _), row in documents.items() if kind_ == 'deployment']
                for row in values:
                    row.pop('kind'); row.pop('apiVersion')  # List item TypeMeta is not a trusted source of resource kind.
                value = {'items': values}
            elif kind == 'replicasets': value = {'items': replicasets}
            elif kind == 'pods': value = {'items': pods}
            else: raise AssertionError('unexpected getter')
            return json.dumps(value)
        return documents, pods, replicasets, expected, calls, kc

    def test_actual_source_bound_native_components_and_private_raw_resources_are_returned(self):
        documents, pods, _, expected, calls, kc = self.fixture()
        result = subject.capture_retained_live(kc, expected, 'arm64')
        self.assertEqual(result['cluster_uid'], 'cluster-uid')
        self.assertEqual(result['rbd_system_uid'], 'rbd-namespace-uid')
        self.assertEqual(result['operator_deployment']['metadata']['name'], 'actual-operator')
        self.assertEqual(result['operator_pods'][0]['metadata']['name'], 'actual-operator-pod')
        self.assertEqual(result['mq_component'], documents[('rbdcomponent', 'rbd-mq')])
        self.assertIn('RAW_PRIVATE_CANARY', json.dumps(result))  # Caller must keep this result private.
        self.assertNotIn('ready', result)
        self.assertEqual(set(result['components']), {'rbd_api', 'rbd_worker', 'rbd_chaos', 'rbd_app_ui'})
        self.assertEqual(result['native_images']['rbd_api']['reference'], expected['platform_images']['rbd-api']['image'])
        self.assertEqual(result['native_images']['operator']['reference'], expected['platform_images']['rainbond-operator']['image'])
        self.assertEqual(result['operator_replica_sets'][0]['metadata']['name'], 'actual-operator-rs')
        self.assertTrue(calls)

    def test_healthy_old_wrong_native_and_component_template_drift_reject(self):
        for fault in ('native', 'pod-image', 'template', 'not-ready', 'not-running', 'stale-generation'):
            with self.subTest(fault=fault):
                documents, pods, _, expected, _, kc = self.fixture()
                pod = next(row for row in pods if row['metadata']['name'] == 'rbd-api-pod')
                if fault == 'native': pod['status']['containerStatuses'][0]['imageID'] = 'containerd://sha256:'+'f'*64
                if fault == 'pod-image': pod['spec']['containers'][0]['image'] = 'old:healthy'
                if fault == 'template': documents[('deployment', 'rbd-api')]['spec']['template']['spec']['containers'][0]['image'] = 'old:healthy'
                if fault == 'not-ready': pod['status']['containerStatuses'][0]['ready'] = False
                if fault == 'not-running': pod['status']['phase'] = 'Pending'
                if fault == 'stale-generation': documents[('deployment', 'rbd-api')]['status']['observedGeneration'] = 1
                with self.assertRaises(ValueError): subject.capture_retained_live(kc, expected, 'arm64')

    def test_controller_true_chain_and_daemonset_ownership_are_mandatory(self):
        for kind in ('replicaset', 'pod', 'chaos', 'multiple'):
            with self.subTest(kind=kind):
                _, pods, sets, expected, _, kc = self.fixture()
                if kind == 'replicaset': sets[0]['metadata']['ownerReferences'][0]['controller'] = False
                if kind == 'pod': pods[0]['metadata']['ownerReferences'][0].pop('controller')
                if kind == 'chaos': next(row for row in pods if row['metadata']['name']=='rbd-chaos-pod')['metadata']['ownerReferences'][0]['uid'] = 'other'
                if kind == 'multiple': pods[0]['metadata']['ownerReferences'].append({'kind':'ReplicaSet','uid':'other','controller':True})
                with self.assertRaises(ValueError): subject.capture_retained_live(kc, expected, 'arm64')

    def test_mq_and_operator_observations_do_not_borrow_candidate_image_ids(self):
        for fault in ('same-namespace', 'ambiguous-operator', 'mq-no-controller', 'operator-not-ready'):
            with self.subTest(fault=fault):
                documents, pods, sets, expected, _, kc = self.fixture()
                if fault == 'same-namespace': documents[('namespace','rbd-system')]['metadata']['uid'] = 'cluster-uid'
                if fault == 'ambiguous-operator':
                    alternate = copy.deepcopy(documents[('deployment','actual-operator')]); alternate['metadata'].update(name='other-operator',uid='other-operator')
                    alternate['metadata']['labels']['control-plane'] = 'other-operator'
                    alternate['spec']['selector']['matchLabels']['control-plane'] = 'other-operator'
                    documents[('deployment','other-operator')] = alternate
                if fault == 'mq-no-controller': next(row for row in sets if row['metadata']['name']=='rbd-mq-rs')['metadata']['ownerReferences'][0]['controller']=False
                if fault == 'operator-not-ready': next(row for row in pods if row['metadata']['name']=='actual-operator-pod')['status']['containerStatuses'][0]['ready']=False
                with self.assertRaises(ValueError): subject.capture_retained_live(kc, expected, 'arm64')

    def test_bad_metadata_and_parser_diagnostics_are_sanitized(self):
        for body in ('{"private":"RAW_PRIVATE_CANARY"', '{"items":[],"items":[]}'):
            with self.assertRaises(ValueError) as error:
                subject.capture_retained_live(lambda *args: body, {}, 'arm64')
            self.assertNotIn('RAW_PRIVATE_CANARY', str(error.exception))
            self.assertIsNone(error.exception.__cause__)
            self.assertTrue(error.exception.__suppress_context__)

    def test_terminating_old_operator_pod_is_not_reported_as_having_exited(self):
        _, pods, _, expected, _, kc = self.fixture()
        old = copy.deepcopy(next(row for row in pods if row['metadata']['name']=='actual-operator-pod'))
        old['metadata'].update(name='old-operator-pod', uid='old-operator-pod-uid', deletionTimestamp='2026-12-10T00:00:00Z')
        pods.append(old)
        with self.assertRaises(ValueError): subject.capture_retained_live(kc, expected, 'arm64')

    def test_original_role_aliases_are_metadata_only_and_do_not_rewrite_actual_tags(self):
        documents, _, _, expected, _, kc = self.fixture()
        primary = expected['platform_images']['rbd-api']['image']
        alias = 'another.example/rbd-api@sha256:'+'d'*64
        expected['registry_refs'] = [{'role': 'rbd-api', 'reference': alias, 'alias_of': primary}]
        value = subject.capture_retained_live(kc, expected, 'arm64')
        self.assertEqual(value['native_images']['rbd_api']['approved_references'], sorted([primary, alias]))
        self.assertEqual(value['components']['rbd_api']['spec']['image'], documents[('rbdcomponent', 'rbd-api')]['spec']['image'])
        self.assertEqual(value['native_images']['rbd_api']['reference'], primary)

    def replace_operator(self, documents, pods, expected):
        deployment = documents[('deployment', 'actual-operator')]
        image = expected['platform_images']['rainbond-operator']['image']
        deployment['metadata']['generation'] = 3
        deployment['status']['observedGeneration'] = 3
        deployment['spec']['template']['spec']['containers'][0]['image'] = image
        pod = next(row for row in pods if row['metadata']['name']=='actual-operator-pod')
        pod['metadata']['uid'] = 'actual-new-operator-pod'
        pod['spec']['containers'][0]['image'] = image
        pod['status']['containerStatuses'][0]['imageID'] = 'docker-pullable://registry.example/rainbond-operator@sha256:'+'d'*64

    def observer_fixture(self, scope='current-candidate', admission=None):
        import mq_retention
        documents, pods, sets, expected, calls, kc = self.fixture()
        initial = subject.capture_retained_live(kc, expected, 'arm64')
        mq = mq_retention.capture(kc, 'controlled-actual-mq-scope')
        observe = subject.make_retained_observer(kc, expected, 'arm64', scope, initial, mq, admission=admission)
        return documents, pods, sets, expected, calls, kc, initial, observe

    def test_observer_polls_only_real_operator_transition_then_returns_exact_host_envelope(self):
        documents, pods, _, expected, _, _, initial, observe = self.observer_fixture()
        first = observe('before-phase1')
        self.assertEqual(first['operator_pods'][0]['metadata']['uid'], initial['operator_pods'][0]['metadata']['uid'])
        with patch.object(subject.time, 'sleep', side_effect=lambda _: self.replace_operator(documents, pods, expected)) as sleep:
            changed = observe('after-phase1')
        sleep.assert_called_once()
        self.assertEqual(set(changed), {'schema_version','kind','scope','stage','observed_at','cluster_uid','rbd_system_uid','live','mq','operator_pods'})
        self.assertEqual(changed['kind'], 'rainbond-retained-mq-host-observation')
        self.assertEqual(changed['operator_pods'][0]['metadata']['uid'], 'actual-new-operator-pod')
        self.assertNotIn('admission', changed)
        self.assertEqual(observe('before-phase2')['mq'], first['mq'])
        self.assertEqual(observe('after-phase2')['scope'], 'current-candidate')

    def test_operator_pending_is_retryable_but_observed_four_role_drift_is_not(self):
        documents, pods, _, expected, _, _, _, observe = self.observer_fixture()
        observe('before-phase1')
        old = copy.deepcopy(next(row for row in pods if row['metadata']['name']=='actual-operator-pod'))
        old['metadata'].update(name='terminating-operator',uid='old-terminating-operator',deletionTimestamp='2026-12-10T00:00:00Z')
        self.replace_operator(documents, pods, expected); pods.append(old)
        with patch.object(subject.time, 'sleep', side_effect=lambda _: pods.remove(old)) as sleep:
            value = observe('after-phase1')
        sleep.assert_called_once(); self.assertEqual(value['stage'], 'after-phase1')
        documents[('rbdcomponent','rbd-api')]['spec']['image'] = 'old:regressed'
        with patch.object(subject.time, 'sleep') as sleep, self.assertRaises(ValueError): observe('before-phase2')
        sleep.assert_not_called()

    def test_observer_rejects_mq_process_changes_immediately_and_never_retries_them(self):
        _, pods, _, _, _, _, _, observe = self.observer_fixture()
        observe('before-phase1')
        next(row for row in pods if row['metadata']['name']=='rbd-mq-pod')['status']['containerStatuses'][0]['restartCount'] = 1
        with patch.object(subject.time, 'sleep') as sleep, self.assertRaises(ValueError): observe('after-phase1')
        sleep.assert_not_called()

    def test_observer_scope_stage_and_private_render_inputs_are_strict(self):
        documents, pods, _, expected, calls, kc, initial, observe = self.observer_fixture()
        for stage, raw in (('not-a-stage', None), ('before-phase1', b'private-render'), ('after-phase1', None)):
            before = len(calls)
            with self.assertRaises(ValueError): observe(stage, dry_run_release=raw)
            self.assertEqual(len(calls), before)
        import mq_retention
        mq = mq_retention.capture(kc, 'controlled-actual-mq-scope')
        with self.assertRaises(ValueError):
            subject.make_retained_observer(kc, expected, 'arm64', 'current-candidate', initial, mq, admission=lambda: {})
        with self.assertRaises(ValueError):
            subject.make_retained_observer(kc, expected, 'arm64', 'legacy-official612', initial, mq)

    def test_legacy_observer_uses_fresh_trusted_admission_callback(self):
        calls = []
        def admission(): calls.append(True); return {'actual_actor': 'owned-run', 'writes_blocked': True}
        documents, pods, _, expected, _, _, _, observe = self.observer_fixture('legacy-official612', admission)
        first = observe('before-phase1')
        self.replace_operator(documents, pods, expected)
        second = observe('after-phase1')
        self.assertEqual(first['admission'], second['admission'])
        self.assertEqual(len(calls), 2)

    def test_operator_wait_expires_without_promoting_an_old_ready_pod(self):
        _, _, _, _, _, _, _, observe = self.observer_fixture()
        observe('before-phase1')
        with patch.object(subject.time, 'monotonic', side_effect=[0, 1000]), patch.object(subject.time, 'sleep') as sleep, self.assertRaises(ValueError):
            observe('after-phase1')
        sleep.assert_not_called()

    def test_operator_pod_readiness_lag_may_retry_but_raw_mq_service_changes_may_not(self):
        documents, pods, _, expected, _, _, _, observe = self.observer_fixture()
        observe('before-phase1'); self.replace_operator(documents, pods, expected)
        pod = next(row for row in pods if row['metadata']['name']=='actual-operator-pod')
        pod['status']['containerStatuses'][0]['ready'] = False
        with patch.object(subject.time, 'sleep', side_effect=lambda _: pod['status']['containerStatuses'][0].update(ready=True)) as sleep:
            self.assertEqual(observe('after-phase1')['stage'], 'after-phase1')
        sleep.assert_called_once()
        documents[('service','rbd-mq')]['spec']['clusterIP'] = '10.43.0.99'
        pod['status']['containerStatuses'][0]['ready'] = False
        with patch.object(subject.time, 'sleep') as sleep, self.assertRaises(ValueError): observe('before-phase2')
        sleep.assert_not_called()

    def test_phase1_approved_api_readiness_rollout_waits_for_actual_ready(self):
        documents, pods, _, expected, _, _, _, observe = self.observer_fixture()
        observe('before-phase1'); self.replace_operator(documents, pods, expected)
        api = documents[('deployment','rbd-api')]
        pod = next(row for row in pods if row['metadata']['name']=='rbd-api-pod')
        api['metadata']['generation'] = 3; api['status']['observedGeneration'] = 2
        api['status']['readyReplicas'] = 0; api['status']['availableReplicas'] = 0
        pod['status']['containerStatuses'][0]['ready'] = False
        def complete(_):
            api['status'].update(observedGeneration=3,readyReplicas=1,availableReplicas=1)
            pod['status']['containerStatuses'][0]['ready'] = True
        with patch.object(subject.time, 'sleep', side_effect=complete) as sleep:
            value = observe('after-phase1')
        sleep.assert_called_once()
        self.assertTrue(value['live']['component_pods']['rbd_api'][0]['status']['containerStatuses'][0]['ready'])

    def test_phase2_exact_initial_tag_to_approved_pin_may_wait_for_child_workload(self):
        documents, pods, sets, expected, _, _, _, observe = self.observer_fixture()
        observe('before-phase1'); self.replace_operator(documents, pods, expected)
        observe('after-phase1'); observe('before-phase2')
        target = expected['platform_images']['rbd-api']['image']
        documents[('rbdcomponent','rbd-api')]['spec']['image'] = target
        api = documents[('deployment','rbd-api')]
        api['metadata']['generation'] = 3; api['status']['observedGeneration'] = 2
        pod = next(row for row in pods if row['metadata']['name']=='rbd-api-pod')
        def complete(_):
            api['spec']['template']['spec']['containers'][0]['image'] = target
            api['status']['observedGeneration'] = 3
            rs = copy.deepcopy(next(row for row in sets if row['metadata']['name']=='rbd-api-rs'))
            rs['metadata'].update(name='rbd-api-new-rs',uid='rbd-api-new-rs-uid'); sets.append(rs)
            pod['metadata'].update(uid='rbd-api-new-pod-uid',ownerReferences=[{'kind':'ReplicaSet','uid':rs['metadata']['uid'],'controller':True}])
            pod['spec']['containers'][0]['image'] = target
        with patch.object(subject.time, 'sleep', side_effect=complete) as sleep:
            value = observe('after-phase2')
        sleep.assert_called_once()
        self.assertEqual(value['live']['components']['rbd_api']['spec']['image'], target)
        self.assertEqual(value['live']['component_pods']['rbd_api'][0]['spec']['containers'][0]['image'], target)

    def test_readiness_wait_does_not_hide_bad_native_image_namespace_or_malformed_state(self):
        for fault in ('unapproved-config', 'cross-role-image', 'bad-generation', 'namespace', 'malformed-image-id', 'missing-running-time'):
            with self.subTest(fault=fault):
                documents, pods, _, expected, _, kc, initial, observe = self.observer_fixture()
                observe('before-phase1'); self.replace_operator(documents, pods, expected)
                api = documents[('deployment','rbd-api')]
                api['status']['readyReplicas'] = 0
                pod = next(row for row in pods if row['metadata']['name']=='rbd-api-pod')
                pod['status']['containerStatuses'][0]['ready'] = False
                if fault == 'unapproved-config': pod['status']['containerStatuses'][0]['imageID'] = 'containerd://sha256:'+'f'*64
                if fault == 'cross-role-image': api['spec']['template']['spec']['containers'][0]['image'] = expected['platform_images']['rbd-worker']['image']
                if fault == 'bad-generation': api['status']['observedGeneration'] = '2'
                if fault == 'namespace': documents[('namespace','rbd-system')]['metadata']['uid'] = 'replaced-namespace'
                if fault == 'malformed-image-id': pod['status']['containerStatuses'][0]['imageID'] = False
                if fault == 'missing-running-time': pod['status']['containerStatuses'][0]['state']['running'] = {}
                with self.assertRaises(ValueError) as error:
                    subject._capture(kc, expected, 'arm64', transition_initial=initial)
                self.assertIs(type(error.exception), ValueError)
                with patch.object(subject.time, 'sleep') as sleep, self.assertRaises(ValueError): observe('after-phase1')
                sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()

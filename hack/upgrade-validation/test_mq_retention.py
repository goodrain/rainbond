import copy
import importlib.util
import json
from pathlib import Path
import unittest


SPEC = importlib.util.spec_from_file_location('mq_retention', Path(__file__).with_name('mq_retention.py'))
mq = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mq)


# capability_id: rainbond.upgrade-validation.original-mq-process-retention
class MQRetentionTests(unittest.TestCase):
    def fixture(self):
        image = 'legacy.example/rbd-mq:6.12'
        container = {'name': 'rbd-mq', 'image': image,
                     'env': [{'name': 'PRIVATE_CONFIGURATION', 'value': 'CONFIGURATION_SENTINEL_DO_NOT_REPORT'}]}
        documents = {
            'namespace': {'metadata': {'name': 'rbd-system', 'uid': 'namespace-original'}},
            'rbdcomponent': {'metadata': {'name': 'rbd-mq', 'uid': 'component-original', 'generation': 3},
                             'spec': {'image': image, 'replicas': 1, 'env': container['env']}},
            'deployment': {'metadata': {'name': 'rbd-mq', 'uid': 'deployment-original', 'generation': 7},
                           'spec': {'template': {'metadata': {'labels': {'name': 'rbd-mq'}},
                                                 'spec': {'containers': [container, {'name': 'log-sidecar', 'image': 'sidecar:1'}]}}}},
            'replicasets': {'items': [{'metadata': {'name': 'mq-owned-rs', 'uid': 'replicaset-original',
                                      'ownerReferences': [{'kind': 'Deployment', 'uid': 'deployment-original', 'controller': True}]}}]},
            'pods': {'items': [{'metadata': {'name': 'rbd-mq-pod', 'uid': 'pod-original',
                                'ownerReferences': [{'kind': 'ReplicaSet', 'uid': 'replicaset-original', 'controller': True}]},
                               'spec': {'nodeName': 'native-1', 'containers': [container, {'name': 'log-sidecar', 'image': 'sidecar:1'}]},
                               'status': {'phase': 'Running', 'containerStatuses': [
                                   {'name': 'rbd-mq', 'containerID': 'containerd://original-container',
                                    'imageID': 'legacy.example/rbd-mq@sha256:' + 'a' * 64,
                                    'state': {'running': {'startedAt': '2026-12-01T00:00:00Z'}},
                                    'restartCount': 0, 'ready': True},
                                   {'name': 'log-sidecar', 'containerID': 'containerd://sidecar',
                                    'imageID': 'sidecar@sha256:' + 'b' * 64, 'restartCount': 9, 'ready': False,
                                    'state': {'waiting': {'reason': 'Restarting'}}}]}}]}
        }
        calls = []
        def kc(*arguments):
            calls.append(arguments)
            self.assertIn('get', arguments)
            self.assertFalse(any(value in arguments for value in ('patch', 'delete', 'exec', 'dequeue', 'apply')))
            selected = arguments[arguments.index('get') + 1]
            return json.dumps(documents[selected])
        return documents, kc, calls

    def test_capture_is_readonly_and_reports_updated4_retained_original_mq(self):
        _, kc, calls = self.fixture()
        snapshot = mq.capture(kc, 'ordinary-control-plane-upgrade')
        self.assertEqual(snapshot['scope']['updated_components'], ['rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker'])
        self.assertEqual(snapshot['scope']['retained_component'], 'rbd-mq')
        self.assertEqual(snapshot['component']['image'], 'legacy.example/rbd-mq:6.12')
        self.assertTrue(snapshot['pods'][0]['container']['ready'])
        self.assertEqual(len(calls), 5)
        self.assertNotIn('CONFIGURATION_SENTINEL_DO_NOT_REPORT', json.dumps(snapshot))
        self.assertNotIn('env', snapshot['deployment'])
        proof = mq.verify(snapshot, copy.deepcopy(snapshot))
        self.assertTrue(proof['retained'])
        self.assertEqual(proof['before_sha256'], proof['after_sha256'])

    def test_same_image_with_any_new_mq_process_is_rejected(self):
        documents, kc, _ = self.fixture()
        before = mq.capture(kc, 'signed-four-role-upgrade')
        changes = [
            lambda docs: docs['pods']['items'][0]['metadata'].update(uid='new-pod-same-image'),
            lambda docs: docs['pods']['items'][0]['status']['containerStatuses'][0].update(containerID='containerd://new-process-same-image'),
            lambda docs: docs['pods']['items'][0]['status']['containerStatuses'][0]['state']['running'].update(startedAt='2026-12-10T00:00:00Z'),
            lambda docs: docs['pods']['items'][0]['status']['containerStatuses'][0].update(restartCount=1),
            lambda docs: docs['pods']['items'][0]['status']['containerStatuses'][0].update(imageID='same-tag@sha256:' + 'c' * 64)
        ]
        for change in changes:
            changed = copy.deepcopy(documents)
            change(changed)
            after = mq.capture(lambda *args: json.dumps(changed[args[args.index('get') + 1]]), 'signed-four-role-upgrade')
            with self.subTest(changed=after['pods'][0]), self.assertRaises(ValueError):
                mq.verify(before, after)

    def test_any_namespace_component_or_deployment_identity_configuration_change_rejects(self):
        documents, kc, _ = self.fixture()
        before = mq.capture(kc, 'all-business-builds')
        changes = [lambda d: d['namespace']['metadata'].update(uid='another-cluster'),
                   lambda d: d['rbdcomponent']['metadata'].update(uid='new-component'),
                   lambda d: d['rbdcomponent']['metadata'].update(generation=4),
                   lambda d: d['rbdcomponent']['spec'].update(image='candidate-new-mq:6.13'),
                   lambda d: d['rbdcomponent']['spec'].update(replicas=2),
                   lambda d: d['deployment']['metadata'].update(uid='new-deployment'),
                   lambda d: d['deployment']['metadata'].update(generation=8),
                   lambda d: d['deployment']['spec']['template']['metadata'].update(annotations={'changed': 'true'})]
        for change in changes:
            altered = copy.deepcopy(documents); change(altered)
            with self.subTest(altered=change), self.assertRaises(ValueError):
                after = mq.capture(lambda *args: json.dumps(altered[args[args.index('get') + 1]]), 'all-business-builds')
                mq.verify(before, after)

    def test_main_container_named_or_unique_image_match_and_sidecar_restarts_do_not_false_fail(self):
        documents, kc, _ = self.fixture()
        before = mq.capture(kc, 'business-builds')
        documents['pods']['items'][0]['status']['containerStatuses'][1].update(restartCount=100, containerID='containerd://sidecar-restarted')
        self.assertTrue(mq.verify(before, mq.capture(kc, 'business-builds'))['retained'])
        documents['pods']['items'][0]['spec']['containers'][0]['name'] = 'actual-queue-server'
        documents['pods']['items'][0]['status']['containerStatuses'][0]['name'] = 'actual-queue-server'
        self.assertEqual(mq.capture(kc, 'business-builds')['pods'][0]['container']['name'], 'actual-queue-server')
        documents['pods']['items'][0]['spec']['containers'][1]['image'] = documents['rbdcomponent']['spec']['image']
        with self.assertRaises(ValueError):
            mq.capture(kc, 'business-builds')

    def test_non_deleting_owned_mq_pods_are_required_not_foreign_or_terminating_ones(self):
        documents, kc, _ = self.fixture()
        foreign = copy.deepcopy(documents['pods']['items'][0])
        foreign['metadata'].update(uid='foreign-same-name-image', name='foreign-pod',
                                   ownerReferences=[{'kind': 'ReplicaSet', 'uid': 'unrelated-replicaset', 'controller': True}])
        documents['pods']['items'].append(foreign)
        self.assertEqual(len(mq.capture(kc, 'control-plane')['pods']), 1)
        documents['pods']['items'][0]['metadata']['deletionTimestamp'] = '2026-12-10T00:00:00Z'
        with self.assertRaises(ValueError):
            mq.capture(kc, 'control-plane')

    def test_object_key_order_and_pod_list_order_do_not_change_the_public_fingerprint(self):
        documents, kc, _ = self.fixture()
        second = copy.deepcopy(documents['pods']['items'][0])
        second['metadata'].update(name='rbd-mq-second-pod', uid='second-pod-original')
        second['status']['containerStatuses'][0]['containerID'] = 'containerd://second-original-container'
        documents['pods']['items'].append(second)
        before = mq.capture(kc, 'ordinary-control-plane')
        documents['pods']['items'].reverse()
        documents['rbdcomponent']['spec'] = dict(reversed(list(documents['rbdcomponent']['spec'].items())))
        after = mq.capture(kc, 'ordinary-control-plane')
        self.assertEqual(before, after)
        self.assertEqual(mq.verify(before, after)['pod_count'], 2)

    def test_missing_required_resource_identity_or_new_mq_pod_is_never_retention(self):
        documents, kc, _ = self.fixture()
        before = mq.capture(kc, 'all-business')
        for resource, field in [('namespace', 'uid'), ('rbdcomponent', 'uid'), ('rbdcomponent', 'generation'),
                                ('deployment', 'uid'), ('deployment', 'generation')]:
            altered = copy.deepcopy(documents); del altered[resource]['metadata'][field]
            with self.subTest(resource=resource, field=field), self.assertRaises(ValueError):
                mq.capture(lambda *args: json.dumps(altered[args[args.index('get') + 1]]), 'all-business')
        additional = copy.deepcopy(documents['pods']['items'][0])
        additional['metadata'].update(name='added-mq-pod', uid='added-pod')
        additional['status']['containerStatuses'][0]['containerID'] = 'containerd://new-additional-process'
        documents['pods']['items'].append(additional)
        with self.assertRaises(ValueError):
            mq.verify(before, mq.capture(kc, 'all-business'))

    def test_empty_or_not_running_main_process_and_malformed_public_snapshots_fail_closed(self):
        documents, kc, _ = self.fixture()
        valid = mq.capture(kc, 'ordinary-upgrade')
        for field in ('containerID', 'imageID', 'state', 'restartCount', 'ready'):
            altered = copy.deepcopy(documents)
            del altered['pods']['items'][0]['status']['containerStatuses'][0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                mq.capture(lambda *args: json.dumps(altered[args[args.index('get') + 1]]), 'ordinary-upgrade')
        for change in (lambda d: d['component'].update(generation=True),
                       lambda d: d['pods'][0]['container'].update(restart_count=True),
                       lambda d: d['pods'][0]['container'].update(ready=False),
                       lambda d: d['pods'][0]['container'].update(running_started_at=''),
                       lambda d: d.update(schema_version=True), lambda d: d.update(pods=[])):
            malformed = copy.deepcopy(valid); change(malformed)
            with self.subTest(change=change), self.assertRaises(ValueError):
                mq.verify(malformed, copy.deepcopy(malformed))


if __name__ == '__main__':
    unittest.main()

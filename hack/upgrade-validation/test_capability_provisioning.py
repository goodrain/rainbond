import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import capability_provisioning as provisioning


class ProvisioningTests(unittest.TestCase):
    def fixture(self, root, mode='WaitForFirstConsumer'):
        trust = root/'trust.json'; trust.write_bytes(b'{"trusted-public-keys.json":"[]"}\n')
        digest = hashlib.sha256(trust.read_bytes()).hexdigest()
        image = 'registry.example/rbd-api@sha256:'+'a'*64
        blueprint = {'schema_version': 1, 'kind': 'rainbond-bootstrap-blueprint',
                     'namespace': 'rbd-system', 'release': 'rainbond',
                     'pvc': {'name': 'offline-packages', 'access_modes': ['ReadWriteOnce'], 'storage_gi': 10,
                             'storage_class': '', 'storage_class_policy': 'existing-default'},
                     'trust': {'config_map': 'rbd-offline-trust', 'public_trust_sha256': digest},
                     'values': {'Component': {'rbd_api': {'image': image}},
                                'offlineUpgrade': {'enabled': True, 'existingClaim': 'offline-packages',
                                'storageGi': 10, 'storageClass': '', 'runnerImage': image}}}
        objects = {'pvc': None, 'configmap': None,
                   'storageclasses': {'items': [{'metadata': {'name': 'local-path', 'uid': 'sc',
                       'annotations': {'storageclass.kubernetes.io/is-default-class': 'true'}},
                       'provisioner': 'rancher.io/local-path', 'volumeBindingMode': mode}]},
                   'nodes': {'items': [{'metadata': {'name': 'node', 'uid': 'node-uid'},
                       'status': {'nodeInfo': {'architecture': 'arm64', 'operatingSystem': 'linux'},
                                  'conditions': [{'type': 'Ready', 'status': 'True'}]}}]}}
        applied = []
        def kc(*argv):
            args = list(argv)
            if 'exec' in args:
                if 'printenv' in args:
                    environment = {row['name']: row['value'] for row in objects['pods']['items'][0]['spec']['containers'][0]['env']}
                    return ''.join(environment[name]+'\n' for name in args[args.index('printenv')+1:])
                return ''
            kind = args[args.index('get')+1]
            item = objects[kind]
            return '' if item is None else json.dumps(item)
        def apply(value):
            applied.append(value)
            if value['kind'] == 'PersistentVolumeClaim':
                objects['pvc'] = {**value, 'metadata': {**value['metadata'], 'uid': 'claim-uid'}, 'status': {'phase': 'Pending'}}
            else:
                objects['configmap'] = {**value, 'metadata': {**value['metadata'], 'uid': 'trust-uid'}}
        expected = {'platform_images': {'rbd-api': {'image': image, 'children': {'arm64': 'registry.example/rbd-api@sha256:'+'b'*64},
                                                  'configs': {'arm64': 'sha256:'+'c'*64}}}}
        inventory = lambda ref, arch: {'reference': ref, 'digests': ['sha256:'+value*64 for value in 'abc']}
        return blueprint, trust, expected, objects, applied, kc, apply, inventory

    def test_real_wffc_preparation_may_remain_pending_but_never_claims_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            blueprint, trust, expected, objects, applied, kc, apply, inventory = self.fixture(Path(temporary).resolve())
            result = provisioning.provision(blueprint, trust, expected, 'arm64', kc=kc, apply=apply, image_inventory=inventory)
            self.assertFalse(result['ready_for_package_api'])
            self.assertEqual(result['pvc_phase'], 'Pending')
            self.assertEqual(result['volume_binding_mode'], 'WaitForFirstConsumer')
            self.assertEqual([value['kind'] for value in applied], ['PersistentVolumeClaim', 'ConfigMap'])
            self.assertEqual(result['public_trust_source_sha256'], blueprint['trust']['public_trust_sha256'])
            self.assertEqual(objects['configmap']['data'], json.loads(trust.read_bytes()))

    def test_ambiguous_default_and_wrong_existing_claim_or_trust_are_rejected(self):
        for fault in ('two-defaults', 'wrong-claim', 'wrong-trust', 'source-tampered', 'wrong-runner'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                blueprint, trust, expected, objects, applied, kc, apply, inventory = self.fixture(Path(temporary).resolve())
                if fault == 'two-defaults': objects['storageclasses']['items'] *= 2
                if fault == 'wrong-claim': objects['pvc'] = {'metadata': {'uid': 'other'}, 'spec': {'storageClassName': 'other'}}
                if fault == 'wrong-trust': objects['configmap'] = {'metadata': {'uid': 'other'}, 'data': {'wrong': 'keys'}}
                if fault == 'source-tampered': trust.write_text('{}')
                if fault == 'wrong-runner': blueprint['values']['offlineUpgrade']['runnerImage'] += 'bad'
                with self.assertRaises(ValueError):
                    provisioning.provision(blueprint, trust, expected, 'arm64', kc=kc, apply=apply, image_inventory=inventory)

    def test_pending_immediate_claim_is_not_accepted_as_prepared(self):
        with tempfile.TemporaryDirectory() as temporary:
            blueprint, trust, expected, objects, applied, kc, apply, inventory = self.fixture(Path(temporary).resolve(), 'Immediate')
            with self.assertRaises(ValueError):
                provisioning.provision(blueprint, trust, expected, 'arm64', kc=kc, apply=apply, image_inventory=inventory)

    def test_kubernetes_canonical_binary_quantity_preserves_the_reviewed_size(self):
        claim = {'metadata': {'name': 'packages', 'namespace': 'rbd-system', 'uid': 'claim'},
                 'spec': {'storageClassName': 'local', 'accessModes': ['ReadWriteOnce'],
                          'resources': {'requests': {'storage': '1Ti'}}}}
        provisioning.validate_claim(claim, 'packages', 'local', '1024Gi')
        claim['spec']['resources']['requests']['storage'] = '1023Gi'
        with self.assertRaises(ValueError): provisioning.validate_claim(claim, 'packages', 'local', '1024Gi')

    def test_only_real_bound_volume_and_ready_candidate_consumer_authorize_package_api(self):
        for fault in (None, 'approved-alias', 'unapproved-alias', 'wrong-role-alias', 'pending', 'replaced-claim', 'wrong-pv', 'no-mount', 'old-pod',
                      'disabled', 'wrong-root', 'subpath', 'shadow', 'not-controller', 'stale-generation'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                blueprint, trust, expected, objects, applied, kc, apply, inventory = self.fixture(Path(temporary).resolve())
                prepared = provisioning.provision(blueprint, trust, expected, 'arm64', kc=kc, apply=apply, image_inventory=inventory)
                objects['pvc']['status']['phase'] = 'Bound'
                objects['pvc']['spec']['volumeName'] = 'package-volume'
                objects['pv'] = {'metadata': {'name': 'package-volume', 'uid': 'pv-uid'},
                    'spec': {'claimRef': {'uid': 'claim-uid'}, 'storageClassName': 'local-path'}}
                objects['deployment'] = {'metadata': {'uid': 'api-deployment', 'generation': 2},
                    'spec': {'replicas': 1, 'selector': {'matchLabels': {'app': 'rbd-api'}}},
                    'status': {'observedGeneration': 2, 'replicas': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1}}
                objects['replicasets'] = {'items': [{'metadata': {'uid': 'api-rs', 'ownerReferences': [{'kind': 'Deployment', 'uid': 'api-deployment', 'controller': True}]}}]}
                image = expected['platform_images']['rbd-api']['image']
                objects['pods'] = {'items': [{'metadata': {'name': 'api-pod', 'uid': 'api-pod-uid',
                    'ownerReferences': [{'kind': 'ReplicaSet', 'uid': 'api-rs', 'controller': True}]}, 'spec': {'nodeName': 'node',
                    'volumes': [{'name': 'packages', 'persistentVolumeClaim': {'claimName': 'offline-packages'}}],
                    'containers': [{'name': 'rbd-api', 'image': image, 'volumeMounts': [{'name': 'packages', 'mountPath': '/offline-upgrades'}],
                        'env': [{'name': name, 'value': value} for name, value in {'OFFLINE_UPGRADE_ENABLED': 'true',
                            'OFFLINE_UPGRADE_ROOT': '/offline-upgrades', 'OFFLINE_UPGRADE_PVC': 'offline-packages',
                            'OFFLINE_UPGRADE_RUNNER_IMAGE': image}.items()]}]},
                    'status': {'containerStatuses': [{'name': 'rbd-api', 'ready': True, 'imageID': 'containerd://sha256:'+'c'*64}]}}]}
                if fault == 'pending': objects['pvc']['status']['phase'] = 'Pending'
                if fault == 'replaced-claim': objects['pvc']['metadata']['uid'] = 'replacement'
                if fault == 'wrong-pv': objects['pv']['spec']['claimRef']['uid'] = 'wrong'
                if fault == 'no-mount': objects['pods']['items'][0]['spec']['containers'][0]['volumeMounts'] = []
                if fault == 'old-pod': objects['pods']['items'][0]['spec']['containers'][0]['image'] = 'old'
                container = objects['pods']['items'][0]['spec']['containers'][0]
                if fault in ('approved-alias', 'unapproved-alias', 'wrong-role-alias'):
                    alias = 'alias.example/rbd-api@sha256:'+'d'*64
                    expected['registry_refs'] = ([] if fault == 'unapproved-alias' else
                        [{'role': 'rbd-worker' if fault == 'wrong-role-alias' else 'rbd-api', 'reference': alias, 'alias_of': image}])
                    blueprint['values']['Component']['rbd_api']['image'] = alias
                    container['image'] = alias
                if fault == 'disabled': container['env'][0]['value'] = 'false'
                if fault == 'wrong-root': container['volumeMounts'][0]['mountPath'] = '/grdata/offline'
                if fault == 'subpath': container['volumeMounts'][0]['subPath'] = 'other-workspace'
                if fault == 'shadow': container['volumeMounts'].append({'name': 'other', 'mountPath': '/offline-upgrades/packages'})
                if fault == 'not-controller': objects['pods']['items'][0]['metadata']['ownerReferences'][0]['controller'] = False
                if fault == 'stale-generation': objects['deployment']['status']['observedGeneration'] = 1
                if fault in (None, 'approved-alias'):
                    result = provisioning.verify_ready(blueprint, prepared, expected, kc=kc)
                    self.assertTrue(result['ready_for_package_api'])
                    self.assertEqual(result['actual_consumer_pod_uids'], ['api-pod-uid'])
                else:
                    with self.assertRaises(ValueError): provisioning.verify_ready(blueprint, prepared, expected, kc=kc)


if __name__ == '__main__':
    unittest.main()

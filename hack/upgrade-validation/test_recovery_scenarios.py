"""Recovery harness safety and truthful-result checks; no platform is installed."""
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch
import urllib.error

import recovery_scenarios as scenarios

ORDINARY_ROLES = {'rbd-api': 'rbd-api', 'rbd-chaos': 'rbd-chaos', 'rbd-worker': 'rbd-worker', 'rbd-app-ui': 'rainbond'}


class Response:
    def __init__(self, value, status=200):
        self.status = status
        self.body = json.dumps(value).encode()

    def __enter__(self): return self
    def __exit__(self, *_): return None
    def read(self, size): return self.body[:size]


@contextmanager
def factory(client):
    yield client


class RecoveryBoundaryTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.recovery-fault-boundaries
    def test_non_official_host_cannot_start_any_fault(self):
        context = {'environment': {}, 'architecture': 'arm64'}
        with patch.object(scenarios, 'command') as command, self.assertRaises(ValueError):
            scenarios.validate_context(context)
        command.assert_not_called()
        for operation in (scenarios.bad_hash, scenarios.insufficient_space,
                          lambda value: scenarios.dependency_rejection_and_retry(value, 'missing-sdk'),
                          lambda value: scenarios.upload_resume_after_process_restart(value, 'rbd-api'),
                          scenarios.wrong_architecture_rejection):
            with self.assertRaises(ValueError): operation(context)

    def test_bridge_absence_and_same_images_are_never_a_real_self_upgrade_or_rollback(self):
        result = scenarios.support_boundaries({'platform': '/current-signed-platform.tar',
                                             'environment_a': {}, 'environment_b': {}})
        self.assertFalse(result['genuine_self_upgrade_supported'])
        self.assertFalse(result['rollback_supported'])
        self.assertFalse(result['wrong_architecture_supported'])
        self.assertIn('signed_different_image_bridge', result['missing_inputs'])
        self.assertIn('recoverable_source_schema_backup', result['missing_inputs'])
        with self.assertRaises(ValueError):
            scenarios.support_boundaries({'reviewed_recovery_bridge': {'reviewed': True}})

    def test_http_failures_preserve_status_in_memory_but_never_count_network_errors_as_rejection(self):
        body = b'{"msg":"insufficient space for archive"}'
        opener = lambda request, timeout: (_ for _ in ()).throw(urllib.error.HTTPError(
            request.full_url, 503, 'Unavailable', {}, io.BytesIO(body)))
        client = types.SimpleNamespace(base='http://127.0.0.1:12345/v2/cluster/offline',
                                       authorization='$REGION_AUTHORIZATION', opener=opener)
        status, value = scenarios.request_status(client, 'POST', '/packages', {'name': 'space.tar', 'size': 9})
        scenarios.require_rejection(status, value, 503, r'insufficient space')
        with self.assertRaises(ValueError): scenarios.require_rejection(200, {'bean': {}}, 503, r'insufficient space')
        with self.assertRaises(ValueError): scenarios.require_rejection(503, {'msg': 'other failure'}, 503, r'insufficient space')
        client.opener = lambda *args, **kwargs: (_ for _ in ()).throw(urllib.error.URLError('unreachable'))
        with self.assertRaises(ValueError): scenarios.request_status(client, 'POST', '/packages', {})

    def test_error_requests_are_loopback_only_and_redirects_cannot_be_success(self):
        for base in ('http://customer.invalid/v2/cluster/offline', 'https://example.invalid/v2/cluster/offline',
                     'http://127.0.0.1:1234/other', 'http://$USER:$REGION_AUTHORIZATION@127.0.0.1/v2/cluster/offline'):
            client = types.SimpleNamespace(base=base, authorization='$REGION_AUTHORIZATION', opener=lambda *args, **kwargs: Response({}))
            with self.subTest(base=base), self.assertRaises(ValueError): scenarios.request_status(client, 'POST', '/packages', {})
        client = types.SimpleNamespace(base='http://127.0.0.1:1234/v2/cluster/offline', authorization='$REGION_AUTHORIZATION',
                                       opener=lambda *args, **kwargs: Response({}, 302))
        with self.assertRaises(ValueError): scenarios.request_status(client, 'POST', '/packages', {})


class FileFaultTests(unittest.TestCase):
    @staticmethod
    def local_command(argv, *, input_data=None, **kwargs):
        # Exercise the exact privileged worker against only this temporary fixture.
        return subprocess.check_output([str(item) for item in argv[2:]], input=input_data,
                                       stderr=subprocess.DEVNULL).decode()

    def fixture(self, directory):
        root = Path(directory).resolve() / 'cnb'
        target = root / 'releases' / ('a' * 64) / 'arm64' / 'runtime' / 'sdk.tar.gz'
        target.parent.mkdir(parents=True); target.write_bytes(b'original-synthetic-sdk')
        return root, target, hashlib.sha256(target.read_bytes()).hexdigest()

    # capability_id: rainbond.upgrade-validation.recovery-file-restoration
    def test_missing_file_is_restored_on_success_and_exception_without_copy_or_mode_change(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                root, target, checksum = self.fixture(directory)
                original = target.stat()
                try:
                    with scenarios.file_fault(root, target, 'rbacc123a1', 'missing', checksum, commander=self.local_command):
                        self.assertFalse(target.exists())
                        if fail: raise RuntimeError('synthetic scenario failure')
                except RuntimeError:
                    self.assertTrue(fail)
                self.assertEqual(target.read_bytes(), b'original-synthetic-sdk')
                self.assertEqual(target.stat().st_ino, original.st_ino)
                self.assertEqual(target.stat().st_mode, original.st_mode)
                self.assertFalse((root / '.recovery-rbacc123a1').exists())

    def test_empty_marker_is_created_and_then_original_is_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / 'cnb'; root.mkdir()
            marker = root / ('.ready-' + 'a' * 64 + '-arm64'); marker.write_bytes(b'b' * 64)
            checksum = hashlib.sha256(marker.read_bytes()).hexdigest()
            with scenarios.file_fault(root, marker, 'rbacc123a1', 'empty', checksum, commander=self.local_command):
                self.assertEqual(marker.read_bytes(), b'')
            self.assertEqual(marker.read_bytes(), b'b' * 64)

    def test_link_foreign_location_and_existing_private_backup_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root, target, checksum = self.fixture(directory)
            link = target.with_name('linked-sdk'); link.symlink_to(target)
            with self.assertRaises((ValueError, subprocess.SubprocessError)):
                with scenarios.file_fault(root, link, 'rbacc123a1', 'missing', checksum, commander=self.local_command): pass
            self.assertTrue(target.exists())
            with self.assertRaises(ValueError):
                with scenarios.file_fault(root, Path('/etc/passwd'), 'rbacc123a1', 'missing', checksum, commander=self.local_command): pass
            (root / '.recovery-rbacc123a1').mkdir()
            with self.assertRaises((ValueError, subprocess.SubprocessError)):
                with scenarios.file_fault(root, target, 'rbacc123a1', 'missing', checksum, commander=self.local_command): pass
            self.assertTrue((root / '.recovery-rbacc123a1').is_dir())
            self.assertTrue(target.exists())

    def test_restoration_refuses_to_delete_a_foreign_file_created_at_faulted_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root, target, checksum = self.fixture(directory)
            with self.assertRaises((ValueError, subprocess.SubprocessError)):
                with scenarios.file_fault(root, target, 'rbacc123a1', 'missing', checksum, commander=self.local_command):
                    target.write_bytes(b'foreign-concurrent-file')
            self.assertEqual(target.read_bytes(), b'foreign-concurrent-file')
            self.assertEqual((root / '.recovery-rbacc123a1' / 'payload').read_bytes(), b'original-synthetic-sdk')


class OperationTests(unittest.TestCase):
    def context(self, operations):
        client = types.SimpleNamespace(request=lambda method, path, *args, **kwargs: operations.pop(0))
        return {'client_factory': lambda: factory(client), 'sleep': lambda _: None,
                'clock': lambda: 0, 'operation_timeout': 1}

    # capability_id: rainbond.upgrade-validation.recovery-operation-truth
    def test_accepted_pending_or_unrelated_failure_cannot_be_negative_success(self):
        context = self.context([{'id': 'op', 'package_id': 'pkg', 'action': 'platform', 'status': 'succeeded'}])
        with self.assertRaises(ValueError): scenarios.wait_terminal(context, 'op', 'pkg', 'platform', expected_failure=True)
        context = self.context([{'id': 'other', 'package_id': 'pkg', 'action': 'platform', 'status': 'failed'}])
        with self.assertRaises(ValueError): scenarios.wait_terminal(context, 'op', 'pkg', 'platform', expected_failure=True)
        context = self.context([{'id': 'op', 'package_id': 'pkg', 'action': 'platform', 'status': 'partial_failed',
                                 'error': 'network unavailable', 'steps': []}])
        with self.assertRaises(ValueError): scenarios.dependency_failure(
            scenarios.wait_terminal(context, 'op', 'pkg', 'platform', expected_failure=True))
        with self.assertRaises(ValueError):
            scenarios.dependency_failure({'status': 'partial_failed', 'error': 'dependency/mirror/hash/space preflight failed',
                                         'steps': [{'name': 'verified'}, {'name': 'images_imported'}]})
        with self.assertRaises(ValueError): scenarios.dependency_failure({'status': 'partial_failed',
            'error': 'dependency preflight failed', 'steps': [{'name': 'component_rbd-api'}]})

    def test_generic_dependency_prefix_cannot_promote_deadline_pull_or_pod_failure(self):
        for reason in ('job deadline exceeded', 'ImagePullBackOff', 'PodFailure', 'OOMKilled'):
            operation = {'status': 'partial_failed', 'error': 'dependency/mirror/hash/space preflight failed: ' + reason, 'steps': []}
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                scenarios.dependency_failure(operation)

    def test_retry_must_keep_operation_identity_and_advance_real_attempt(self):
        previous = {'id': 'op', 'package_id': 'pkg', 'action': 'platform', 'attempt': 1}
        scenarios.require_retry(previous, dict(previous, attempt=2, status='pending'))
        for changed in ({'id': 'other'}, {'attempt': 1}, {'status': 'succeeded'}, {'package_id': 'other'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                scenarios.require_retry(previous, {**previous, 'attempt': 2, 'status': 'pending', **changed})

    def test_declared_space_probe_is_bounded_and_never_fills_the_disk(self):
        self.assertEqual(scenarios.space_request_size(30 * 1024**3), 15 * 1024**3 + 1)
        self.assertIsNone(scenarios.space_request_size(100 * 1024**3))
        with self.assertRaises(ValueError): scenarios.space_request_size(-1)


class SyntheticCluster:
    """An API/Kube boundary fixture, never emitted as real release evidence."""
    def __init__(self, temporary):
        self.root = Path(temporary).resolve()
        self.snapshot = 'a' * 64
        self.cnb = self.root/'grdata/cnb'
        self.sdk = self.cnb/'releases'/self.snapshot/'arm64/runtime/sdk.tgz'
        self.sdk.parent.mkdir(parents=True); self.sdk.write_bytes(b'synthetic-retained-sdk')
        self.marker = self.cnb/('.ready-'+self.snapshot+'-arm64'); self.marker.write_bytes(b'b' * 64)
        self.inventory = {'schema_version': 1, 'archive_sha256': 'b' * 64, 'files': {
            'runtime/sdk.tgz': {'size': self.sdk.stat().st_size, 'sha256': hashlib.sha256(self.sdk.read_bytes()).hexdigest()}}}
        (self.sdk.parents[1]/'.offline-files.json').write_text(json.dumps(self.inventory))
        self.platform = self.root/'platform.tar'; self.platform.write_bytes(b'synthetic-signed-platform-body')
        self.environment = self.root/'environment-a.tar'; self.environment.write_bytes(b'synthetic-signed-environment-body')
        self.output = self.root/'evidence'; self.output.mkdir()
        self.packages, self.operations, self.requests, self.restarts = {}, {}, [], []
        self.verifier_jobs, self.verifier_pods, self.verifier_logs, self.verifier_attempts = {}, {}, {}, set()
        self.executor_jobs = {}
        self.kube_requests = []
        self.mq = {'image': 'legacy.example/rbd-mq:v6.12.0-release', 'cr_uid': 'mq-cr-original', 'cr_generation': 2,
                   'deployment_uid': 'mq-deployment-original', 'deployment_generation': 3,
                   'container_id': 'containerd://mq-original-process', 'image_id': 'legacy.example/rbd-mq@sha256:'+'f'*64,
                   'started_at': '2026-12-01T00:00:00Z', 'restart_count': 0}

        self.identities = {role: role+'-original' for role in scenarios.runtime.RUNTIME_ROLES}
        self.images = {role: {'image': 'internal.example/'+role+':v6.13.0-release@sha256:'+'c'*64,
            'children': {'arm64': 'internal.example/'+role+':v6.13.0-release@sha256:'+'d'*64}, 'configs': {'arm64': 'sha256:'+'e'*64}}
            for role in scenarios.runtime.RUNTIME_ROLES}
        self.base = 'http://127.0.0.1:12345/v2/cluster/offline'
        self.authorization = '$REGION_AUTHORIZATION'
        self.host = types.SimpleNamespace(upload=self.upload)
        self.context = {'environment': {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
            'GITHUB_SHA': '1'*40, 'GITHUB_EVENT_NAME': 'workflow_dispatch', 'RUNNER_TEMP': str(self.root)}, 'architecture': 'arm64',
            'client_factory': lambda: factory(self), 'host': self.host, 'kc': self.kc, 'output': self.output,
            'materials': {'platform': str(self.platform), 'environment_a': {'archive': str(self.environment),
                'archive_ref': {'sha256': hashlib.sha256(self.environment.read_bytes()).hexdigest()}}},
            'platform_archive_sha256': hashlib.sha256(self.platform.read_bytes()).hexdigest(),
            'expected': {'version': 'v6.13.0-release', 'entrypoints_sha256': 'f'*64,
                'source_commits': {'rainbond': '1'*40}, 'platform_images': self.images,
                'registry_refs': [{'role': role, 'reference': item['image']} for role, item in self.images.items()]}}

    def pod(self, role):
        spec = {'containers': [{'name': role, 'image': self.images[role]['image'],
                 'volumeMounts': [{'name': 'grdata', 'mountPath': '/grdata'}]}],
                'volumes': [{'name': 'grdata', 'hostPath': {'path': str(self.cnb.parent)}}]}
        if role == 'rbd-mq':
            spec['nodeName'] = 'synthetic-node'; spec['containers'][0]['image'] = self.mq['image']
            return {'metadata': {'name': role+'-pod', 'uid': self.identities[role],
                    'ownerReferences': [{'kind': 'ReplicaSet', 'uid': 'mq-rs-original', 'controller': True}]}, 'spec': spec,
                    'status': {'phase': 'Running', 'containerStatuses': [{'name': role, 'containerID': self.mq['container_id'],
                        'imageID': self.mq['image_id'], 'ready': True, 'restartCount': self.mq['restart_count'],
                        'state': {'running': {'startedAt': self.mq['started_at']}}}]}}
        return {'metadata': {'name': role+'-pod', 'uid': self.identities[role]}, 'spec': spec,
                'status': {'containerStatuses': [{'name': role, 'imageID': 'internal.example/'+role+'@sha256:'+'d'*64, 'ready': True}]}}

    def kc(self, *values):
        self.kube_requests.append(values)
        if 'namespace' in values: return json.dumps({'metadata': {'name': 'rbd-system', 'uid': 'system-namespace-original'}})
        if 'rbdcomponent' in values and 'rbd-mq' in values:
            return json.dumps({'metadata': {'name': 'rbd-mq', 'uid': self.mq['cr_uid'], 'generation': self.mq['cr_generation']}, 'spec': {'image': self.mq['image'], 'replicas': 1}})
        if 'deployment' in values and 'rbd-mq' in values:
            return json.dumps({'metadata': {'name': 'rbd-mq', 'uid': self.mq['deployment_uid'], 'generation': self.mq['deployment_generation']},
                'spec': {'template': {'metadata': {'labels': {'name': 'rbd-mq'}}, 'spec': self.pod('rbd-mq')['spec']}}})
        if 'replicasets' in values:
            return json.dumps({'items': [{'metadata': {'name': 'mq-rs-original', 'uid': 'mq-rs-original',
                'ownerReferences': [{'kind': 'Deployment', 'uid': self.mq['deployment_uid'], 'controller': True}]}}]})
        if values[:2] == ('get', 'nodes'): return json.dumps({'items': [{'metadata': {'name': 'synthetic-node'}, 'status': {'nodeInfo': {'architecture': 'arm64'}}}]})
        if 'rbdcomponents' in values:
            return json.dumps({'items': [{'metadata': {'name': name, 'uid': name+'-cr', 'generation': 1},
                'spec': {'image': self.images[role]['image']}} for name, role in scenarios.ROLES.items()]})
        if 'configmap' in values:
            if 'rbd-cnb-active-environment' in values: return json.dumps({'data': {'snapshot_id': self.snapshot, 'revision': 'revision-1'}})
            return json.dumps({'immutable': True, 'data': {'snapshot.json': json.dumps({'id': self.snapshot})}})
        if 'jobs' in values:
            rows = list(self.verifier_jobs.values())
            if scenarios.VERIFIER_LABEL not in values: rows += list(self.executor_jobs.values())
            return json.dumps({'items': rows})
        if 'job' in values: return json.dumps(self.executor_jobs[values[values.index('job')+1]])
        if 'logs' in values: return self.verifier_logs[values[values.index('logs')+1]]
        if 'pods' in values:
            selector = next((value for value in values if value.startswith('job-name=')), None)
            if selector:
                name = selector.split('=', 1)[1]
                return json.dumps({'items': [pod for pod in self.verifier_pods.values() if pod['metadata']['labels']['job-name'] == name]})
            roles = ('rbd-chaos',) if 'name=rbd-chaos' in values else self.identities
            return json.dumps({'items': [self.pod(role) for role in roles] + ([] if 'name=rbd-chaos' in values else list(self.verifier_pods.values()))})
        if 'restart' in values:
            role = values[-1].split('/')[-1]; self.identities[role] += '-restarted'; self.restarts.append(role); return ''
        if 'rollout' in values: return ''
        if 'exec' in values: return 'Filesystem 1024-blocks Used Available Capacity Mounted\nfixture 50000000 10000000 30000000 25% /offline-upgrades\n'
        raise AssertionError('unexpected synthetic Kubernetes call')

    def request(self, method, path, value=None, *, body=None, headers=None):
        self.requests.append((method, path))
        if path == '/build-environments': return {'active_id': self.snapshot}
        if path == '/operations' and method == 'GET': return list(self.operations.values())
        if path == '/packages' and method == 'POST':
            identifier = 'package'+str(len(self.packages)+1)
            self.packages[identifier] = {'id': identifier, **value, 'offset': 0, 'status': 'uploading', '_data': b''}
            return dict(self.packages[identifier])
        if path.startswith('/packages/'):
            package_id = path.split('/')[2]; package = self.packages[package_id]
            if path.endswith('/content'):
                assert headers['Upload-Offset'] == str(package['offset'])
                package['_data'] += body; package['offset'] += len(body)
            elif path.endswith('/complete'):
                if hashlib.sha256(package['_data']).hexdigest() != package['sha256']:
                    package.update(status='invalid', error='uploaded archive SHA256 or size mismatch')
                else: package.update(status='ready', kind='build-environment')
            elif path.endswith('/plans'):
                return {'id': package_id+'-plan', 'package_id': package_id, 'action': 'platform', 'can_execute': True,
                        'checks': [{'name': 'active_environment', 'status': 'passed'}],
                        'changes': [{'component': name, 'target': self.images[role]['image']} for name, role in scenarios.ROLES.items()]}
            return dict(package)
        if path == '/operations' and method == 'POST':
            package_id = value['plan_id'].removesuffix('-plan'); identifier = 'operation'+str(len(self.operations)+1)
            self.operations[identifier] = {'id': identifier, 'package_id': package_id, 'action': 'platform', 'attempt': 1, 'status': 'pending'}
            self.create_executor(self.operations[identifier])
            return dict(self.operations[identifier])
        if path.startswith('/operations/'):
            operation = self.operations[path.split('/')[2]]
            if path.endswith('/retry'):
                operation.update(attempt=operation['attempt']+1, status='pending'); self.create_executor(operation); return dict(operation)
            if not self.sdk.exists() or not self.marker.exists() or self.marker.stat().st_size == 0:
                operation.update(status='partial_failed', error='dependency/mirror/hash/space preflight failed', steps=[{'name': 'verified'}, {'name': 'images_imported'}])
                if (operation['id'], operation['attempt']) not in self.verifier_attempts:
                    self.verifier_attempts.add((operation['id'], operation['attempt']))
                    message = 'dependency files are missing' if not self.sdk.exists() else 'dependency readiness marker is missing, empty or differs from the signed archive'
                    for _ in range(3): self.create_verifier(message)
                self.executor_jobs['rbd-offline-'+operation['id']+'-'+str(operation['attempt'])]['status'] = {
                    'active': 0, 'failed': 3, 'conditions': [{'type': 'Failed', 'status': 'True', 'reason': 'BackoffLimitExceeded'}]}
            else:
                operation.update(status='succeeded', steps=[{'name': 'completed'}])
                self.executor_jobs['rbd-offline-'+operation['id']+'-'+str(operation['attempt'])]['status'] = {
                    'active': 0, 'succeeded': 1, 'conditions': [{'type': 'Complete', 'status': 'True'}]}
            return dict(operation)
        raise AssertionError('unexpected synthetic API request')

    def create_executor(self, operation):
        name = 'rbd-offline-'+operation['id']+'-'+str(operation['attempt'])
        job = {'metadata': {'name': name, 'uid': name+'-uid', 'namespace': 'rbd-system',
                           'creationTimestamp': datetime.fromtimestamp(time.time(), timezone.utc).isoformat(),
                           'labels': {'rainbond.io/offline-operation': operation['id']}},
               'spec': {'backoffLimit': 2, 'template': {'spec': {'containers': [{'name': 'upgrade',
                    'image': self.images['rbd-api']['image'], 'command': ['/run/rainbond-api'],
                    'args': ['offline-upgrade', '--operation', operation['id'], '--attempt', str(operation['attempt'])]}]}}},
               'status': {'active': 1}}
        self.executor_jobs[name] = job
        return job

    def create_verifier(self, message='dependency files are missing'):
        number = len(self.verifier_jobs)+1
        name = 'rbd-offline-check-synthetic'+str(number)
        created = datetime.fromtimestamp(time.time(), timezone.utc).isoformat()
        container = {'name': 'verify', 'image': self.images['rbd-api']['image'],
            'command': ['/run/rainbond-api'], 'args': ['offline-upgrade-node', '--verify', self.snapshot, '--arch', 'arm64', '--sha256', 'b'*64],
            'volumeMounts': [{'name': 'cnb', 'mountPath': '/node-cnb', 'readOnly': True}]}
        spec = {'nodeName': 'synthetic-node', 'restartPolicy': 'Never', 'automountServiceAccountToken': False,
                'containers': [container], 'volumes': [{'name': 'cnb', 'hostPath': {'path': str(self.cnb), 'type': 'Directory'}}]}
        job = {'metadata': {'name': name, 'uid': 'job-'+str(number), 'namespace': 'rbd-system',
                           'creationTimestamp': created, 'labels': {'rainbond.io/offline-preflight': 'true'}},
               'spec': {'backoffLimit': 0, 'template': {'spec': copy.deepcopy(spec)}},
               'status': {'failed': 1, 'conditions': [{'type': 'Failed', 'status': 'True', 'reason': 'BackoffLimitExceeded'}]}}
        pod = {'metadata': {'name': name+'-pod', 'uid': 'pod-'+str(number), 'namespace': 'rbd-system',
                           'creationTimestamp': created, 'labels': {'job-name': name},
                           'ownerReferences': [{'kind': 'Job', 'name': name, 'uid': job['metadata']['uid'], 'controller': True}]},
               'spec': spec, 'status': {'phase': 'Failed', 'containerStatuses': [{'name': 'verify',
                    'imageID': 'containerd://sha256:'+'e'*64, 'ready': False,
                    'state': {'terminated': {'exitCode': 1, 'reason': 'Error', 'startedAt': created,
                                             'finishedAt': created, 'message': ''}}}]}}
        self.verifier_jobs[name], self.verifier_pods[pod['metadata']['name']] = job, pod
        self.verifier_logs[pod['metadata']['name']] = 'time="synthetic" level=error msg='+json.dumps('offline update failed: '+message)
        return job, pod

    def opener(self, request, timeout):
        path = request.full_url.split('/v2/cluster/offline', 1)[1]
        value = json.loads(request.data) if request.data else None
        if path == '/packages' and request.method == 'POST' and value['size'] > 30_000_000*1024//2:
            raise urllib.error.HTTPError(request.full_url, 503, 'Unavailable', {}, io.BytesIO(b'{"msg":"insufficient space for archive"}'))
        return Response({'bean': self.request(request.method, path, value)})

    def upload(self, client, archive, checksum, package_id=None):
        if package_id is None:
            package = self.request('POST', '/packages', {'name': Path(archive).name, 'size': Path(archive).stat().st_size, 'sha256': checksum})
            package_id = package['id']
        package = self.packages[package_id]
        self.request('PUT', '/packages/'+package_id+'/content', body=Path(archive).read_bytes()[package['offset']:], headers={'Upload-Offset': str(package['offset'])})
        self.request('POST', '/packages/'+package_id+'/complete', {})
        self.packages[package_id]['kind'] = 'platform' if Path(archive) == self.platform else 'build-environment'
        if Path(archive) == self.platform:
            self.packages[package_id]['manifest'] = {'kind': 'platform', 'components': {
                name: {'reference': self.images[role]['image']} for name, role in ORDINARY_ROLES.items()}}
        return dict(self.packages[package_id])


class ScenarioFlowTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1')
        patcher.start(); self.addCleanup(patcher.stop)

    def test_real_protocol_bad_checksum_and_bounded_space_paths_require_unchanged_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            self.assertTrue(scenarios.bad_hash(cluster.context)['passed'])
            self.assertTrue(scenarios.insufficient_space(cluster.context)['no_fill_file_allocated'])
            self.assertEqual(cluster.restarts, [])

    def test_real_filesystem_faults_fail_before_replacement_then_restore_and_retry_same_operation(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
            with patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'):
                for mode in ('missing-sdk', 'missing-marker', 'empty-marker'):
                    value = scenarios.dependency_rejection_and_retry(cluster.context, mode)
                    self.assertTrue(value['passed']); self.assertEqual(value['successful_attempt'], 2)
                    self.assertTrue(cluster.sdk.exists()); self.assertTrue(cluster.marker.exists())
                    self.assertFalse((cluster.cnb/'.recovery-rbacc123a1').exists())

    def test_process_restarts_resume_partial_upload_but_cannot_claim_different_image_upgrade(self):
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            for role in ('rbd-api', 'rbd-chaos'):
                value = scenarios.upload_resume_after_process_restart(cluster.context, role)
                self.assertTrue(value['same_upload_resumed'])
                self.assertFalse(value['genuine_self_upgrade_passed'])
            self.assertEqual(cluster.restarts, ['rbd-api', 'rbd-chaos'])

    def test_terminal_record_waits_for_the_previous_executor_to_exit_without_deleting_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            calls, sleeps = [], []
            actual_kc = cluster.kc
            def kc(*values):
                calls.append(values)
                if 'jobs' in values:
                    count = sum('jobs' in row for row in calls)
                    return json.dumps({'items': [{'status': {'active': 1 if count == 1 else 0}}]})
                return actual_kc(*values)
            context = {**cluster.context, 'kc': kc, 'sleep': sleeps.append}
            scenarios._idle(context)
            self.assertEqual(sleeps, [2])
            self.assertFalse(any('delete' in row for row in calls))

    def test_rejected_plan_restores_dependency_without_submitting_an_operation(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            actual_request = cluster.request
            def reject_plan(method, path, *args, **kwargs):
                value = actual_request(method, path, *args, **kwargs)
                if path.endswith('/plans'): value['can_execute'] = False
                return value
            cluster.request = reject_plan
            def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
            with patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), self.assertRaises(ValueError):
                scenarios.dependency_rejection_and_retry(cluster.context, 'missing-sdk')
            self.assertEqual(cluster.sdk.read_bytes(), b'synthetic-retained-sdk')
            self.assertFalse(cluster.operations)

    def test_any_scenario_or_restoration_failure_stops_later_mutations_and_is_not_a_green_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            with patch.object(scenarios, 'dependency_rejection_and_retry', side_effect=ValueError('private diagnostic must not be emitted')):
                result = scenarios.run(cluster.context)
            self.assertFalse(result['safe_negative_cases_passed']); self.assertFalse(result['same_image_process_retry_passed'])
            self.assertFalse(result['ready']); self.assertEqual(cluster.restarts, [])
            self.assertNotIn('missing-marker', result['cases'])
            self.assertNotIn('private diagnostic', (cluster.output/'recovery-scenarios.json').read_text())

    def test_full_orchestration_keeps_release_checks_false_until_signed_bridge_and_wrong_arch_inputs_exist(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as temporary:
            cluster = SyntheticCluster(temporary)
            def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
            with patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'):
                result = scenarios.run(cluster.context)
            self.assertTrue(result['safe_negative_cases_passed']); self.assertTrue(result['same_image_process_retry_passed'])
            self.assertFalse(result['negative_cases_passed']); self.assertFalse(result['genuine_self_upgrade_passed'])
            self.assertFalse(result['rollback_passed']); self.assertFalse(result['ready'])
            self.assertEqual(json.loads((cluster.output/'recovery-scenarios.json').read_text()), result)


class VerifierEvidenceTests(unittest.TestCase):
    def fixture(self, directory, message='dependency files are missing'):
        cluster = SyntheticCluster(directory)
        before = scenarios.capture_verifier_baseline(cluster.context, scenarios._state(cluster.context))
        operation = {'id': 'observed-op', 'package_id': 'observed-package', 'action': 'platform', 'attempt': 1,
                     'status': 'partial_failed', 'error': 'dependency/mirror/hash/space preflight failed', 'steps': []}
        cluster.operations[operation['id']] = operation
        job, pod = cluster.create_verifier(message)
        return cluster, before, operation, job, pod

    def observe(self, cluster, before, operation, mode='missing-sdk'):
        return scenarios.observe_dependency_verifier(cluster.context, operation, before,
            snapshot_id=cluster.snapshot, archive_sha256='b'*64, mode=mode,
            dependency_root=cluster.cnb, relative_path='runtime/sdk.tgz')

    # capability_id: rainbond.upgrade-validation.recovery-verifier-causality
    def test_exact_new_verifier_executes_expected_api_config_and_reads_semantic_log(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, job, pod = self.fixture(directory)
            result = self.observe(cluster, before, operation)
            self.assertEqual(result['reason'], 'sdk-files-missing')
            self.assertEqual(result['exit_code'], 1)
            self.assertEqual(result['image_id'], 'sha256:'+'e'*64)
            self.assertTrue(result['actual_verifier_executed'])
            self.assertNotIn('offline update failed', json.dumps(result))
            pod['status']['containerStatuses'][0]['imageID'] = 'containerd://sha256:'+'d'*64
            self.assertTrue(self.observe(cluster, before, operation)['actual_verifier_executed'])

    def test_executed_failure_is_observable_before_job_terminal_condition_propagates(self):
        # Product waitJob returns on status.failed; the later terminal condition
        # must not hide a real failed verifier whose Pod already exited.
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, job, pod = self.fixture(directory)
            job['status']['conditions'] = []
            self.assertTrue(self.observe(cluster, before, operation)['actual_verifier_executed'])

    def test_old_ambiguous_wrong_target_runner_and_foreign_operation_never_prove_this_fault(self):
        changes = ['old-job', 'too-many-jobs', 'snapshot', 'architecture', 'archive', 'runner-reference',
                   'runtime-image-id', 'pod-owner', 'pod-arguments', 'foreign-operation', 'missing-job', 'missing-pod']
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster, before, operation, job, pod = self.fixture(directory)
                container = job['spec']['template']['spec']['containers'][0]
                if change == 'old-job': before['job_uids'].add(job['metadata']['uid'])
                elif change == 'too-many-jobs':
                    for _ in range(3): cluster.create_verifier()
                elif change == 'snapshot': container['args'][2] = 'c'*64
                elif change == 'architecture': container['args'][4] = 'amd64'
                elif change == 'archive': container['args'][6] = 'f'*64
                elif change == 'runner-reference': container['image'] = 'inside/foreign-api@sha256:'+'f'*64
                elif change == 'runtime-image-id': pod['status']['containerStatuses'][0]['imageID'] = 'containerd://sha256:'+'f'*64
                elif change == 'pod-owner': pod['metadata']['ownerReferences'][0]['uid'] = 'foreign-job'
                elif change == 'pod-arguments': pod['spec']['containers'][0]['args'][2] = 'c'*64
                elif change == 'foreign-operation': cluster.operations['competing'] = dict(operation, id='competing')
                elif change == 'missing-job': cluster.verifier_jobs.clear()
                elif change == 'missing-pod': cluster.verifier_pods.clear()
                with self.assertRaises(ValueError): self.observe(cluster, before, operation)

    def test_pull_deadline_oom_and_success_exit_cannot_masquerade_as_missing_sdk(self):
        for change in ('pull', 'deadline', 'oom', 'zero', 'unrelated-log'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster, before, operation, job, pod = self.fixture(directory)
                state = pod['status']['containerStatuses'][0]['state']
                if change == 'pull': state.clear(); state['waiting'] = {'reason': 'ImagePullBackOff'}
                elif change == 'deadline':
                    job['status']['conditions'][0]['reason'] = 'DeadlineExceeded'
                    cluster.verifier_logs[pod['metadata']['name']] = 'offline update failed: dependency/mirror/hash/space preflight failed: job deadline exceeded'
                elif change == 'oom': state['terminated'].update(exitCode=137, reason='OOMKilled')
                elif change == 'zero': state['terminated']['exitCode'] = 0
                elif change == 'unrelated-log': cluster.verifier_logs[pod['metadata']['name']] = 'offline update failed: dependency server unavailable'
                with self.assertRaises(ValueError): self.observe(cluster, before, operation)

    def test_marker_termination_message_and_exact_sdk_hash_reason_are_mode_specific(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, job, pod = self.fixture(directory)
            terminated = pod['status']['containerStatuses'][0]['state']['terminated']
            terminated['message'] = 'dependency readiness marker is missing, empty or differs from the signed archive'
            cluster.verifier_logs.clear()
            self.assertEqual(self.observe(cluster, before, operation, 'empty-marker')['reason'], 'readiness-marker-invalid')
            with self.assertRaises(ValueError): self.observe(cluster, before, operation, 'missing-sdk')
            terminated['message'] = 'dependency file hash or size mismatch: runtime/sdk.tgz'
            self.assertEqual(self.observe(cluster, before, operation)['reason'], 'sdk-file-hash-size-mismatch')
            terminated['message'] = 'dependency file hash or size mismatch: another/sdk.tgz'
            with self.assertRaises(ValueError): self.observe(cluster, before, operation)

    def test_every_automatic_retry_verifier_is_checked_before_negative_success(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, job, pod = self.fixture(directory)
            for _ in range(2): cluster.create_verifier()
            result = self.observe(cluster, before, operation)
            self.assertEqual(result['verifier_count'], 3)
            self.assertEqual(len(result['verifiers']), 3)
            last_pod = list(cluster.verifier_pods.values())[-1]
            cluster.verifier_logs[last_pod['metadata']['name']] = 'offline update failed: unrelated dependency timeout'
            with self.assertRaises(ValueError): self.observe(cluster, before, operation)

    def test_executor_backoff_is_not_terminal_and_fault_stays_in_place_until_exhaustion(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, _, _ = self.fixture(directory)
            executor = cluster.create_executor(operation)
            executor['status'] = {'active': 0, 'failed': 1, 'conditions': []}
            reads, sleeps, actual = [], [], cluster.context['kc']
            def kc(*values):
                if 'job' in values:
                    self.assertFalse(cluster.sdk.exists())
                    reads.append(values)
                    if len(reads) == 2:
                        executor['status'] = {'active': 0, 'failed': 3, 'conditions': [
                            {'type': 'Failed', 'status': 'True', 'reason': 'BackoffLimitExceeded'}]}
                return actual(*values)
            cluster.context.update(kc=kc, sleep=sleeps.append)
            checksum = hashlib.sha256(cluster.sdk.read_bytes()).hexdigest()
            with original_fault(cluster.cnb, cluster.sdk, 'rbacc123a1', 'missing', checksum, commander=FileFaultTests.local_command):
                result = scenarios.wait_failed_executor(cluster.context, operation, before)
                self.assertFalse(cluster.sdk.exists())
            self.assertEqual(sleeps, [2]); self.assertTrue(result['terminal_failure_verified'])
            self.assertEqual(result['failed_runs'], 3); self.assertTrue(cluster.sdk.is_file())

    def test_executor_identity_deadline_success_or_changed_attempt_cannot_authorize_retry(self):
        for change in ('old-uid', 'command', 'image', 'deadline', 'success', 'attempt'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster, before, operation, _, _ = self.fixture(directory)
                executor = cluster.create_executor(operation)
                executor['status'] = {'failed': 3, 'conditions': [{'type': 'Failed', 'status': 'True', 'reason': 'BackoffLimitExceeded'}]}
                if change == 'old-uid': before['all_job_uids'].add(executor['metadata']['uid'])
                elif change == 'command': executor['spec']['template']['spec']['containers'][0]['args'][-1] = '99'
                elif change == 'image': executor['spec']['template']['spec']['containers'][0]['image'] = 'inside/api@sha256:'+'f'*64
                elif change == 'deadline': executor['status']['conditions'][0]['reason'] = 'DeadlineExceeded'
                elif change == 'success': executor['status']['conditions'] = [{'type': 'Complete', 'status': 'True'}]
                elif change == 'attempt':
                    cluster.operations[operation['id']] = dict(operation, attempt=2)
                    cluster.create_executor(cluster.operations[operation['id']])
                with self.assertRaises(ValueError): scenarios.wait_failed_executor(cluster.context, operation, before)

    def test_log_reads_are_bounded_private_and_do_not_change_platform_or_save_raw_output(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster, before, operation, job, pod = self.fixture(directory)
            cluster.verifier_logs[pod['metadata']['name']] += '\nprivate-diagnostic-must-not-escape'
            calls, actual = [], cluster.context['kc']
            def kc(*values): calls.append(values); return actual(*values)
            cluster.context['kc'] = kc
            result = self.observe(cluster, before, operation)
            self.assertNotIn('private-diagnostic', json.dumps(result))
            logs = next(values for values in calls if 'logs' in values)
            self.assertIn('--limit-bytes=16384', logs); self.assertIn('verify', logs)
            self.assertFalse(any('delete' in values or 'exec' in values for values in calls))
            self.assertEqual(list(cluster.output.iterdir()), [])
            cluster.verifier_logs[pod['metadata']['name']] = 'x'*16385
            with self.assertRaises(ValueError): self.observe(cluster, before, operation)

    def test_a_missing_retry_verifier_cannot_hide_an_unrelated_executor_failure(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as directory:
            cluster = SyntheticCluster(directory)
            create, retained = cluster.create_verifier, []
            def one_verifier(message):
                if not retained: retained.append(create(message))
                return retained[0]
            cluster.create_verifier = one_verifier
            def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
            with patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'), self.assertRaises(ValueError):
                scenarios.dependency_rejection_and_retry(cluster.context, 'missing-sdk')
            self.assertTrue(cluster.sdk.is_file())
            self.assertFalse(any(path.endswith('/retry') for method, path in cluster.requests))

    def test_unlocatable_verifier_blocks_scenario_but_restores_fault_before_stopping(self):
        original_fault = scenarios.file_fault
        with tempfile.TemporaryDirectory() as directory:
            cluster = SyntheticCluster(directory)
            actual_kc = cluster.context['kc']
            def kc(*values):
                if 'jobs' in values and 'rainbond.io/offline-preflight=true' in values: return '{"items":[]}'
                return actual_kc(*values)
            cluster.context['kc'] = kc
            def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
            with patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'):
                result = scenarios.run(cluster.context)
            self.assertFalse(result['cases']['missing-sdk']['passed'])
            self.assertNotIn('missing-marker', result['cases'])
            self.assertTrue(cluster.sdk.is_file()); self.assertFalse((cluster.cnb/'.recovery-rbacc123a1').exists())
            self.assertFalse(any(path.endswith('/retry') for method, path in cluster.requests))


class WrongArchitectureTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1')
        patcher.start(); self.addCleanup(patcher.stop)

    def prepared(self, directory, response='plan'):
        cluster = SyntheticCluster(directory)
        checksum = hashlib.sha256(cluster.platform.read_bytes()).hexdigest()
        manifest = {'kind': 'platform', 'version': 'v6.13.0-release', 'architectures': ['amd64'],
                    'components': {name: {'reference': cluster.images[role]['image']} for name, role in ORDINARY_ROLES.items()}}
        cluster.context['negative_assets'] = {'wrong_architecture': {'status': 'materialized', 'complete': True,
            'materialized': {'archive': str(cluster.platform), 'archive_ref': {'sha256': checksum, 'size': cluster.platform.stat().st_size},
                             'architecture': 'amd64', 'manifest': manifest}}}
        original = cluster.request
        def request(method, route, *args, **kwargs):
            if route.endswith('/complete') and response == 'transport': raise ValueError('synthetic transport failed')
            value = original(method, route, *args, **kwargs)
            if route.endswith('/complete'):
                package = cluster.packages[route.split('/')[2]]
                if response in ('invalid', 'signature', 'generic'):
                    package.update(status='invalid', error={
                        'invalid': 'bundle does not cover target architecture "arm64"',
                        'signature': 'signature verification failed', 'generic': 'package processing failed'}[response])
                else: package.update(kind='platform', manifest=manifest)
                value = dict(package)
                if response == 'changed-state': cluster.identities['rbd-api'] += '-unexpected'
            elif route.endswith('/plans'):
                value.update(can_execute=False, checks=[{'name': 'target_architectures', 'status': 'failed',
                    'message': 'package is missing node synthetic-node architecture arm64'}])
                if response == 'unrelated-check': value['checks'][0]['name'] = 'package_storage'
                if response == 'generic-architecture': value['checks'][0]['message'] = 'architecture check failed due to network timeout'
                if response == 'other-architecture': value['checks'][0]['message'] = 'package is missing node synthetic-node architecture amd64'
                if response == 'accepted-plan': value['can_execute'] = True
            return value
        cluster.request = request
        return cluster

    # capability_id: rainbond.upgrade-validation.wrong-architecture-negative
    def test_missing_or_pending_signed_input_stays_unsupported_without_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster = SyntheticCluster(directory)
            result = scenarios.wrong_architecture_rejection(cluster.context)
            self.assertFalse(result['passed']); self.assertIn('unsupported', result); self.assertEqual(cluster.requests, [])
            cluster.context['negative_assets'] = {'wrong_architecture': {'status': 'pending', 'complete': False}}
            self.assertFalse(scenarios.wrong_architecture_rejection(cluster.context)['passed'])
            self.assertEqual(cluster.requests, [])

    def test_exact_other_architecture_sha_and_materialized_schema_are_required(self):
        for change in ('sha', 'current', 'both', 'kind', 'version', 'incomplete'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster = self.prepared(directory)
                item = cluster.context['negative_assets']['wrong_architecture']
                material = item['materialized']
                if change == 'sha': material['archive_ref']['sha256'] = '0'*64
                elif change == 'current': material['manifest']['architectures'] = ['arm64']
                elif change == 'both': material['manifest']['architectures'] = ['amd64', 'arm64']
                elif change == 'kind': material['manifest']['kind'] = 'build-environment'
                elif change == 'version': material['manifest']['version'] = 'v6.12.0-release'
                elif change == 'incomplete': item['complete'] = False
                with self.assertRaises(ValueError): scenarios.wrong_architecture_rejection(cluster.context)
                self.assertFalse(any(method == 'POST' and route == '/packages' for method, route in cluster.requests))

    def test_architecture_specific_package_rejection_uses_original_correct_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster = self.prepared(directory, 'invalid')
            result = scenarios.wrong_architecture_rejection(cluster.context)
            self.assertTrue(result['passed']); self.assertEqual(result['rejection_stage'], 'package-verification')
            self.assertTrue(result['active_and_platform_unchanged']); self.assertFalse(cluster.operations)
            package = next(iter(cluster.packages.values()))
            self.assertEqual(package['sha256'], hashlib.sha256(cluster.platform.read_bytes()).hexdigest())
            self.assertFalse(any(route.endswith('/plans') for method, route in cluster.requests))

    def test_verified_package_requires_precise_blocked_architecture_plan_and_never_executes(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster = self.prepared(directory)
            result = scenarios.wrong_architecture_rejection(cluster.context)
            self.assertTrue(result['passed']); self.assertEqual(result['rejection_stage'], 'architecture-preflight')
            self.assertFalse(result['operation_submitted']); self.assertFalse(cluster.operations)
            self.assertTrue(any(route.endswith('/plans') for method, route in cluster.requests))
            self.assertFalse(any(method == 'POST' and route == '/operations' for method, route in cluster.requests))

    def test_signature_network_generic_or_other_architecture_failures_cannot_pass(self):
        for response in ('signature', 'transport', 'generic', 'unrelated-check', 'generic-architecture', 'other-architecture', 'accepted-plan', 'changed-state'):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as directory:
                cluster = self.prepared(directory, response)
                with self.assertRaises(ValueError): scenarios.wrong_architecture_rejection(cluster.context)
                self.assertFalse(cluster.operations)

    def test_negative_aggregate_needs_both_safe_cases_and_actual_architecture_rejection(self):
        # This is only a driver-boundary unit test; no signed archive or platform
        # evidence is fabricated. Genuine self-upgrade/rollback remain false.
        for wrong in (False, True):
            with self.subTest(wrong=wrong), tempfile.TemporaryDirectory() as directory:
                cluster = self.prepared(directory)
                with patch.object(scenarios, 'bad_hash', return_value={'passed': True}), patch.object(scenarios, 'insufficient_space', return_value={'passed': True}), patch.object(scenarios, 'dependency_rejection_and_retry', return_value={'passed': True}), patch.object(scenarios, 'upload_resume_after_process_restart', return_value={'passed': True}), patch.object(scenarios, 'wrong_architecture_rejection', return_value={'passed': wrong}):
                    result = scenarios.run(cluster.context)
                self.assertIs(result['negative_cases_passed'], wrong)
                self.assertFalse(result['genuine_self_upgrade_passed']); self.assertFalse(result['rollback_passed']); self.assertFalse(result['ready'])


class OrdinaryFourRoleMQTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.recovery-four-role-mq-retention
    def test_only_four_update_roles_are_allowed_and_original_signed_manifest_is_not_trimmed(self):
        self.assertEqual(scenarios.ROLES, ORDINARY_ROLES)
        with tempfile.TemporaryDirectory() as directory:
            cluster = SyntheticCluster(directory)
            package = cluster.upload(cluster, cluster.platform, hashlib.sha256(cluster.platform.read_bytes()).hexdigest())
            package['manifest']['components']['rbd-mq'] = {'reference': cluster.images['rbd-mq']['image']}
            cluster.packages[package['id']]['manifest'] = copy.deepcopy(package['manifest'])
            original = copy.deepcopy(cluster.packages[package['id']]['manifest'])
            with self.assertRaises(ValueError): scenarios._submit_same_candidate(cluster.context, package['id'])
            self.assertEqual(cluster.packages[package['id']]['manifest'], original)
            self.assertFalse(cluster.operations)

    def test_plan_must_contain_each_of_four_roles_once_and_never_mq(self):
        for change in ('mq', 'missing', 'duplicate', 'subset'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster = SyntheticCluster(directory)
                package = cluster.upload(cluster, cluster.platform, hashlib.sha256(cluster.platform.read_bytes()).hexdigest())
                original = cluster.request
                def request(method, route, *args, **kwargs):
                    value = original(method, route, *args, **kwargs)
                    if route.endswith('/plans'):
                        rows = [{'component': name, 'target': cluster.images[role]['image']} for name, role in ORDINARY_ROLES.items()]
                        if change == 'mq': rows.append({'component': 'rbd-mq', 'target': cluster.images['rbd-mq']['image']})
                        elif change == 'missing': rows.pop()
                        elif change == 'duplicate': rows[-1] = copy.deepcopy(rows[0])
                        elif change == 'subset': rows = rows[:1]
                        value['changes'] = rows
                    return value
                cluster.request = request
                with self.assertRaises(ValueError): scenarios._submit_same_candidate(cluster.context, package['id'])
                self.assertFalse(cluster.operations)

    def test_state_verifies_four_candidate_roles_and_captures_legacy_mq_process_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            cluster = SyntheticCluster(directory)
            state = scenarios._state(cluster.context)
            self.assertEqual(set(state['components']), set(ORDINARY_ROLES))
            self.assertEqual({row['role'] for row in state['pods']}, set(ORDINARY_ROLES.values()))
            mq = state['mq']
            self.assertEqual(mq['component']['image'], cluster.mq['image'])
            self.assertNotEqual(mq['component']['image'], cluster.images['rbd-mq']['image'])
            self.assertEqual(mq['pods'][0]['container']['container_id'], 'containerd://mq-original-process')
            self.assertEqual(mq['scope']['operation'], 'ordinary-four-role-recovery')
            self.assertFalse(any(token in call for call in cluster.kube_requests for token in ('exec', 'dequeue', 'pop', 'patch', 'delete')))

    def test_explicit_retry_and_api_chaos_resume_also_retain_original_mq_process(self):
        original_fault = scenarios.file_fault
        for phase in ('retry', 'rbd-api', 'rbd-chaos'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                cluster = SyntheticCluster(directory)
                actual_request, actual_kc = cluster.request, cluster.context['kc']
                def request(method, route, *args, **kwargs):
                    value = actual_request(method, route, *args, **kwargs)
                    if route.endswith('/retry'): cluster.mq['container_id'] = 'containerd://unexpected-mq-retry'
                    return value
                def kc(*values):
                    value = actual_kc(*values)
                    if 'restart' in values: cluster.mq['container_id'] = 'containerd://unexpected-mq-restart'
                    return value
                cluster.request = request; cluster.context['kc'] = kc
                def local_fault(*args, **kwargs): return original_fault(*args, commander=FileFaultTests.local_command, **kwargs)
                with patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'), patch.object(scenarios, 'command', side_effect=FileFaultTests.local_command), patch.object(scenarios, 'file_fault', side_effect=local_fault), self.assertRaises(ValueError):
                    if phase == 'retry': scenarios.dependency_rejection_and_retry(cluster.context, 'missing-sdk')
                    else: scenarios.upload_resume_after_process_restart(cluster.context, phase)
                self.assertTrue(cluster.sdk.is_file()); self.assertFalse((cluster.cnb/'.recovery-rbacc123a1').exists())

    def test_same_image_mq_restart_or_configuration_change_invalidates_negative_result(self):
        changes = ('container_id', 'started_at', 'restart_count', 'cr_generation', 'deployment_generation', 'pod_uid')
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                cluster = SyntheticCluster(directory)
                original = cluster.request
                def request(method, route, *args, **kwargs):
                    value = original(method, route, *args, **kwargs)
                    if route.endswith('/complete'):
                        if change == 'container_id': cluster.mq['container_id'] = 'containerd://mq-restarted-same-image'
                        elif change == 'started_at': cluster.mq['started_at'] = '2026-12-10T00:00:00Z'
                        elif change == 'restart_count': cluster.mq['restart_count'] += 1
                        elif change == 'cr_generation': cluster.mq['cr_generation'] += 1
                        elif change == 'deployment_generation': cluster.mq['deployment_generation'] += 1
                        elif change == 'pod_uid': cluster.identities['rbd-mq'] += '-replaced'
                    return value
                cluster.request = request
                with patch.object(scenarios.runtime, 'host_identity', return_value='rbacc123a1'), self.assertRaises(ValueError):
                    scenarios.bad_hash(cluster.context)
                self.assertEqual(cluster.mq['image'], 'legacy.example/rbd-mq:v6.12.0-release')


if __name__ == '__main__':
    unittest.main()

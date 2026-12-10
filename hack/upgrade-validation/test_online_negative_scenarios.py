"""Local HTTP and synthetic Kube observations, never native acceptance evidence."""
import copy
import hashlib
import http.server
import json
from pathlib import Path
import secrets
import tempfile
import threading
import types
import unittest
import urllib.parse
import urllib.request
from unittest.mock import patch

import online_negative_scenarios as subject
import test_retained_live as live_fixtures


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


class OnlineNegativeTests(unittest.TestCase):
    def fixture(self, directory, fault=None):
        documents, pods, sets, expected, calls, kc = live_fixtures.RetainedLiveTests().fixture()
        root = Path(directory).resolve(); repo = root/'candidate'; target = repo/'hack/offline-acceptance-assets/baseline-6.12.json'
        target.parent.mkdir(parents=True)
        image = 'legacy.example/rbd-worker:v6.12.0-release'
        baseline = {'schema_version': 1, 'complete': True, 'core_commit': subject.BASELINE,
                    'release': 'v6.12.0-release', 'native_image_provenance_verified': True,
                    'architectures': {'arm64': {'platform_archive': {'images': {image: {
                        'architecture': 'arm64', 'os': 'linux', 'index_digest': 'sha256:'+'0'*64, 'manifest_digest': 'sha256:'+'9'*64,
                        'config_digest': 'sha256:'+'8'*64}}}}}}
        raw = json.dumps(baseline, sort_keys=True).encode(); target.write_bytes(raw)
        expected.update(version='v6.13.0-release', source_commits={'rainbond': 'a'*40}, candidate_producer={'run_id': 7},
                        producer_file_sha256='b'*64, cnb_manifest_sha256='c'*64, lock_sha256='d'*64, entrypoints_sha256='e'*64)
        authorization = 'Bearer '+secrets.token_hex(16)
        observed = []; auth_seen = []; private_response = 'PRIVATE_RESPONSE_CANARY'
        def row(target_image):
            current = documents[('rbdcomponent', 'rbd-worker')]['spec']['image']
            pod = next(value for value in pods if value['metadata']['name'] == 'rbd-worker-pod')
            state = pod['status']['containerStatuses'][0]
            completed = target_image == current
            return {'name': 'rbd-worker', 'status': 'Completed' if completed else 'Failed',
                    'progress': 100 if completed else 0, 'generation': 2, 'observed_generation': 2,
                    'target_image': target_image,
                    'message': '' if completed else 'Component desired image does not match the requested upgrade target',
                    'pod_images': [{'pod_name': pod['metadata']['name'], 'container_name': 'rbd-worker',
                                    'image': current, 'image_id': state['imageID'], 'ready': True}] if completed else []}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def send(self, status, body):
                payload = json.dumps(body).encode()
                self.send_response(status); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(payload)))
                self.end_headers(); self.wfile.write(payload)
            def do_GET(self):
                auth_seen.append(self.headers.get('Authorization') == authorization)
                url = urllib.parse.urlsplit(self.path)
                observed.append(('GET', url.path))
                targets = json.loads(urllib.parse.parse_qs(url.query)['targets'][0])
                value = row(targets['rbd-worker'])
                if fault == 'numeric-ready' and value['pod_images']: value['pod_images'][0]['ready'] = 1
                if fault == 'numeric-generation': value['generation'] = 2.0
                if targets['rbd-worker'] != documents[('rbdcomponent', 'rbd-worker')]['spec']['image']:
                    if fault == 'false-completed': value.update(status='Completed', progress=100)
                    if fault == 'wrong-target': value['target_image'] = 'different:target'
                    if fault == 'counter-health-change': pods[1]['status']['containerStatuses'][0]['restartCount'] += 1
                if fault == 'current-not-completed' and value['status'] == 'Completed': value['status'] = 'Upgrading'
                if fault == 'redirect':
                    self.send_response(302); self.send_header('Location', self.path); self.end_headers(); return
                if fault == 'invalid-json':
                    self.send_response(200); self.end_headers(); self.wfile.write(b'PRIVATE_RESPONSE_CANARY'); return
                self.send(200, {'list': [value], **({'padding': 'x'*subject.MAX_JSON} if fault == 'oversized' else {})})
            def do_POST(self):
                auth_seen.append(self.headers.get('Authorization') == authorization)
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                observed.append(('POST', self.path, body))
                if fault == 'post-state-change': documents[('rbdcomponent', 'rbd-api')]['metadata']['generation'] += 1
                if fault == 'mq-restart': next(pod for pod in pods if pod['metadata']['name'] == 'rbd-mq-pod')['status']['containerStatuses'][0]['restartCount'] += 1
                if fault == 'operator-restart': next(pod for pod in pods if pod['metadata']['name'] == 'actual-operator-pod')['status']['containerStatuses'][0]['containerID'] += '-restarted'
                self.send(200 if fault == 'swallowed-400' else (401 if fault == 'auth-failure' else 400),
                          {'msg': 'other rejection' if fault == 'wrong-rejection' else 'invalid upgrade targets', 'private_detail': private_response})
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True); thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join()))
        client = types.SimpleNamespace(base='http://127.0.0.1:'+str(server.server_port)+'/v2/cluster/offline',
            authorization=authorization, opener=urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open)
        context = {'client': client, 'kc': kc, 'expected': expected, 'architecture': 'arm64',
                   'assets': {'complete': True, 'closure_only': True, 'platform_deployed': False,
                              'original_inputs': {'baseline_lock_ref': {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}}},
                   'output': root/'evidence', 'ownership': {'owner': 'actual-fixture-owner'},
                   'environment': {'RUNNER_TEMP': str(root)}, 'cluster_uid': 'cluster-uid', 'rbd_system_uid': 'rbd-namespace-uid'}
        return context, documents, pods, calls, raw, repo, observed, auth_seen, private_response

    def invoke(self, context, raw, repo):
        with patch.object(subject, 'assert_current_host'), patch.object(subject.runtime, 'ROOT', repo), \
             patch.object(subject.business, 'command', return_value=raw):
            return subject.run(context)

    # capability_id: rainbond.upgrade-validation.online-negative-cases
    def test_real_local_http_two_negative_cases_and_original_fingerprints(self):
        with tempfile.TemporaryDirectory() as directory:
            context, _, _, calls, raw, repo, observed, auth_seen, private_response = self.fixture(directory)
            result = self.invoke(context, raw, repo)
            self.assertTrue(result['ready'])
            self.assertTrue(result['online_negative_cases_passed'])
            self.assertEqual(result['required_cases'], dict.fromkeys(subject.REQUIRED_CASES, True))
            self.assertEqual([value[0] for value in observed], ['GET', 'GET', 'POST'])
            self.assertEqual(observed[-1][2], {})
            self.assertTrue(auth_seen and all(auth_seen))
            self.assertTrue(all('get' in call and not any(word in call for word in ('patch', 'apply', 'delete', 'create')) for call in calls))
            serialized = ''.join(Path(path).read_text() for path in result['evidence_paths'])
            self.assertNotIn(context['client'].authorization, serialized)
            self.assertNotIn(private_response, serialized)
            self.assertNotIn('RAW_PRIVATE_CANARY', serialized)
            self.assertEqual(result['coverage_layers']['patch_forbidden'], {'layer': 'unit', 'native_executed': False})

    def test_false_completion_swallowed_http_and_changed_resources_never_pass(self):
        for fault in ('false-completed', 'wrong-target', 'current-not-completed', 'counter-health-change',
                      'post-state-change', 'swallowed-400', 'auth-failure', 'wrong-rejection', 'numeric-ready',
                      'numeric-generation', 'redirect', 'invalid-json', 'oversized', 'mq-restart', 'operator-restart'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                context, _, _, _, raw, repo, _, _, private_response = self.fixture(directory, fault)
                result = self.invoke(context, raw, repo)
                self.assertFalse(result['ready'])
                self.assertFalse(result['online_negative_cases_passed'])
                self.assertNotIn(private_response, json.dumps(result))

    def test_wrong_cluster_or_source_lock_is_blocked_before_http(self):
        for fault in ('cluster', 'namespace', 'source-lock', 'tracked-lock', 'same-native', 'linked-output', 'missing-binding'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                context, _, _, _, raw, repo, observed, _, _ = self.fixture(directory)
                if fault == 'cluster': context['cluster_uid'] = 'foreign'
                elif fault == 'namespace': context['rbd_system_uid'] = 'foreign'
                elif fault == 'source-lock': context['assets']['original_inputs']['baseline_lock_ref']['sha256'] = 'f'*64
                elif fault == 'tracked-lock': raw = b'{}'
                elif fault == 'same-native':
                    context['expected']['platform_images']['rbd-worker']['configs']['arm64'] = 'sha256:'+'8'*64
                elif fault == 'missing-binding': context['expected'].pop('producer_file_sha256')
                else:
                    root = Path(directory).resolve(); (root/'linked').symlink_to(root, target_is_directory=True); context['output'] = root/'linked/evidence'
                result = self.invoke(context, raw, repo)
                self.assertFalse(result['ready'])
                self.assertEqual(observed, [])

    def test_only_existing_loopback_offline_client_origin_is_usable(self):
        for base in ('https://public.example/v2/cluster/offline', 'http://user@127.0.0.1/v2/cluster/offline',
                     'http://127.0.0.1/other', 'http://127.0.0.1/v2/cluster/offline?alternate=1'):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as directory:
                context, _, _, _, raw, repo, observed, _, _ = self.fixture(directory)
                context['client'].base = base
                result = self.invoke(context, raw, repo)
                self.assertFalse(result['ready']); self.assertEqual(observed, [])

    def test_unproven_host_never_queries_cluster_or_creates_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); calls = []
            result = subject.run({'environment': {}, 'architecture': 'arm64', 'output': root/'evidence',
                                  'expected': {'source_commits': {'rainbond': 'a'*40}}, 'ownership': {},
                                  'kc': lambda *args: calls.append(args)})
            self.assertFalse(result['ready']); self.assertEqual(calls, []); self.assertFalse((root/'evidence').exists())

    def test_host_guard_binds_dispatch_source_and_actual_driver_namespace(self):
        for fault in (None, 'event', 'source', 'workflow-source', 'checkout'):
            with self.subTest(fault=fault):
                context = {'environment': {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_SHA': 'a'*40, 'GITHUB_WORKFLOW_SHA': 'a'*40},
                           'expected': {'source_commits': {'rainbond': 'a'*40}}, 'architecture': 'arm64', 'ownership': {'owner': 'actual'}}
                if fault == 'event': context['environment']['GITHUB_EVENT_NAME'] = 'pull_request'
                if fault == 'source': context['environment']['GITHUB_SHA'] = 'b'*40
                if fault == 'workflow-source': context['environment']['GITHUB_WORKFLOW_SHA'] = 'b'*40
                with patch.object(subject.runtime, 'host_identity') as identity, patch.object(subject.runtime, 'assert_inner_namespace') as namespace, \
                     patch.object(subject.isolated_container, 'validate_ownership') as ownership, \
                     patch.object(subject.isolated_container, 'namespaces', return_value={'net': 'actual'}), \
                     patch.object(subject.socket, 'gethostname', return_value='actual-host'), \
                     patch.object(subject.business, 'command', return_value=('b' if fault == 'checkout' else 'a')*40):
                    if fault is None:
                        subject.assert_current_host(context)
                        ownership.assert_called_once_with(context['ownership'], context['environment'], {'net': 'actual'}, 'actual-host')
                        identity.assert_called_once(); namespace.assert_called_once()
                    else:
                        with self.assertRaises(ValueError): subject.assert_current_host(context)


if __name__ == '__main__':
    unittest.main()

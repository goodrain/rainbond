"""Behavior tests for the existing host/API acceptance path (no cluster claims)."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import host_path as subject


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class FakeAPI(subject.Client):
    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []

    def request(self, method, path, value=None, *, body=None, headers=None):
        self.calls.append((method, path, value, body, headers))
        expected_method, expected_path, response = self.rows.pop(0)
        assert method == expected_method, (method, expected_method)
        assert path == expected_path, (path, expected_path)
        return response


class HostPathTests(unittest.TestCase):
    # capability_id: rainbond.release.offline-host-path
    def test_upload_resumes_from_server_offset_and_never_treats_accepted_as_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp).resolve() / 'update.tar'
            file.write_bytes(b'abcdef')
            package = {'id': 'pkg-1', 'name': 'update.tar', 'size': 6,
                       'sha256': digest(b'abcdef'), 'offset': 2, 'status': 'uploading'}
            ready = {**package, 'offset': 6, 'status': 'ready', 'kind': 'platform'}
            client = FakeAPI([
                ('GET', '/packages/pkg-1', package),
                ('PUT', '/packages/pkg-1/content', {**package, 'offset': 5}),
                ('PUT', '/packages/pkg-1/content', {**package, 'offset': 6}),
                ('POST', '/packages/pkg-1/complete', {**package, 'status': 'parsing'}),
                ('GET', '/packages/pkg-1', ready),
            ])
            actual = subject.upload(client, file, digest(b'abcdef'), package_id='pkg-1', chunk_bytes=3)
            self.assertEqual(actual, ready)
            self.assertEqual(client.calls[1][3], b'cde')
            self.assertEqual(client.calls[1][4], {'Upload-Offset': '2'})
            self.assertEqual(client.rows, [])

    def test_upload_rejects_wrong_archive_before_request_and_wrong_server_offset(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp).resolve() / 'update.tar'
            file.write_bytes(b'abcdef')
            client = FakeAPI([])
            with self.assertRaises(ValueError):
                subject.upload(client, file, '0' * 64)
            self.assertEqual(client.calls, [])
            package = {'id': 'pkg-1', 'name': file.name, 'size': 6,
                       'sha256': digest(b'abcdef'), 'offset': 7, 'status': 'uploading'}
            client = FakeAPI([('GET', '/packages/pkg-1', package)])
            with self.assertRaises(ValueError):
                subject.upload(client, file, digest(b'abcdef'), package_id='pkg-1')

    def test_invalid_or_unsigned_package_is_never_planned(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp).resolve() / 'update.tar'
            file.write_bytes(b'abcdef')
            invalid = {'id': 'pkg-1', 'name': file.name, 'size': 6,
                       'sha256': digest(b'abcdef'), 'offset': 6, 'status': 'invalid'}
            client = FakeAPI([('GET', '/packages/pkg-1', invalid)])
            with self.assertRaises(ValueError):
                subject.upload(client, file, digest(b'abcdef'), package_id='pkg-1')
            self.assertEqual(len(client.calls), 1)

    def test_import_and_activation_are_separate_and_fail_closed(self):
        plan = {'id': 'plan-1', 'package_id': 'pkg-1', 'action': 'import',
                'can_execute': True, 'checks': [{'name': 'verified', 'status': 'passed'}]}
        op = {'id': 'op-1', 'package_id': 'pkg-1', 'action': 'import', 'status': 'pending'}
        client = FakeAPI([
            ('POST', '/packages/pkg-1/plans', plan),
            ('POST', '/operations', op),
            ('GET', '/operations/op-1', {**op, 'status': 'running'}),
            ('GET', '/operations/op-1', {**op, 'status': 'succeeded'}),
        ])
        with patch.object(subject.time, 'sleep'):
            result = subject.execute(client, 'pkg-1', 'import')
        self.assertEqual(result['status'], 'succeeded')
        self.assertFalse(any('build-environments' in call[1] for call in client.calls))
        blocked = {**plan, 'can_execute': False}
        with self.assertRaises(ValueError):
            subject.execute(FakeAPI([('POST', '/packages/pkg-1/plans', blocked)]), 'pkg-1', 'import')

    def test_activate_uses_environment_plan_and_stops_on_partial_failure(self):
        plan = {'id': 'plan-1', 'package_id': 'pkg-1', 'action': 'activate',
                'can_execute': True, 'snapshot_id': 'env-1', 'checks': [{'status': 'passed'}]}
        op = {'id': 'op-1', 'package_id': 'pkg-1', 'action': 'activate', 'status': 'pending'}
        client = FakeAPI([
            ('POST', '/build-environments/env-1/plans', plan),
            ('POST', '/operations', op),
            ('GET', '/operations/op-1', {**op, 'status': 'partial_failed'}),
        ])
        with self.assertRaises(ValueError):
            subject.activate(client, 'env-1')
        self.assertEqual(client.calls[0][2], {})

    def test_operation_identity_or_unknown_status_never_succeeds(self):
        for status, action in [('complete', 'platform'), ('succeeded', 'import')]:
            with self.subTest(status=status, action=action):
                client = FakeAPI([('GET', '/operations/op-1', {
                    'id': 'op-1', 'package_id': 'pkg-1', 'action': action, 'status': status})])
                with self.assertRaises(ValueError):
                    subject.wait_operation(client, 'op-1', 'pkg-1', 'platform', deadline=5)

    def test_current_folder_checksum_closure_rejects_missing_or_extra_or_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / 'roi').write_bytes(b'roi')
            (root / 'SHA256SUMS').write_text(digest(b'roi') + '  roi\n')
            expected = digest((root / 'SHA256SUMS').read_bytes())
            self.assertEqual(subject.verify_checksums(root, expected), {'roi': digest(b'roi')})
            (root / 'unbound').write_text('extra')
            with self.assertRaises(ValueError):
                subject.verify_checksums(root, expected)
            (root / 'unbound').unlink()
            (root / 'roi').unlink()
            (root / 'roi').symlink_to(root / 'SHA256SUMS')
            with self.assertRaises(ValueError):
                subject.verify_checksums(root, expected)

    def test_path_traversal_and_duplicate_checksum_entries_are_rejected(self):
        for name in ('../escape', '/escape', 'roi\nextra', 'a/../roi'):
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                (root / 'SHA256SUMS').write_text('0' * 64 + '  ' + name + '\n')
                with self.assertRaises(ValueError):
                    subject.verify_checksums(root, digest((root / 'SHA256SUMS').read_bytes()))

    def test_api_transport_checks_http_and_envelope_without_leaking_body(self):
        class Response(io.BytesIO):
            status = 502
            def __enter__(self): return self
            def __exit__(self, *args): self.close()
        client = subject.Client('https://127.0.0.1/v2/cluster/offline', 'internal-auth-canary',
                                opener=lambda *a, **k: Response(b'{"bean":{"id":"fake"},"msg":"response-canary"}'))
        with self.assertRaises(ValueError) as failure:
            client.request('GET', '/packages/fake')
        self.assertNotIn('response-canary', str(failure.exception))
        self.assertNotIn('internal-auth-canary', str(failure.exception))
        for url in ('http://example.com/v2/cluster/offline', 'https://u:p@example.com/v2/cluster/offline',
                    'https://example.com/v2/cluster/offline?token=x'):
            with self.assertRaises(ValueError):
                subject.Client(url, 'internal-auth-canary')

    def test_bootstrap_uses_only_local_chart_and_explicit_values(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            paths = [root / name for name in ('chart.tgz', 'original-values.json', 'target-values.json', 'kubeconfig')]
            for p in paths: p.write_bytes(b'fixed bytes')
            calls = []
            def runner(argv, **kwargs):
                calls.append((argv, kwargs))
                return type('Done', (), {'returncode': 0, 'stdout': b'cluster-uid'})()
            with patch.object(subject, 'native_host'):
                result = subject.bootstrap_capability(
                    paths[0], digest(b'fixed bytes'), paths[1], digest(b'fixed bytes'),
                    paths[2], digest(b'fixed bytes'), kubeconfig=paths[3],
                    drain_evidence=self.drain_evidence(), runner=runner)
            self.assertEqual(calls[0][0][0], 'kubectl')
            argv = calls[1][0]
            self.assertEqual(argv[:3], ['helm', 'upgrade', 'rainbond'])
            self.assertNotIn('--install', argv)
            self.assertNotIn('--reuse-values', argv)
            self.assertEqual(argv.count('--values'), 2)
            self.assertTrue(result['baseline_transport_only'])
            self.assertFalse(result['signed_upgrade_passed'])

    def drain_evidence(self):
        # A test-only raw probe exercises validation. Production has no supported
        # exact queue source and remains blocked until a real probe is reviewed.
        probe_source = 'test-only-exact-key-probe/v1'
        patcher = patch.object(subject, 'SUPPORTED_LEGACY_QUEUE_SOURCES', frozenset({probe_source}))
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        common = {'schema_version': 1, 'cluster_uid': 'cluster-uid', 'observed_at': int(time.time())}
        sources = {
            'admission': {'source': 'isolated-runtime-admission-gate/v1', 'new_builds_blocked': True},
            'inflight': {'source': 'isolated-runtime-builder-phases/v1', 'phases': {'clone': 0, 'discover': 0, 'build': 0}},
            'queue': {'source': probe_source, 'readonly': True, 'key_matches_enqueue_pop': True,
                      'queue_key': '/rainbond/mq/builder', 'count': 0},
        }
        refs = {}
        for name, source in sources.items():
            body = json.dumps({**common, 'kind': 'rainbond-legacy-' + name + '-observation', **source}).encode()
            path = root / (name + '.json')
            path.write_bytes(body)
            refs[name] = {'path': str(path), 'sha256': digest(body), 'size': len(body)}
        return {**common, 'kind': 'rainbond-legacy-build-drain', 'new_builds_blocked': True,
                'active_build_count': 0, 'legacy_queued_request_count': 0, 'measurement_refs': refs}

    def test_legacy_drain_requires_fresh_bound_running_queue_and_pause_measurements(self):
        subject.validate_legacy_drain(self.drain_evidence())
        for key, value in [('observed_at', int(time.time()) - 90), ('new_builds_blocked', False),
                           ('active_build_count', 1), ('legacy_queued_request_count', 1),
                           ('legacy_queued_request_count', False), ('measurement_refs', [])]:
            with self.subTest(key=key, value=value):
                evidence = self.drain_evidence()
                evidence[key] = value
                with self.assertRaises(ValueError):
                    subject.validate_legacy_drain(evidence)

    def test_drain_rejects_missing_probe_or_manual_metric_or_incomplete_phases(self):
        evidence = self.drain_evidence()
        with patch.object(subject, 'SUPPORTED_LEGACY_QUEUE_SOURCES', frozenset()):
            with self.assertRaisesRegex(ValueError, 'no reviewed exact-key'):
                subject.validate_legacy_drain(evidence)
        for name, changes in (
            ('queue', {'source': 'metric_size'}), ('queue', {'source': 'manual'}),
            ('queue', {'key_matches_enqueue_pop': False}),
            ('inflight', {'phases': {'build': 0}}), ('inflight', {'phases': {'clone': 1, 'discover': 0, 'build': 0}}),
            ('admission', {'new_builds_blocked': False}), ('admission', {'cluster_uid': 'other'}),
        ):
            with self.subTest(name=name, changes=changes):
                evidence = self.drain_evidence()
                ref = evidence['measurement_refs'][name]
                path = Path(ref['path'])
                raw = json.loads(path.read_bytes())
                raw.update(changes)
                path.write_text(json.dumps(raw))
                ref.update(sha256=digest(path.read_bytes()), size=path.stat().st_size)
                with self.assertRaises(ValueError):
                    subject.validate_legacy_drain(evidence)
        evidence = self.drain_evidence()
        Path(evidence['measurement_refs']['queue']['path']).write_text('{}')
        with self.assertRaises(ValueError):
            subject.validate_legacy_drain(evidence)

    def test_install_invokes_roi_offline_mode_only_after_complete_hash_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            rows = ['roi', 'offline-packages/install.sh', 'offline-packages/rainbond.tgz',
                    'offline-packages/rke2.linux-amd64.tar.gz', 'offline-packages/rke2-images.linux-amd64.tar.zst',
                    'offline-packages/rainbond-images-amd64.tar.zst']
            for name in rows:
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b'fixed')
            (root / 'SHA256SUMS').write_text(''.join(digest(b'fixed') + '  ' + name + '\n' for name in rows))
            with tempfile.NamedTemporaryFile(dir=root.parent) as config:
                calls = []
                def runner(argv, **kwargs):
                    calls.append((argv, kwargs))
                    return type('Done', (), {'returncode': 0})()
                with patch.object(subject, 'native_host'):
                    result = subject.install(root, 'amd64', Path(config.name).resolve(),
                                             digest((root / 'SHA256SUMS').read_bytes()), runner=runner)
            self.assertEqual(calls[0][0][-2:], ['--mode', 'offline'])
            self.assertEqual(calls[0][1]['cwd'], root)
            self.assertFalse(result['platform_deployed'])
            self.assertFalse(result['ready'])

    def test_accepted_operation_identity_can_be_recorded_before_poll_disconnection(self):
        plan = {'id': 'plan-1', 'package_id': 'pkg-1', 'action': 'platform',
                'can_execute': True, 'checks': [{'status': 'passed'}]}
        client = FakeAPI([
            ('POST', '/packages/pkg-1/plans', plan),
            ('POST', '/operations', {'id': 'op-1', 'package_id': 'pkg-1', 'action': 'platform'}),
            ('GET', '/operations/op-1', {'id': 'op-1', 'package_id': 'pkg-1', 'action': 'platform', 'status': 'failed'}),
        ])
        accepted = []
        with self.assertRaises(ValueError):
            subject.execute(client, 'pkg-1', 'platform', runtime_usage={'components': []}, on_accepted=accepted.append)
        self.assertEqual(accepted, [{'operation_id': 'op-1', 'package_id': 'pkg-1', 'action': 'platform'}])
        self.assertEqual(client.calls[0][2]['runtime_usage'], {'components': []})
        self.assertEqual(client.calls[1][2]['runtime_usage'], {'components': []})

    def test_http_envelope_success_and_malformed_body_and_connection_fail_closed(self):
        import urllib.error
        class Response(io.BytesIO):
            status = 202
            def __enter__(self): return self
            def __exit__(self, *args): self.close()
        requests = []
        def opener(req, **kwargs):
            requests.append(req)
            return Response(b'{"bean":{"id":"op-1"}}')
        client = subject.Client('http://127.0.0.1/v2/cluster/offline', 'auth-canary', opener=opener)
        self.assertEqual(client.request('POST', '/operations', {'plan_id': 'plan-1'}), {'id': 'op-1'})
        self.assertEqual(requests[0].get_header('Authorization'), 'auth-canary')
        for raw in (b'no-json', b'{"success":true}', b'{"bean":[]}'):
            client = subject.Client('https://example.com/v2/cluster/offline', 'auth-canary',
                                    opener=lambda *a, **k: Response(raw))
            with self.assertRaises(ValueError):
                client.request('GET', '/operations/op-1')
        def denied(*a, **k):
            raise urllib.error.URLError('connection-canary')
        client = subject.Client('https://example.com/v2/cluster/offline', 'auth-canary', opener=denied)
        with self.assertRaises(ValueError) as failed:
            client.request('GET', '/operations/op-1')
        self.assertNotIn('connection-canary', str(failed.exception))
        self.assertIsNone(subject.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.invalid'))

    def test_new_package_creation_hash_binding_and_verify_parsing(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp).resolve() / 'signed.tar'
            archive.write_bytes(b'signed-fixture')
            package = {'id': 'pkg-1', 'name': archive.name, 'size': archive.stat().st_size,
                       'sha256': digest(archive.read_bytes()), 'offset': archive.stat().st_size, 'status': 'parsing'}
            client = FakeAPI([
                ('POST', '/packages', package),
                ('GET', '/packages/pkg-1', {**package, 'status': 'parsing'}),
                ('GET', '/packages/pkg-1', {**package, 'status': 'ready', 'kind': 'build-environment'}),
            ])
            with patch.object(subject.time, 'sleep'):
                actual = subject.upload(client, archive, package['sha256'])
            self.assertEqual(actual['kind'], 'build-environment')
            self.assertEqual(client.calls[0][2]['sha256'], package['sha256'])

    def test_wait_timeout_and_native_host_requirements(self):
        with self.assertRaises(ValueError):
            subject.wait_operation(FakeAPI([]), 'op-1', 'pkg-1', 'platform', deadline=0)
        with patch.object(subject.platform, 'system', return_value='Darwin'):
            with self.assertRaises(ValueError): subject.native_host('arm64')
        with patch.object(subject.platform, 'system', return_value='Linux'), \
             patch.object(subject.platform, 'machine', return_value='x86_64'), \
             patch.object(subject.os, 'geteuid', return_value=1000):
            self.assertEqual(subject.native_host('amd64'), 'amd64')
            with self.assertRaises(ValueError): subject.native_host('arm64')
            with self.assertRaises(ValueError): subject.native_host('amd64', root_required=True)

    def test_command_failure_does_not_return_readiness(self):
        def failed(*a, **k): return type('Done', (), {'returncode': 1})()
        with self.assertRaises(ValueError):
            subject._command(['roi'], runner=failed)

    def test_cli_install_routes_exact_hashes_and_emits_no_claim(self):
        output = io.StringIO()
        with patch.object(subject, 'install', return_value={'ready': False}) as install, patch('sys.stdout', output):
            subject.main(['install', '--folder', '/native', '--architecture', 'amd64',
                          '--cluster-config', '/private-config', '--sums-sha256', '1' * 64])
        self.assertEqual(install.call_args.kwargs['sums_sha256'], '1' * 64)
        self.assertEqual(json.loads(output.getvalue()), {'ready': False})

    def test_cli_activate_and_wait_use_protected_environment_auth(self):
        client = FakeAPI([])
        for argv in (
            ['activate', '--api-base', 'http://localhost/v2/cluster/offline', '--environment-id', 'env-1'],
            ['wait', '--api-base', 'http://localhost/v2/cluster/offline', '--operation-id', 'op-1', '--package-id', 'pkg-1', '--action', 'platform'],
        ):
            with patch.object(subject, 'Client', return_value=client) as constructor, \
                 patch.object(subject, 'activate', return_value={'ready': False}), \
                 patch.object(subject, 'wait_operation', return_value={'id': 'op-1', 'status': 'succeeded'}), \
                 patch.dict(subject.os.environ, {'OFFLINE_ACCEPTANCE_AUTHORIZATION': 'auth-canary'}), \
                 patch('sys.stdout', io.StringIO()) as output:
                subject.main(argv)
                self.assertEqual(constructor.call_args.args[1], 'auth-canary')
                self.assertNotIn('auth-canary', output.getvalue())


if __name__ == '__main__':
    unittest.main()

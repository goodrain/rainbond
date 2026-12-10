import importlib.util
import http.server
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.request import build_opener, ProxyHandler
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('business_scenarios', Path(__file__).with_name('business_scenarios.py'))
business = importlib.util.module_from_spec(spec)
spec.loader.exec_module(business)


# capability_id: rainbond.upgrade-validation.disconnected-business
class BusinessScenarioTests(unittest.TestCase):
    def test_trusted_asset_helper_resolves_its_candidate_local_dependencies(self):
        import sys
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(); directory = root/'hack/offline-acceptance-assets'; directory.mkdir(parents=True)
            main = directory/'candidate_fixture.py'; main.write_text('from acceptance_candidate_dependency import VALUE\nRESULT=VALUE+1\n')
            (directory/'acceptance_candidate_dependency.py').write_text('VALUE=41\n')
            original = list(sys.path)
            try:
                with patch.object(business, 'REPO', root), patch.object(business, 'command', return_value=main.read_bytes()):
                    module = business.trusted_module(main.name, 'acceptance_candidate_main_fixture')
                    self.assertEqual(module.RESULT, 42)
                    self.assertEqual(sys.path, original)
            finally:
                sys.path[:] = original
                sys.modules.pop('acceptance_candidate_dependency', None)

    def test_trusted_asset_helper_rejects_dependency_cached_from_another_checkout(self):
        import sys
        import types
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(); directory = root/'hack/offline-acceptance-assets'; directory.mkdir(parents=True)
            main = directory/'candidate_fixture.py'; main.write_text('from acceptance_candidate_dependency import VALUE\nRESULT=VALUE\n')
            (directory/'acceptance_candidate_dependency.py').write_text('VALUE=41\n')
            cached = types.ModuleType('acceptance_candidate_dependency')
            cached.__file__ = str(root/'another-checkout/acceptance_candidate_dependency.py'); cached.VALUE = 99
            with patch.object(business, 'REPO', root), patch.object(business, 'command', return_value=main.read_bytes()), \
                 patch.dict(sys.modules, {'acceptance_candidate_dependency': cached}):
                with self.assertRaises(ValueError): business.trusted_module(main.name, 'acceptance_candidate_main_fixture')

    def test_git_reads_inside_root_driver_trust_only_the_exact_readonly_checkout(self):
        with patch.object(business.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'original'
            self.assertEqual(business.command(['git', '-C', business.REPO, 'show', 'HEAD:file']), 'original')
            argv = run.call_args.args[0]
            self.assertIn('--no-replace-objects', argv)
            self.assertIn('safe.directory=' + str(business.REPO), argv)
            self.assertNotIn('safe.directory=*', argv)
    def test_global_buildkit_selection_does_not_use_an_imported_cnb_image(self):
        compiled = 'inside/buildkit:release@sha256:' + 'a' * 64
        chosen, source = business.buildkit_selection({'args': ['--region=fixture']}, compiled)
        self.assertEqual(chosen, compiled)
        self.assertEqual(source['kind'], 'compiled-default')
        override = 'inside/explicit-buildkit:reviewed'
        chosen, source = business.buildkit_selection({'args': ['--buildkit-image=$(BUILDKIT_IMAGE)'],
                                                     'env': [{'name': 'BUILDKIT_IMAGE', 'value': override}]}, compiled)
        self.assertEqual(chosen, override)
        self.assertEqual(source['environment_name'], 'BUILDKIT_IMAGE')
        with self.assertRaises(ValueError):
            business.buildkit_selection({'args': ['--buildkit-image=$(BUILDKIT_IMAGE)'],
                                          'env': [{'name': 'BUILDKIT_IMAGE', 'valueFrom': {'secretKeyRef': {}}}]}, compiled)
        fixed = {'reference': compiled, 'digests': ['sha256:' + 'a' * 64]}
        snapshot = {'id': 'b' * 64, 'images': {'builder': 'inside/builder', 'run': 'inside/run', 'buildkit': 'inside/cnb-b-buildkit'}}
        with patch.object(business, 'local_image_inventory', return_value=fixed) as image:
            view = business.snapshot_inventory(snapshot, 'arm64', '/controlled/kubeconfig', buildkit_config=fixed)
            self.assertEqual(view['buildkit_config'], fixed)
            self.assertEqual(set(view['accepted_images']), {'builder', 'run'})
            self.assertFalse(any(call.args[0] == 'inside/cnb-b-buildkit' for call in image.call_args_list))

    def test_real_internal_download_gate_releases_without_any_http_control(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def respond(self, data, mime):
                self.send_response(200); self.end_headers(); self.wfile.write(data)
            def do_GET(self): self.respond(b'locked-package', 'application/octet-stream')
        class Fixture:
            @staticmethod
            def server(root, host, port): return http.server.ThreadingHTTPServer((host, port), Handler)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for name in ('sources', 'gates', 'observations'): (root / name).mkdir()
            context = {'fixture_root': str(root), 'private_root': str(root), 'git_gate_root': str(root / 'gates'),
                       'git_observations_root': str(root / 'observations')}
            gate = root / 'gates/mirror-npm.json'
            gate.write_text(json.dumps({'mode': 'hold', 'generation': 'synthetic-generation'}))
            received = []
            with patch.object(business, 'trusted_module', return_value=Fixture), business.business_servers(context, '127.0.0.1') as requests:
                def fetch():
                    with build_opener(ProxyHandler({})).open(context['mirror_url'] + '/npm/offline-fixture-1.0.0.tgz', timeout=5) as response:
                        received.append(response.read())
                worker = threading.Thread(target=fetch)
                worker.start()
                observation = root / 'observations/mirror-npm.json'
                deadline = time.monotonic() + 3
                while not observation.exists() and time.monotonic() < deadline: time.sleep(0.02)
                self.assertTrue(observation.is_file())
                self.assertTrue(json.loads(observation.read_text())['waiting'])
                self.assertEqual(received, [])
                gate.unlink(); worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(received, [b'locked-package'])
                self.assertEqual(requests[0]['path'], 'npm/offline-fixture-1.0.0.tgz')
                self.assertEqual(requests[0]['bytes'], len(b'locked-package'))
                self.assertEqual(requests[0]['status'], 200)

    def test_public_or_credentialed_fixture_origins_are_rejected(self):
        for value in ('https://example.com', 'http://example.com', 'http://u:p@127.0.0.1', 'http://127.0.0.1/path', 'http://169.254.169.254'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                business.internal_origin(value)
        self.assertEqual(business.internal_origin('http://10.0.0.2:9080'), 'http://10.0.0.2:9080')

    def test_build_tools_never_inherit_repository_credentials(self):
        clean = business.build_environment({'PATH': '/bin', 'GITHUB_TOKEN': 'synthetic', 'E2E_READ_TOKEN': 'synthetic',
                                            'CROSS_REPO_RELEASE_TOKEN': 'synthetic', 'GIT_CONFIG_VALUE_0': 'synthetic',
                                            'HTTPS_PROXY': 'http://proxy.invalid', 'BUSINESS_CONTEXT': '/tmp/context'})
        self.assertEqual(clean['PATH'], '/bin')
        self.assertNotIn('GITHUB_TOKEN', clean)
        self.assertNotIn('E2E_READ_TOKEN', clean)
        self.assertNotIn('GIT_CONFIG_VALUE_0', clean)
        self.assertNotIn('HTTPS_PROXY', clean)

    def test_runtime_results_require_each_language_actual_dependency_and_pod(self):
        value = {'schema_version': 1, 'kind': 'rainbond-disconnected-business', 'architecture': 'arm64',
                 'complete': True, 'source_build_push_pull_http_passed': True, 'persistent_data_preserved': True,
                 'results': [{'fixture': fixture, 'actual_build_status': 'success', 'dependency_marker_verified': True,
                              'builder_run_verified': True, 'new_pod_pull_verified': True, 'runtime_version_verified': True,
                              'service_id': fixture, 'git_commit': 'a' * 40, 'pod_uid': fixture, 'event_id': fixture,'build_version':'100',
                              'request_identity': {'service_id': fixture, 'event_id': fixture, 'build_version': '100'},
                              'snapshot_id': 'e' * 64, 'actual_response': 'rainbond-offline-dependency-1.0.0 runtime=1.0',
                              'observed_snapshot_id': 'e' * 64,
                              'observed_dependency_mirror': 'file://../../../../grdata/cnb/releases/' + 'e' * 64 + '/arm64',
                              'observed_dependency_mount': {'read_only': True},
                              'pushed_reference': 'inside/app@sha256:' + 'c' * 64,
                              'build_pod': {'pod_uid': 'builder', 'imageID': 'containerd://sha256:' + 'd' * 64,
                                            'observed_snapshot_id': 'e' * 64,
                                            'observed_dependency_mirror': 'file://../../../../grdata/cnb/releases/' + 'e' * 64 + '/arm64',
                                            'observed_dependency_mount': {'read_only': True}},
                              'imageID': 'containerd://sha256:' + 'b' * 64} for fixture in business.required_fixtures('arm64')],
                 'buildkit': {'actual_pod_verified': True, 'app_http_verified': True},
                 'persistence': {'same_service_id': True, 'same_pvc_uid': True, 'same_data_sha256': True}}
        self.assertTrue(business.validate_result(value, 'arm64'))
        value['results'][0]['new_pod_pull_verified'] = False
        with self.assertRaises(ValueError):
            business.validate_result(value, 'arm64')
        value['results'][0]['new_pod_pull_verified'] = True
        value['results'].append(dict(value['results'][0]))
        with self.assertRaises(ValueError):
            business.validate_result(value, 'arm64')

    def test_php_only_amd64_and_no_empty_fixture_download_proof(self):
        self.assertIn('composer', business.required_fixtures('amd64'))
        self.assertNotIn('composer', business.required_fixtures('arm64'))
        with self.assertRaises(ValueError):
            business.required_fixtures('unknown')
        with self.assertRaises(ValueError):
            business.validate_requests([], 'arm64')


if __name__ == '__main__':
    unittest.main()

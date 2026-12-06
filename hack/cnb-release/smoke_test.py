import json
import hashlib
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import smoke
import update_release_skill

SCANNER = 'docker.io/aquasec/trivy:1@sha256:' + 'a' * 64
PHP_SCAN = {'blocking': [], 'dispositions': [], 'child_digest': 'sha256:' + 'b' * 64, 'architecture': 'amd64'}


# capability_id: rainbond.release.cnb-smoke
class SmokeTests(unittest.TestCase):
    def setUp(self):
        # Individual Python profile/source/runtime gates have dedicated tests.
        gate = patch('smoke.upstream_acceptance.scan_python', return_value={'blocking_count': 0})
        self.python_gate = gate.start()
        self.addCleanup(gate.stop)

    def test_loopback_leaf_scan_reads_the_real_registry_from_the_host_network(self):
        image = '127.0.0.1:45001/rainbond/noble/go:fixed@sha256:' + 'b' * 64
        with patch('smoke.subprocess.run') as execute:
            smoke.scan_image(SCANNER, image, 'arm64')
        command = execute.call_args.args[0]
        self.assertEqual(command[command.index('--network') + 1], 'host')
        self.assertLess(command.index('--network'), command.index(SCANNER))
        self.assertEqual(command[command.index('--image-src') + 1], 'remote')
        self.assertEqual(command[-1], image)
        self.assertEqual(command[command.index('--severity') + 1], 'HIGH,CRITICAL')
        self.assertEqual(command[command.index('--exit-code') + 1], '1')
        self.assertNotIn('--ignore-unfixed', command)
        self.assertTrue(execute.call_args.kwargs['check'])
        for other in ('docker.io/rainbond/go:fixed@sha256:' + 'b' * 64, 'cnb-smoke-go:arm64'):
            with self.subTest(image=other), patch('smoke.subprocess.run') as execute:
                smoke.scan_image(SCANNER, other, 'arm64')
            self.assertNotIn('--network', execute.call_args.args[0])
            self.assertNotIn('--image-src', execute.call_args.args[0])
        for invalid in ('127.0.0.1:0/go@sha256:' + 'b' * 64, '127.0.0.1:65536/go@sha256:' + 'b' * 64,
                        '127.0.0.1:45001/go:mutable'):
            with self.subTest(image=invalid), patch('smoke.subprocess.run') as execute:
                with self.assertRaisesRegex(ValueError, 'pinned image|registry port'):
                    smoke.scan_image(SCANNER, invalid, 'arm64')
            execute.assert_not_called()

    def test_noble_builder_uses_its_independent_profile_and_remaining_findings_still_block(self):
        with patch('smoke.upstream_acceptance.scan_noble', return_value=PHP_SCAN) as noble, \
                patch('smoke.php_header_vex.scan_image') as php:
            smoke.scan_image(SCANNER, 'registry.example.invalid/builder@sha256:' + 'c' * 64, 'amd64',
                             header_evidence_dir='/evidence', header_profile='noble')
            self.assertEqual(noble.call_args.args, (SCANNER, 'registry.example.invalid/builder@sha256:' + 'c' * 64, 'amd64', '/evidence'))
            php.assert_not_called()
        with patch('smoke.upstream_acceptance.scan_noble', return_value={**PHP_SCAN, 'blocking': [{'finding': 'unclassified'}]}):
            with self.assertRaisesRegex(ValueError, 'Noble.*HIGH/CRITICAL'):
                smoke.scan_image(SCANNER, 'registry.example.invalid/builder@sha256:' + 'c' * 64, 'amd64',
                                 header_evidence_dir='/evidence', header_profile='noble')

    def test_php_fixture_has_a_fresh_empty_composer_lock_for_platform_checks(self):
        files, _ = smoke.fixtures(self.manifest()['languages'])['php']
        package = json.loads(files['composer.json'])
        lock = json.loads(files['composer.lock'])
        self.assertEqual(package['require'], {})
        # Composer 2.11.3 parses JSON objects as associative arrays for this hash.
        normalized = json.dumps({'name': package['name'], 'require': []}, separators=(',', ':')).replace('/', '\\/')
        self.assertEqual(lock['content-hash'], hashlib.md5(normalized.encode(), usedforsecurity=False).hexdigest())
        self.assertEqual(lock['packages'], [])
        self.assertEqual(lock['packages-dev'], [])
        self.assertEqual(lock['platform'], {})

    def manifest(self):
        versions = {'java': '17', 'nodejs': '24.13.0', 'python': '3.14', 'golang': '1.25', 'dotnet': '8.0', 'php': '8.3'}
        return {'languages': {key: [{'version': value, 'default': True}] for key, value in versions.items()},
                'images': {key: key + ':candidate@sha256:' + 'a' * 64 for key in ['builder', 'run', 'php_builder', 'php_run']},
                'language_architectures': {key: (['amd64'] if key == 'php' else ['amd64', 'arm64']) for key in versions},
                'image_architectures': {key: (['amd64'] if key == 'php_builder' else ['amd64', 'arm64']) for key in ['builder', 'run', 'php_builder', 'php_run']},
                'dependency_mirror': 'https://example.com/releases/abc/dependencies'}

    def test_only_completed_architecture_is_recorded_after_real_commands_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            calls = []
            def execute(command, **kwargs):
                calls.append(command)
                if command[:2] == ['pack', 'build']:
                    fixture = Path(command[command.index('--path') + 1])
                    if 'pnpm' in command[2]:
                        self.assertTrue((fixture / 'pnpm-lock.yaml').is_file())
                        self.assertEqual(json.loads((fixture / 'package.json').read_text())['scripts']['start'], 'pnpm exec node index.js')
                    if any('cnb-smoke-' + manager + ':' in command[2] for manager in ('npm', 'yarn')):
                        self.assertEqual(json.loads((fixture / 'package.json').read_text())['scripts']['start'], 'node index.js')
                    self.assertIn('--run-image', command)
                    self.assertIn('BP_DEPENDENCY_MIRROR=https://example.com/releases/abc/dependencies', command)
                return SimpleNamespace(stdout='cnb-smoke\n')
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'arm64', '--scanner', SCANNER]), patch('smoke.subprocess.run', execute), patch('smoke.verify_http') as web:
                smoke.main()
                self.assertEqual(web.call_count, 1)
            updated = json.loads(path.read_text())
            self.assertEqual(updated['smoke_architectures'], ['arm64'])
            self.assertEqual(len([c for c in calls if c[:2] == ['pack', 'build']]), 8)
            scans = [c for c in calls if SCANNER in c]
            self.assertEqual(len(scans), 7)
            self.assertEqual(self.python_gate.call_count, 1)
            self.assertTrue(all('--ignore-unfixed' not in c and c[c.index('--exit-code') + 1] == '1'
                                and c[c.index('--severity') + 1] == 'HIGH,CRITICAL' for c in scans))
            self.assertFalse(any(c[:2] == ['pack', 'build'] and 'php:' in c[2] for c in calls))
            self.assertEqual({key: value for key, value in updated.items() if key != 'smoke_architectures'}, self.manifest())

    def test_python_profile_or_runtime_failure_cannot_record_smoke_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'; original = json.dumps(self.manifest()); path.write_text(original)
            self.python_gate.side_effect = ValueError('actual Python source/profile/scan/runtime gate failed')
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')):
                with self.assertRaises(ValueError): smoke.main()
            self.assertEqual(path.read_text(), original)

    def test_amd64_actually_builds_scans_and_runs_php(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')) as commands, patch('smoke.verify_http') as web, patch('smoke.php_smoke_scan.scan_application', return_value=PHP_SCAN) as php_scan:
                smoke.main()
            self.assertEqual(php_scan.call_args.args[:3], (SCANNER, 'cnb-smoke-php:amd64', 'amd64'))
            builds = [call.args[0] for call in commands.call_args_list if call.args[0][:2] == ['pack', 'build']]
            self.assertEqual(len(builds), 9)
            php = next(command for command in builds if 'php:' in command[2])
            self.assertIn(self.manifest()['images']['php_builder'], php)
            self.assertEqual(web.call_count, 2)
            self.assertEqual(php_scan.call_count, 1)

    def test_arm_php_skip_is_explicit_in_summary_and_does_not_change_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / 'summary.md'
            manifest = self.manifest()
            with patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}):
                selected = smoke.select_fixtures(manifest, 'arm64')
            self.assertNotIn('php', selected)
            self.assertIn('PHP', summary.read_text())
            self.assertIn('not supported', summary.read_text())
            self.assertIn('amd64', summary.read_text())
            self.assertNotIn('smoke_architectures', manifest)
            del manifest['language_architectures']
            with self.assertRaisesRegex(ValueError, 'architecture'):
                smoke.select_fixtures(manifest, 'arm64')

    def test_failed_build_cannot_record_smoke_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            original = json.dumps(self.manifest())
            path.write_text(original)
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', side_effect=subprocess.CalledProcessError(1, ['pack'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    smoke.main()
            self.assertEqual(path.read_text(), original)

    def test_built_but_unrunnable_app_cannot_record_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='wrong')):
                with self.assertRaises(SystemExit):
                    smoke.main()
            self.assertNotIn('smoke_architectures', json.loads(path.read_text()))

    def test_missing_pnpm_in_launch_layer_cannot_record_architecture_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            original = json.dumps(self.manifest())
            path.write_text(original)
            def execute(command, **kwargs):
                if command[:2] == ['docker', 'run'] and command[-1] == 'cnb-smoke-pnpm:amd64':
                    raise subprocess.CalledProcessError(127, command, stderr='pnpm: not found')
                return SimpleNamespace(stdout='cnb-smoke')
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', side_effect=execute), patch('smoke.verify_http'), patch('smoke.php_smoke_scan.scan_application', return_value=PHP_SCAN):
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    smoke.main()
            self.assertEqual(failure.exception.returncode, 127)
            self.assertEqual(path.read_text(), original)

    def test_unclassified_php_application_finding_still_blocks_the_architecture(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'manifest.json'
            original = json.dumps(self.manifest())
            path.write_text(original)
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), \
                    patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')), \
                    patch('smoke.verify_http') as web, \
                    patch('smoke.php_smoke_scan.scan_application', return_value={**PHP_SCAN, 'blocking': [{'finding': {'VulnerabilityID': 'GHSA-real-ar', 'Severity': 'HIGH'}}]}):
                with self.assertRaisesRegex(ValueError, 'unclassified HIGH/CRITICAL'):
                    smoke.main()
            self.assertEqual(path.read_text(), original)
            web.assert_not_called()

    def test_php_environment_classification_must_return_no_remaining_blockers(self):
        for blockers in (None, [{'finding': {'VulnerabilityID': 'CVE-new-header', 'Severity': 'CRITICAL'}}]):
            with self.subTest(blockers=blockers), patch('smoke.php_header_vex.scan_image', return_value={**PHP_SCAN, 'blocking': blockers}) as scan:
                with self.assertRaises(ValueError):
                    smoke.scan_image(SCANNER, 'registry.example.invalid/php@sha256:' + 'c' * 64, 'amd64', header_evidence_dir='/evidence')
                self.assertTrue(scan.call_args.kwargs['allow_derived'])

    def test_runtime_vulnerability_cannot_record_smoke_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')), patch('smoke.scan_image', side_effect=subprocess.CalledProcessError(1, ['trivy'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    smoke.main()
            self.assertNotIn('smoke_architectures', json.loads(path.read_text()))

    def test_unfixed_high_or_critical_application_vulnerability_blocks_architecture_success(self):
        for architecture in ('amd64', 'arm64'):
            for severity in ('HIGH', 'CRITICAL'):
                with self.subTest(architecture=architecture, severity=severity), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    path = root / 'manifest.json'
                    original = json.dumps(self.manifest())
                    path.write_text(original)
                    calls = []
                    with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(root / 'summary.md')}), \
                            patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', architecture, '--scanner', SCANNER]), \
                            patch('smoke.subprocess.run', self._unfixed_vulnerability(severity, architecture, calls)), patch('smoke.verify_http') as web:
                        with self.assertRaises(subprocess.CalledProcessError) as failure:
                            smoke.main()
                    self.assertEqual(failure.exception.returncode, 1)
                    self.assertEqual(path.read_text(), original)
                    self.assertEqual(len([call for call in calls if call[:2] == ['pack', 'build']]), 1)
                    self.assertEqual(len([call for call in calls if SCANNER in call]), 1)
                    self.assertFalse(any(call[:2] == ['docker', 'run'] and SCANNER not in call for call in calls))
                    web.assert_not_called()

    def test_unfixed_high_or_critical_environment_vulnerability_aborts_the_hosted_scan(self):
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows/cnb-smoke.yml').read_text()
        step = workflow.split('      - name: Scan environment images and build/run/scan the native applications\n', 1)[1]
        source = textwrap.dedent(step.split("          python3 - <<'PY'\n", 1)[1].split('\n          PY\n', 1)[0])
        for architecture in ('amd64', 'arm64'):
            for severity in ('HIGH', 'CRITICAL'):
                with self.subTest(architecture=architecture, severity=severity), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    (root / 'lock.json').write_text(json.dumps({'scanner': SCANNER}))
                    path = root / 'manifest.json'
                    manifest = self.manifest()
                    # Exercise the ordinary Trivy CLI with an unfixed package;
                    # profile-specific remaining-finding negatives are separate.
                    manifest['images'] = {'run': manifest['images']['run']}
                    manifest['image_architectures'] = {'run': ['amd64', 'arm64']}
                    original = json.dumps(manifest)
                    path.write_text(original)
                    calls = []
                    environment = {'RUNNER_TEMP': str(root), 'ARCHITECTURE': architecture,
                                   'CNB_SCAN_EVIDENCE_DIR': str(root / 'evidence'),
                                   'DOCKER_CONFIG': str(root / 'docker'), 'GITHUB_STEP_SUMMARY': str(root / 'summary.md')}
                    with patch.dict(os.environ, environment), patch('smoke.subprocess.run', self._unfixed_vulnerability(severity, architecture, calls)):
                        with self.assertRaises(subprocess.CalledProcessError) as failure:
                            exec(compile(source, '.github/workflows/cnb-smoke.yml', 'exec'), {})
                    self.assertEqual(failure.exception.returncode, 1)
                    self.assertEqual(path.read_text(), original)
                    self.assertEqual(len(calls), 1)

    def _unfixed_vulnerability(self, severity, architecture, calls):
        # A scanner CLI boundary with the Trivy --ignore-unfixed semantics:
        # an affected package with no FixedVersion remains reportable by default.
        finding = {'Results': [{'Vulnerabilities': [{'VulnerabilityID': 'CVE-TEST-UNFIXED',
                                                    'Severity': severity, 'Status': 'affected', 'FixedVersion': ''}]}]}
        def execute(command, **kwargs):
            calls.append(command)
            if SCANNER in command:
                self.assertTrue(kwargs['check'])
                self.assertEqual(command[command.index('--platform') + 1], 'linux/' + architecture)
                self.assertEqual(command[command.index('--severity') + 1], 'HIGH,CRITICAL')
                self.assertEqual(command[command.index('--exit-code') + 1], '1')
                if '--ignore-unfixed' not in command:
                    raise subprocess.CalledProcessError(1, command, output=json.dumps(finding))
            return SimpleNamespace(stdout='cnb-smoke')
        return execute

    def test_skill_update_preserves_existing_gates_and_is_idempotent(self):
        source = '# Release\n- 只用这些工作流：`release.yml`。\n### 第 2 步：确认全量 E2E\n必须人明确回复「跑 E2E」。\n### 第 3 步\n两道审批由人批准。\n'
        updated = update_release_skill.updated(source)
        self.assertEqual(update_release_skill.updated(updated), updated)
        self.assertIn('必须人明确回复「跑 E2E」。', updated)
        self.assertIn('两道审批由人批准。', updated)
        self.assertLess(updated.index(update_release_skill.SECTION), updated.index('### 第 2 步：'))
        with self.assertRaises(ValueError):
            update_release_skill.updated('# unexpected source layout\n')

    def test_web_smoke_checks_response_and_always_removes_container(self):
        import io
        response = io.BytesIO(b'cnb-smoke')
        response.status = 200
        results = [SimpleNamespace(stdout='container'), SimpleNamespace(stdout='127.0.0.1:12345'), SimpleNamespace(stdout='')]
        with patch('smoke.subprocess.run', side_effect=results) as run, patch('smoke.urllib.request.urlopen', return_value=response):
            smoke.verify_http('image', 'arm64')
            self.assertEqual(run.call_args.args[0], ['docker', 'rm', '-f', 'container'])
        with patch('smoke.subprocess.run', side_effect=results) as run:
            with self.assertRaisesRegex(ValueError, 'expected HTTP'):
                smoke.verify_http('image', 'arm64', timeout=0)
            self.assertEqual(run.call_args.args[0], ['docker', 'rm', '-f', 'container'])


if __name__ == '__main__':
    unittest.main()

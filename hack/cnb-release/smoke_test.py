import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import smoke
import update_release_skill

SCANNER = 'docker.io/aquasec/trivy:1@sha256:' + 'a' * 64


# capability_id: rainbond.release.cnb-smoke
class SmokeTests(unittest.TestCase):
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
            self.assertEqual(len(scans), 8)
            self.assertTrue(all('--ignore-unfixed' in c and '--exit-code' in c for c in scans))
            self.assertFalse(any(c[:2] == ['pack', 'build'] and 'php:' in c[2] for c in calls))
            self.assertEqual({key: value for key, value in updated.items() if key != 'smoke_architectures'}, self.manifest())

    def test_amd64_actually_builds_scans_and_runs_php(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')) as commands, patch('smoke.verify_http') as web:
                smoke.main()
            builds = [call.args[0] for call in commands.call_args_list if call.args[0][:2] == ['pack', 'build']]
            self.assertEqual(len(builds), 9)
            php = next(command for command in builds if 'php:' in command[2])
            self.assertIn(self.manifest()['images']['php_builder'], php)
            self.assertEqual(web.call_count, 2)
            self.assertTrue(any(SCANNER in call.args[0] and any('php:' in part for part in call.args[0]) for call in commands.call_args_list))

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
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', side_effect=execute), patch('smoke.verify_http'):
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    smoke.main()
            self.assertEqual(failure.exception.returncode, 127)
            self.assertEqual(path.read_text(), original)

    def test_runtime_vulnerability_cannot_record_smoke_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.json'
            path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), patch('smoke.subprocess.run', return_value=SimpleNamespace(stdout='cnb-smoke')), patch('smoke.scan_image', side_effect=subprocess.CalledProcessError(1, ['trivy'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    smoke.main()
            self.assertNotIn('smoke_architectures', json.loads(path.read_text()))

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

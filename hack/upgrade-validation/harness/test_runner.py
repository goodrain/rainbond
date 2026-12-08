import contextlib
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('isolated_runner', Path(__file__).with_name('runner.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerBoundaryTests(unittest.TestCase):
    def test_never_uses_a_developer_or_customer_host(self):
        for env in ({}, {'RUNNER_ENVIRONMENT': 'self-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond'},
                    {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'someone/else'}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'start']), patch.object(runner, 'command') as call:
                with self.assertRaises(SystemExit): runner.main()
                call.assert_not_called()

    def test_actual_attempt_is_required_even_for_cleanup(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond'}
        with patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'cleanup']), patch.object(runner.subprocess, 'run') as call:
            with self.assertRaises(SystemExit): runner.main()
            call.assert_not_called()

    def test_cleanup_only_names_the_current_isolated_container(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2'}
        with patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'cleanup']), patch.object(runner.subprocess, 'run') as call:
            runner.main()
            self.assertEqual(call.call_args.args[0], ['docker', 'rm', '-f', 'cnb-upgrade-123-2'])

    def test_baseline_is_the_measured_official_612_index(self):
        self.assertEqual(runner.BASE, 'docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433')

    def test_start_accepts_only_the_pre_install_access_record(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1'}
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, 'OUT', Path(tmp)), \
                patch.dict(os.environ, env, clear=True), patch('sys.argv', ['runner.py', 'start']), \
                patch.object(runner.platform, 'system', return_value='Linux'), \
                patch.object(runner.platform, 'machine', return_value='unknown'):
            Path(tmp, 'private-e2e-access.json').write_text('{}')
            with self.assertRaises(SystemExit) as accepted: runner.main()
            self.assertIn('only native', str(accepted.exception))
            Path(tmp, 'baseline-install.json').write_text('{}')
            with self.assertRaises(SystemExit) as refused: runner.main()
            self.assertIn('pre-existing', str(refused.exception))


if __name__ == '__main__':
    unittest.main()

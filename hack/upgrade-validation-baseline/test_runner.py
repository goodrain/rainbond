"""Offline phase/guard checks. Never starts Docker, a VM, a service or an external request."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('public_612_baseline', Path(__file__).with_name('runner.py'))
baseline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baseline)
ENV = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
       'BASELINE_REPOSITORY_PUBLIC': 'true', 'GITHUB_REF': baseline.BRANCH,
       'GITHUB_EVENT_NAME': 'push', 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
       'GITHUB_SHA': 'a' * 40, 'EXPECTED_ARCH': 'amd64'}


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='baseline612-offline-')
        self.root = Path(self.temp.name)
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.dict(os.environ, {**ENV, 'RUNNER_TEMP': str(self.root)}, clear=True))
        self.stack.enter_context(patch.object(baseline, 'ROOT', self.root))
        self.stack.enter_context(patch.object(baseline.platform, 'system', return_value='Linux'))
        self.stack.enter_context(patch.object(baseline.platform, 'machine', return_value='x86_64'))

    def tearDown(self):
        self.stack.close()
        self.temp.cleanup()

    def mocked_upstream(self, cpu=4, memory_gib=16, free_gib=40):
        runner = baseline.load_upstream()
        load = self.stack.enter_context(patch.object(baseline, 'load_upstream', return_value=runner))
        self.stack.enter_context(patch.object(runner.os, 'cpu_count', return_value=cpu))
        self.stack.enter_context(patch.object(runner.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=free_gib * 1024**3)))
        real_path = Path
        self.stack.enter_context(patch.object(runner, 'Path', side_effect=lambda value: types.SimpleNamespace(read_text=lambda: 'MemTotal: %d kB\n' % (memory_gib * 1024**2)) if str(value) == '/proc/meminfo' else real_path(value)))
        def docker_run(args, **kwargs):
            if args[:3] == ['docker', 'exec', 'cnb-upgrade-123-2']:
                return subprocess.CompletedProcess(args, 0, b'fixture-embedded-chart', b'')
            return subprocess.CompletedProcess(args, 1, '', '')
        raw = self.stack.enter_context(patch.object(runner.subprocess, 'run', side_effect=docker_run))
        popen = self.stack.enter_context(patch.object(runner.subprocess, 'Popen'))
        def command(args, **kwargs):
            if args[:2] == ['hostname', '-I']: return '172.17.0.2'
            if args[:3] == ['docker', 'image', 'inspect']:
                return json.dumps({'image_id': 'sha256:' + 'b' * 64, 'architecture': os.environ['EXPECTED_ARCH'], 'os': 'linux',
                                   'repo_digests': ['rainbond/rainbond@' + baseline.BASE.rsplit('@', 1)[1]]})
            if args[:3] == ['docker', 'ps', '-a']: return ''
            if 'kubectl' in args and 'get' in args and 'ns' in args:
                return json.dumps({'metadata': {'uid': 'namespace-fixture'}})
            if 'kubectl' in args and 'get' in args and 'pods' in args:
                return json.dumps({'items': [{'metadata': {'namespace': 'rbd-system', 'name': 'fixture-api', 'uid': 'pod-fixture'},
                  'spec': {'containers': [{'image': 'example.test/api:6.12', 'env': [{'value': 'DO_NOT_REPORT'}]}]},
                  'status': {'phase': 'Running', 'containerStatuses': [{'name': 'api', 'imageID': 'example.test/api@sha256:' + 'c' * 64,
                  'ready': True, 'restartCount': 0, 'state': {'running': {'startedAt': 'not-reported'}}}]}}]})
            return 'ok'
        commands = self.stack.enter_context(patch.object(runner, 'command', side_effect=command))
        self.stack.enter_context(patch.object(runner.urllib.request, 'urlopen', side_effect=lambda *a, **k: io.BytesIO(json.dumps({'data': {'bean': {'version': {'value': 'v6.12.0-release-k3s'}}}}).encode())))
        return runner, commands, raw, popen

    def test_reviewed_exact_upstream_hash_and_baseline_pin(self):
        runner = baseline.load_upstream()
        self.assertEqual(runner.BASE, baseline.BASE)
        self.assertTrue(runner.BASE.endswith('@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433'))

    def test_wrong_boundaries_block_before_loading_any_runner(self):
        for key, value in [('RUNNER_ENVIRONMENT', 'self-hosted'), ('GITHUB_REPOSITORY', 'someone/else'),
                           ('BASELINE_REPOSITORY_PUBLIC', 'false'), ('GITHUB_REF', 'refs/heads/main'),
                           ('GITHUB_EVENT_NAME', 'pull_request'), ('GITHUB_RUN_ATTEMPT', ''), ('EXPECTED_ARCH', 'arm64')]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), patch.object(baseline, 'load_upstream') as load:
                with self.assertRaises(RuntimeError): baseline.execute('start')
                load.assert_not_called()

    def test_actual_start_keeps_resource_guard_and_never_pulls_on_shortfall(self):
        for cpu, mem, disk in [(2, 16, 40), (4, 8, 40), (4, 16, 20)]:
            with self.subTest(cpu=cpu, mem=mem, disk=disk):
                # Each start gets its own empty evidence location, as an actual fresh hosted VM does.
                with tempfile.TemporaryDirectory(dir=self.root) as fresh, patch.object(baseline, 'ROOT', Path(fresh)):
                    with contextlib.ExitStack() as local:
                        original_stack = self.stack
                        self.stack = local
                        try: runner, commands, raw, popen = self.mocked_upstream(cpu, mem, disk)
                        finally: self.stack = original_stack
                        with self.assertRaisesRegex(RuntimeError, 'blocked_resources'): baseline.execute('start')
                        commands.assert_not_called()
                        raw.assert_not_called()
                        popen.assert_not_called()
                        result = json.loads((Path(fresh) / 'evidence/phase-start.json').read_text())
                        self.assertFalse(result['production_ready'])

    def test_start_reaches_actual_upstream_snapshot_without_starting_source_server(self):
        runner, commands, raw, popen = self.mocked_upstream()
        result = baseline.execute('start')
        self.assertTrue(result['baseline_install_passed'])
        self.assertFalse(result['actual_upgrade'])
        self.assertFalse(result['production_ready'])
        popen.assert_not_called()
        self.assertFalse((self.root / 'sources').exists())
        self.assertFalse((self.root / 'evidence/source-server.json').exists())
        recorded = json.loads((self.root / 'evidence/baseline-install.json').read_text())
        self.assertEqual(recorded['rbd_system_uid'], 'namespace-fixture')
        self.assertTrue(recorded['embedded_chart_sha256'])
        self.assertNotIn('DO_NOT_REPORT', json.dumps(recorded))
        calls = [call.args[0] for call in commands.call_args_list]
        self.assertIn(['docker', 'pull', '--platform', 'linux/amd64', baseline.BASE], calls)
        self.assertEqual(sum('rollout' in args for args in calls), 5)
        self.assertFalse(any('logs' in args for args in calls))

    def test_native_arm_start_uses_arm_image_without_emulation(self):
        with patch.dict(os.environ, {'EXPECTED_ARCH': 'arm64'}), patch.object(baseline.platform, 'machine', return_value='aarch64'):
            runner, commands, raw, popen = self.mocked_upstream()
            result = baseline.execute('start')
            self.assertEqual(result['architecture'], 'arm64')
            calls = [call.args[0] for call in commands.call_args_list]
            self.assertIn(['docker', 'pull', '--platform', 'linux/arm64', baseline.BASE], calls)
            self.assertFalse(any('qemu' in str(args).lower() for args in calls))
            popen.assert_not_called()

    def test_native_docker_metadata_mismatch_is_a_real_failure(self):
        runner, commands, _, _ = self.mocked_upstream()
        previous = commands.side_effect
        commands.side_effect = lambda args, **kw: json.dumps({'architecture': 'arm64', 'os': 'linux'}) if args[:3] == ['docker', 'image', 'inspect'] else previous(args, **kw)
        with self.assertRaisesRegex(RuntimeError, 'baseline_install_failed'): baseline.execute('start')
        self.assertFalse(json.loads((self.root / 'evidence/phase-start.json').read_text())['passed'])

    def test_diagnose_filters_env_and_raw_container_messages(self):
        runner, commands, _, _ = self.mocked_upstream()
        baseline.execute('diagnose')
        body = (self.root / 'evidence/pod-status.json').read_text()
        self.assertNotIn('DO_NOT_REPORT', body)
        self.assertNotIn('startedAt', body)
        self.assertTrue(json.loads((self.root / 'evidence/phase-diagnose.json').read_text())['bounded_diagnostics_available'])

    def test_cleanup_uses_only_actual_current_container_and_confirms_absence(self):
        runner, commands, raw, _ = self.mocked_upstream()
        self.assertTrue(baseline.execute('cleanup')['container_removed'])
        self.assertEqual(raw.call_args.args[0], ['docker', 'rm', '-f', 'cnb-upgrade-123-2'])
        self.assertEqual(commands.call_args.args[0], ['docker', 'ps', '-a', '--filter', 'name=^/cnb-upgrade-123-2$', '--format', '{{.Names}}'])

    def test_leftover_container_fails_cleanup(self):
        runner, commands, _, _ = self.mocked_upstream()
        commands.return_value = 'cnb-upgrade-123-2'
        commands.side_effect = None
        with self.assertRaisesRegex(RuntimeError, 'remains'): baseline.execute('cleanup')
        self.assertFalse(json.loads((self.root / 'evidence/phase-cleanup.json').read_text())['container_removed'])

    def test_success_report_still_cannot_count_as_upgrade_or_production_gate(self):
        for phase in ('start', 'diagnose', 'cleanup'):
            baseline.save('phase-' + phase + '.json', {'passed': True})
        result = baseline.execute('report')
        self.assertTrue(result['baseline_preflight_passed'])
        for key in ('actual_upgrade', 'production_ready', 'upgrade_gate_eligible'): self.assertIs(result[key], False)

    def test_missing_or_failed_phase_never_becomes_success(self):
        baseline.save('phase-start.json', {'passed': False, 'category': 'blocked_resources'})
        self.assertFalse(baseline.execute('report')['baseline_preflight_passed'])

    def test_verify_images_phase_is_not_exposed(self):
        with patch('sys.argv', ['runner.py', 'verify-images']), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit): baseline.main()


if __name__ == '__main__':
    unittest.main()

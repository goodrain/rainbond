"""Manual release intents checkpoint reviewed inputs before candidate preparation."""
import contextlib
import io
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]


# capability_id: rainbond.release.cnb-manual-intent-workflow
class ManualIntentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / '.github/workflows/prepare-cnb-release.yml').read_text())
        self.events = self.workflow.get('on', self.workflow.get(True))
        self.steps = self.workflow['jobs']['lock']['steps']

    def start_step(self):
        return next(step for step in self.steps if step.get('id') == 'start-intent')

    def environment(self, folder):
        return {'VERSION': 'v6.13.0-release', 'MODE': 'production', 'RELEASE_NOTES': 'Reviewed release notes',
                'DELIVERY': 'online', 'LOCK_RUN_ID': '', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
                'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': 'a' * 40,
                'GH_TOKEN': '$GITHUB_TOKEN', 'GITHUB_OUTPUT': str(folder / 'output'),
                'GITHUB_STEP_SUMMARY': str(folder / 'summary'),
                'REVIEWED_ROI_SOURCE_SHA': 'b' * 40, 'REVIEWED_E2E_HEAD_SHA': 'c' * 40, 'REVIEWED_E2E_PR': '123'}

    def execute(self, environment, call):
        with patch.dict(os.environ, environment, clear=True), patch.object(subprocess, 'run', side_effect=call), \
                contextlib.redirect_stdout(io.StringIO()):
            exec(compile(self.start_step()['run'], '<manual-intent-workflow>', 'exec'), {'__name__': '__main__'})

    def test_manual_intent_is_explicit_and_regular_candidate_preparation_stays_opt_out(self):
        for event in ('workflow_call', 'workflow_dispatch'):
            inputs = self.events[event]['inputs']
            self.assertIs(inputs['release_intent']['default'], False)
            self.assertEqual(inputs['mode']['default'], 'production')
            self.assertEqual(inputs['notes']['default'], '')
        manual = self.events['workflow_dispatch']['inputs']
        self.assertEqual(manual['mode']['options'], ['test', 'production'])
        self.assertLessEqual(len(manual), 10)
        self.assertEqual(self.start_step()['if'],
                         "inputs.release_intent && github.event_name == 'workflow_dispatch' && "
                         "startsWith(github.workflow_ref, format('{0}/.github/workflows/prepare-cnb-release.yml@', github.repository))")

    def test_start_uses_only_reviewed_repository_vars_for_private_source_pins(self):
        env = self.start_step()['env']
        for key in ('REVIEWED_ROI_SOURCE_SHA', 'REVIEWED_E2E_HEAD_SHA', 'REVIEWED_E2E_PR'):
            self.assertEqual(env[key], '${{ vars.' + key + ' }}')
            self.assertNotIn(key.lower(), self.events['workflow_dispatch']['inputs'])

    def test_complete_manual_request_starts_original_intent_and_exports_its_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = self.environment(root)
            env['RELEASE_NOTES'] = 'Notes containing "$VERSION" and $(not-a-command)\nsecond line'
            calls = []
            def start(command, **kwargs):
                calls.append(command)
                self.assertIs(kwargs.get('check'), True)
                self.assertEqual(os.environ['RELEASE_NOTES'], env['RELEASE_NOTES'])
                Path(env['GITHUB_OUTPUT']).write_text('prepare=true\nintent_id=' + 'd' * 64 + '\n')
            self.execute(env, start)
            self.assertEqual(calls, [[sys.executable, 'hack/cnb-release/release_entry.py', 'start',
                                      '--version', 'v6.13.0-release', '--mode', 'production']])
            self.assertIn('d' * 64, (root / 'summary').read_text())
            self.assertIn('intent_id_ap=' + 'N' * 64, (root / 'output').read_text())

    def test_start_failure_keeps_downstream_lock_resolution_blocked(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = self.environment(root)
            def failed(command, **kwargs):
                raise subprocess.CalledProcessError(1, command)
            with self.assertRaises(subprocess.CalledProcessError):
                self.execute(env, failed)
            self.assertFalse((root / 'summary').exists())

    def test_test_mode_remains_bound_to_its_original_intent(self):
        with tempfile.TemporaryDirectory() as folder:
            env = {**self.environment(Path(folder)), 'MODE': 'test'}
            def start(command, **kwargs):
                self.assertEqual(command[-2:], ['--mode', 'test'])
                Path(env['GITHUB_OUTPUT']).write_text('prepare=true\nintent_id=' + 'e' * 64 + '\n')
            self.execute(env, start)
            self.assertIn('(test)', (Path(folder) / 'summary').read_text())

    def test_missing_invalid_pins_delivery_or_foreign_lock_stop_before_journal_or_native_effects(self):
        cases = [('REVIEWED_ROI_SOURCE_SHA', ''), ('REVIEWED_E2E_HEAD_SHA', 'main'), ('REVIEWED_E2E_PR', ''),
                 ('REVIEWED_E2E_PR', '0'), ('DELIVERY', 'offline'), ('LOCK_RUN_ID', '42'),
                 ('MODE', 'other'), ('GITHUB_REPOSITORY', 'other/rainbond'), ('VERSION', 'v0.0.0-release')]
        with tempfile.TemporaryDirectory() as folder:
            for key, value in cases:
                env = {**self.environment(Path(folder)), key: value}
                with self.subTest(key=key, value=value), patch.object(subprocess, 'run') as call:
                    with self.assertRaises(SystemExit):
                        self.execute(env, call)
                    call.assert_not_called()

    def test_first_intent_does_not_reject_an_explicit_fresh_lock_resolution(self):
        step = self.start_step()
        self.assertNotIn('REFRESH', step.get('env', {}))
        resolver = next(s for s in self.steps if s.get('id') == 'resolve')['run']
        self.assertIn('if [ -f "$RUNNER_TEMP/intent-lock.json" ]', resolver)
        self.assertIn('[ "$REFRESH" != true ]', resolver)

    def test_finalized_intent_never_starts_a_second_native_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = self.environment(root)
            def completed(command, **kwargs):
                Path(env['GITHUB_OUTPUT']).write_text('prepare=false\nintent_id=' + 'd' * 64 + '\n')
            with self.assertRaisesRegex(SystemExit, 'finalized|continuation'):
                self.execute(env, completed)

    def test_journal_steps_share_mode_notes_and_checkpoint_order(self):
        start = self.start_step()
        phases = [next(s for s in self.steps if 'release_entry.py ' + phase in s.get('run', ''))
                  for phase in ('restore-lock', 'pin-lock')]
        final = next(s for s in self.workflow['jobs']['finalize']['steps']
                     if 'release_entry.py prepared' in s.get('run', ''))
        self.assertLess(self.steps.index(start), self.steps.index(phases[0]))
        self.assertLess(self.steps.index(phases[0]), self.steps.index(phases[1]))
        for step in [start, *phases, final]:
            self.assertEqual(step['env']['MODE'], "${{ inputs.mode || 'production' }}")
            self.assertEqual(step['env']['RELEASE_NOTES'], '${{ inputs.notes }}')
            if step is not start:
                self.assertEqual(step['if'], 'inputs.release_intent')
                self.assertIn('--mode "$MODE"', step['run'])
        self.assertEqual(self.workflow['jobs']['lock']['outputs']['release_intent_id_ap'], '${{ steps.restore-intent-lock.outputs.intent_id_ap }}')
        self.assertIn('release_intent_id_ap', self.events['workflow_call']['outputs'])
        self.assertFalse(any('release_entry.py scan' in s.get('run', '') for job in self.workflow['jobs'].values()
                             for s in job.get('steps', [])))

    def test_restore_exports_original_identity_only_after_existing_journal_check_succeeds(self):
        import release_intent
        step = next(s for s in self.steps if s.get('id') == 'restore-intent-lock')
        for status in (0, 7):
            with self.subTest(restore_status=status), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                env = self.environment(root)
                env.update(MODE='test', RUNNER_TEMP=str(root), PATH=str(root) + os.pathsep + os.environ['PATH'])
                fake = root / 'python3'
                fake.write_text('#!/bin/sh\n'
                                'if [ "$1" = hack/cnb-release/release_entry.py ]; then\n'
                                '  printf "%s\\n" "$@" > "$RUNNER_TEMP/restore-arguments"\n'
                                '  exit ' + str(status) + '\n'
                                'fi\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
                fake.chmod(0o755)
                result = subprocess.run(['bash', '-c', step['run']], cwd=ROOT, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, status, result.stderr)
                arguments = (root / 'restore-arguments').read_text().splitlines()
                self.assertEqual(arguments[:2], ['hack/cnb-release/release_entry.py', 'restore-lock'])
                self.assertEqual(arguments[arguments.index('--mode') + 1], 'test')
                if status:
                    self.assertFalse((root / 'output').exists())
                else:
                    identity = release_intent.create(env['VERSION'], env['GITHUB_REPOSITORY'], env['GITHUB_RUN_ID'])['id']
                    self.assertEqual((root / 'output').read_text(),
                                     'intent_id_ap=' + identity.translate(str.maketrans('0123456789abcdef', 'ABCDEFGHIJKLMNOP')) + '\n')

    def test_manual_step_uses_real_start_to_persist_mode_notes_and_complete_reviewed_pins(self):
        import release_entry as entry
        from release_entry_test import MemoryAPI
        memory = MemoryAPI()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = self.environment(root)
            def real_start(command, **kwargs):
                with patch.object(entry, 'API', return_value=memory), patch('sys.argv', command[1:]):
                    entry.main()
            self.execute(env, real_start)
            identity = entry.intent.create(env['VERSION'], env['GITHUB_REPOSITORY'], env['GITHUB_RUN_ID'])['id']
            state = entry.Journal(memory, env['GITHUB_REPOSITORY'], identity).load()['state']
            self.assertEqual(state['mode'], 'production')
            self.assertEqual(state['notes'], env['RELEASE_NOTES'])
            self.assertEqual(state['reviewed_private_sources'], {'roi_source_sha': 'b' * 40,
                                                               'e2e_head_sha': 'c' * 40, 'e2e_pr': '123'})
            self.assertIsNone(state['candidate'])
            self.assertIsNone(state['effect'])


if __name__ == '__main__':
    unittest.main()

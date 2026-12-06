import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())


class WorkflowTests(unittest.TestCase):
    def test_formal_notifications_are_restricted_to_production_paths(self):
        jobs = workflow('release.yml')['jobs']
        self.assertEqual(jobs['notify-failure']['if'], "failure() && inputs.mode == 'production'")
        self.assertIn("inputs.mode == 'production'", jobs['images']['if'])
        self.assertIn("needs.images.result == 'success'", jobs['draft']['if'])
        self.assertIn('draft', jobs['go']['needs'] if isinstance(jobs['go']['needs'], list) else [jobs['go']['needs']])
        for name, job in jobs.items():
            notifications = [s for s in job.get('steps', []) if ' notify ' in s.get('run', '')]
            if notifications:
                self.assertIn(name, ('draft', 'go', 'notify-failure'))

    def test_version_only_entry_retains_production_semantics_and_test_is_explicit(self):
        w = workflow('release.yml')
        events = w.get('on', w.get(True))
        self.assertEqual(events['workflow_dispatch']['inputs']['mode']['default'], 'production')
    def test_existing_two_formal_approvals_and_native_gates_remain(self):
        jobs = workflow('release.yml')['jobs']
        self.assertEqual(jobs['go']['environment'], 'release-go')
        run = '\n'.join(step.get('run', '') for step in jobs['go']['steps'])
        self.assertIn('release-publish.yml', run)
        self.assertIn('Mains unchanged since the gate', [step.get('name') for step in jobs['go']['steps']])
        self.assertIn("inputs.mode == 'production'", jobs['build']['if'])
        self.assertIn("inputs.mode == 'production'", jobs['images']['if'])
        prepare = workflow('prepare-cnb-release.yml')['jobs']
        self.assertEqual(set(prepare['finalize']['needs']), {'lock', 'assemble', 'smoke-amd64', 'smoke-arm64'})
        self.assertIn('dependencies-amd64', prepare['dependencies-arm64']['needs'])

    def test_lock_is_persisted_before_native_builds_and_candidate_saved_after_finalize(self):
        jobs = workflow('prepare-cnb-release.yml')['jobs']
        steps = jobs['lock']['steps']
        pin = next(i for i, s in enumerate(steps) if 'release_entry.py pin-lock' in s.get('run', ''))
        emit = next(i for i, s in enumerate(steps) if s.get('id') == 'payload')
        self.assertLess(pin, emit)
        finalize = jobs['finalize']['steps']
        save = next(i for i, s in enumerate(finalize) if 'release_entry.py prepared' in s.get('run', ''))
        ready = next(i for i, s in enumerate(finalize) if s.get('id') == 'ready-output')
        self.assertGreater(save, ready)
        for step in finalize[ready + 1:]:
            self.assertNotIn('write_bytes', step.get('run', ''))
            self.assertNotIn('write_text', step.get('run', ''))

    def test_OR1_rendered_ready_output_runs_under_actual_checkout(self):
        step = next(s for s in workflow('prepare-cnb-release.yml')['jobs']['finalize']['steps']
                    if s.get('id') == 'ready-output')
        self.assertEqual(step['working-directory'], 'rainbond')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            checkout = root / step['working-directory']
            path = checkout / 'hack/cnb-release/cnb-release.json'
            path.parent.mkdir(parents=True)
            original = b'{"source":"exact finalized bytes 6422"}\n'
            path.write_bytes(original)
            output = root / 'output'
            subprocess.run(['python3', '-c', step['run']], cwd=checkout, check=True,
                           env=dict(os.environ, GITHUB_OUTPUT=str(output), PLATFORM_PR='', CONSOLE_PR=''))
            values = dict(line.split('=', 1) for line in output.read_text().splitlines())
            decoded = values['sha256_ap'].translate(str.maketrans('ABCDEFGHIJKLMNOP', '0123456789abcdef'))
            self.assertEqual(decoded, hashlib.sha256(original).hexdigest())
            self.assertEqual(path.read_bytes(), original)

    def test_transport_runtime_context_and_bundle_stay_fixed(self):
        steps = workflow('cnb-package.yml')['jobs']['package']['steps']
        action = next(s for s in steps if s.get('uses', '').startswith('actions/github-script@'))
        self.assertIn('--artifact-upload-action', action['with']['script'])
        self.assertIn("'resources'", action['env']['KIND'])
        bundle = next(s for s in steps if s.get('with', {}).get('repository') == 'actions/upload-artifact')
        self.assertEqual(bundle['with']['ref'], 'ea165f8d65b6e75b540449e92b4886f43607fa02')
        self.assertFalse(any('hosted.py resources' in s.get('run', '') for s in steps))

    def test_acceptance_has_no_mutation_privilege_or_secret_and_resume_executes_main(self):
        w = workflow('cnb-release-orchestration-acceptance.yml')
        self.assertEqual(w['permissions'], {'contents': 'read'})
        self.assertNotIn('secrets.', str(w))
        resume = workflow('cnb-release-continuation.yml')['jobs']['resume']
        checkout = resume['steps'][0]['with']
        self.assertEqual(checkout['ref'], '${{ github.event.repository.default_branch }}')
        self.assertFalse(checkout['persist-credentials'])


if __name__ == '__main__':
    unittest.main()

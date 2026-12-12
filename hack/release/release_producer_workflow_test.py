"""Keep normal release builds tied to their real native producer evidence."""
from pathlib import Path
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class ReleaseProducerWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / '.github/workflows/release-v6.yml').read_text())
        self.jobs = self.workflow['jobs']

    # capability_id: rainbond.release.native-producer-workflow
    def test_release_guards_and_precompile_verify_frozen_run_without_legacy_producer_context(self):
        steps = self.jobs['rainbond-unit-test']['steps']
        self.assertFalse(any(
            s.get('name') == 'Require the reviewed producer context for formal versions'
            for s in steps
        ))
        repo_guard = next(s for s in steps if s.get('name') == 'Refuse release versions outside goodrain/rainbond')
        self.assertIn("endsWith(inputs.version, '-release')", repo_guard['if'])
        self.assertIn("github.repository != 'goodrain/rainbond'", repo_guard['if'])
        self.assertNotEqual(subprocess.run(['bash', '-e', '-c', repo_guard['run']], capture_output=True).returncode, 0)

        arch_guard = next(s for s in steps if s.get('name') == 'Refuse single-arch builds of release versions')
        self.assertIn("endsWith(inputs.version, '-release')", arch_guard['if'])
        self.assertIn("inputs.platforms != 'linux/amd64,linux/arm64'", arch_guard['if'])
        self.assertNotEqual(subprocess.run(['bash', '-e', '-c', arch_guard['run']], capture_output=True).returncode, 0)

        unit_vf = next(s for s in steps if 'cnb_formal_selector.py verify-frozen' in s.get('run', ''))
        unit_test = next(s for s in steps if s.get('name') == 'Run unit tests')
        self.assertLess(steps.index(unit_vf), steps.index(unit_test))
        self.assertNotIn("producer_context != ''", unit_vf.get('if', ''))
        self.assertIn('verify-frozen --repo .', unit_vf['run'])

        region_steps = self.jobs['rainbond-region']['steps']
        region_vf = next(s for s in region_steps if 'cnb_formal_selector.py verify-frozen' in s.get('run', ''))
        region_build = next(s for s in region_steps if s.get('id') == 'build')
        self.assertLess(region_steps.index(region_vf), region_steps.index(region_build))
        self.assertNotIn("producer_context != ''", region_vf.get('if', ''))
        self.assertIn('verify-frozen --repo .', region_vf['run'])

        context = next(s for s in steps if s.get('id') == 'producer-context')
        self.assertIn('release_build_proof.py context', context['run'])
        self.assertEqual(context['env']['PLATFORMS'], '${{ inputs.platforms }}')
        self.assertIn('producer_ref_ap', self.workflow[True]['workflow_call']['outputs'])

    def test_all_sixteen_native_jobs_record_the_actual_build_output(self):
        native = {
            'rainbond-region': ['api', 'chaos', 'worker', 'init-probe', 'mq'],
            'rainbond-operator': ['operator'], 'rainbond-ui': ['ui'], 'rainbond-allinone': ['console'],
        }
        count = 0
        for name, roles in native.items():
            job = self.jobs[name]
            self.assertIs(job['strategy']['fail-fast'], False)
            self.assertEqual(job['strategy']['matrix']['arch'], ['amd64', 'arm64'])
            self.assertIn('ubuntu-24.04-arm', job['runs-on'])
            self.assertIn('native-', job['name'])
            if name == 'rainbond-region':
                self.assertEqual(job['strategy']['matrix']['component'], roles)
            count += len(roles) * len(job['strategy']['matrix']['arch'])
            steps = job['steps']
            metadata = next(s for s in steps if s.get('id') == 'native-metadata')
            self.assertIn('release_build_proof.py', metadata['run'])
            self.assertIn('--root source', metadata['run'])
            record = next(s for s in steps if s.get('id') == 'native-proof')
            self.assertIn('release_build_proof.py record', record['run'])
            self.assertIn('outputs.digest', record['env']['BUILDX_DIGEST'])
            upload = next(s for s in steps if s.get('with', {}).get('name', '').startswith('release-build-part-'))
            self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertEqual(count, 16)
        aggregate = self.jobs['producer-receipt']
        self.assertTrue(set(native).issubset(aggregate['needs']))
        commands = [s['run'] for s in aggregate['steps'] if 'run' in s]
        for command in ('collect', 'project', 'finish', 'reference'):
            self.assertTrue(any('release_build_proof.py ' + command in run for run in commands))

    def test_console_security_captures_belong_to_the_actual_native_image(self):
        steps = self.jobs['rainbond-allinone']['steps']
        native = next(s for s in steps if s.get('id') == 'native-build')
        self.assertIn('console_native_export.py build', native['run'])
        self.assertIn('--metadata "$RUNNER_TEMP/native-metadata.json"', native['run'])
        bind = next(s for s in steps if 'console_native_export.py bind' in s.get('run', ''))
        attach = next(s for s in steps if 'console_native_export.py attach' in s.get('run', ''))
        record = next(s for s in steps if s.get('id') == 'native-proof')
        self.assertLess(steps.index(native), steps.index(bind))
        self.assertLess(steps.index(bind), steps.index(attach))
        self.assertLess(steps.index(attach), steps.index(record))
        cleanup = next(s for s in steps if 'console_native_export.py cleanup' in s.get('run', ''))
        self.assertIn('always()', cleanup['if'])

    def test_current_ssh_registry_sync_is_preserved(self):
        for name in ('sync-aliyun', 'multi-arch-manifest'):
            commands = [s for s in self.jobs[name]['steps'] if 'sync-image-ssh.sh' in s.get('run', '')]
            self.assertEqual(len(commands), 1)
            self.assertIn('REGISTRY_SYNC_SSH_KNOWN_HOSTS', commands[0]['env'])
        self.assertEqual(self.jobs['sync-aliyun']['timeout-minutes'], 90)


if __name__ == '__main__':
    unittest.main()

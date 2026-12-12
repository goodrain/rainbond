"""Guard the clean CNB release DAG, approval environments, and target guards."""
from pathlib import Path
import os
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# capability_id: rainbond.release.formal-workflow-order
class ReleaseWorkflowGateTests(unittest.TestCase):
    def test_release_workflow_clean_cnb_dag_and_approval_gate(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())
        inputs = workflow[True]['workflow_dispatch']['inputs']
        self.assertTrue(inputs['version']['required'])
        self.assertNotIn('continuation_id', inputs)
        jobs = workflow['jobs']
        self.assertNotIn('cnb-state', jobs)

        gate_runs = '\n'.join(step.get('run', '') for step in jobs['gate']['steps'])
        self.assertIn('cnb_formal_selector.py verify-frozen --repo .', gate_runs)
        self.assertIn('check-e2e', gate_runs)
        self.assertIn('the E2E gate cannot be skipped on goodrain/rainbond', gate_runs)

        self.assertEqual(jobs['build']['with']['platforms'], 'linux/amd64,linux/arm64')
        self.assertNotIn('producer_context', jobs['build']['with'])
        self.assertNotIn('RELEASE_STANDALONE', jobs['standalone']['if'])

        self.assertTrue({'gate', 'build', 'images', 'esgz', 'standalone', 'smoke'}.issubset(jobs['draft']['needs']))
        draft_runs = '\n'.join(step.get('run', '') for step in jobs['draft']['steps'])
        self.assertIn('cnb_formal_selector.py verify-frozen --repo .', draft_runs)
        self.assertIn('gh release create "$TAG"', draft_runs)
        self.assertIn('--draft', draft_runs)
        self.assertIn('hack/cnb-release/cnb-release.json', draft_runs)
        self.assertIn('hack/cnb-release/cnb-release.json.sha256', draft_runs)
        self.assertNotIn('--draft=false', draft_runs)

        go_job = jobs['go']
        self.assertEqual(go_job['environment'], 'release-go')
        self.assertIn('draft', go_job['needs'])
        go_runs = '\n'.join(step.get('run', '') for step in go_job['steps'])
        self.assertIn('--draft=false', go_runs)
        self.assertIn('trigger-downstream-releases.yml', go_runs)
        self.assertIn('release-publish.yml', go_runs)

        for job_name, job in jobs.items():
            if job_name == 'go':
                continue
            for step in job.get('steps', []):
                self.assertNotIn('--draft=false', step.get('run', ''))

    def test_release_publish_triggers_approval_environment_and_clean_cnb_outputs(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/release-publish.yml').read_text())
        events = workflow[True]
        self.assertEqual(events['release']['types'], ['published'])
        dispatch_inputs = events['workflow_dispatch']['inputs']
        self.assertTrue(dispatch_inputs['tag']['required'])
        self.assertTrue(dispatch_inputs['dry_run']['required'])
        self.assertNotIn('producer_ref_ap', dispatch_inputs)
        self.assertNotIn('acceptance_ref_ap', dispatch_inputs)

        jobs = workflow['jobs']
        self.assertNotIn('acceptance', jobs)
        self.assertNotIn('release-after-acceptance', jobs)
        self.assertTrue(
            {'cnb_manifest_sha256', 'cnb_expected_builder', 'cnb_expected_run'}
            <= set(jobs['prepare']['outputs'])
        )
        prepare_runs = '\n'.join(step.get('run', '') for step in jobs['prepare']['steps'])
        self.assertIn('cnb_formal_selector.py verify-frozen --repo .', prepare_runs)
        self.assertIn('cnb_formal_selector.py roi-inputs', prepare_runs)
        self.assertIn('release.py verify-images', prepare_runs)
        self.assertIn('release.py upgrade-versions', prepare_runs)

        self.assertEqual(jobs['publish']['environment'], 'release-publish')
        self.assertEqual(jobs['publish']['needs'], 'prepare')
        self.assertEqual(workflow['permissions']['actions'], 'read')
        self.assertEqual(jobs['publish']['permissions']['actions'], 'read')
        self.assertEqual(jobs['publish']['permissions']['contents'], 'write')
        self.assertEqual(set(jobs['roi']['needs']), {'prepare', 'publish'})

    def test_official_publication_target_guard_rejects_non_main_dispatch_and_overrides(self):
        jobs = yaml.safe_load((ROOT / '.github/workflows/release-publish.yml').read_text())['jobs']
        guard = next(
            step for step in jobs['prepare']['steps']
            if step.get('name') == 'Guard official publication targets'
        )['run']
        baseline = {
            'GITHUB_REPOSITORY': 'goodrain/rainbond',
            'GITHUB_REF': 'refs/heads/main',
            'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'SOURCE_BRANCH': 'main',
            'RAINBOND_REPO': 'goodrain/rainbond',
            'CONSOLE_REPO': 'goodrain/rainbond-console',
            'CHART_REPO': 'goodrain/rainbond-chart',
            'CHART_UPLOAD': 'true',
        }
        cases = [
            ({}, True),
            ({'GITHUB_EVENT_NAME': 'release', 'GITHUB_REF': 'refs/tags/v6.13.0-release'}, True),
            ({'GITHUB_REF': 'refs/heads/old-green'}, False),
            ({'RAINBOND_REPO': 'example/rainbond'}, False),
            ({'CONSOLE_REPO': 'example/rainbond-console'}, False),
            ({'CHART_REPO': 'example/rainbond-chart'}, False),
            ({'CHART_UPLOAD': 'false'}, False),
            ({'GITHUB_REPOSITORY': 'example/rainbond', 'CHART_REPO': 'example/rainbond-chart', 'CHART_UPLOAD': 'false'}, True),
        ]
        for overrides, should_pass in cases:
            with self.subTest(overrides=overrides):
                environment = {**os.environ, **baseline, **overrides}
                result = subprocess.run(['bash', '-e', '-c', guard], env=environment, capture_output=True)
                self.assertEqual(result.returncode == 0, should_pass)

    def test_downstream_esgz_and_smoke_workflows_do_not_require_legacy_producer_ref(self):
        for name in ('release-v6-esgz.yml', 'release-v6-smoke.yml'):
            wf = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
            for trigger in ('workflow_call', 'workflow_dispatch'):
                inputs = wf[True][trigger]['inputs']
                self.assertTrue(inputs['version']['required'], name)
                if 'producer_ref_ap' in inputs:
                    self.assertFalse(inputs['producer_ref_ap'].get('required', False), name)


if __name__ == '__main__':
    unittest.main()

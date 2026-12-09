"""Normal candidate preparation must self-verify before publishing PRs."""
from pathlib import Path
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# capability_id: rainbond.release.cnb-candidate-workflow
class CandidateWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.jobs = yaml.safe_load((ROOT / '.github/workflows/prepare-cnb-release.yml').read_text())['jobs']

    def test_restored_lock_is_checked_before_any_native_job(self):
        steps = self.jobs['lock']['steps']
        check = next(s for s in steps if 'release.py check-lock' in s.get('run', ''))
        self.assertIn('--release "$VERSION"', check['run'])
        self.assertIn('--lock hack/cnb-release/lock.json', check['run'])
        emit = next(s for s in steps if s.get('id') == 'payload')
        self.assertLess(steps.index(check), steps.index(emit))

    def test_online_assembly_uses_the_same_restored_lock(self):
        steps = self.jobs['assemble']['steps']
        assemble = next(s for s in steps if 'hosted.py assemble-online' in s.get('run', ''))
        self.assertIn('--lock "$RUNNER_TEMP/lock.json"', assemble['run'])

    def test_exact_candidate_self_check_precedes_any_ready_upload_or_pr(self):
        steps = self.jobs['finalize']['steps']
        check = next(s for s in steps if 'release.py verify' in s.get('run', ''))
        self.assertEqual(check['env']['VERSION'], '${{ inputs.version }}')
        self.assertEqual(check['env']['DELIVERY'], '${{ inputs.delivery }}')
        self.assertIn('--release "$VERSION"', check['run'])
        self.assertIn('--delivery "$DELIVERY"', check['run'])
        self.assertIn('--console ../console', check['run'])
        for step in steps:
            if step.get('uses', '').startswith(('actions/upload-artifact', 'peter-evans/create-pull-request')):
                self.assertLess(steps.index(check), steps.index(step))

    def test_ready_artifact_preserves_all_original_files_and_exports_typed_receipt(self):
        steps = self.jobs['finalize']['steps']
        ready = next(s for s in steps if s.get('id') == 'online-ready-artifact')
        self.assertEqual(set(ready['with']['path'].split()), {
            'rainbond/hack/cnb-release/cnb-release.json',
            'rainbond/hack/cnb-release/cnb-release.json.sha256', 'rainbond/hack/cnb-release/lock.json'})
        receipt = next(s for s in steps if 'candidate_receipt.py create' in s.get('run', ''))
        self.assertEqual(receipt['env']['READY_ARTIFACT_ID'], '${{ steps.online-ready-artifact.outputs.artifact-id }}')
        self.assertLess(steps.index(ready), steps.index(receipt))
        for step in steps:
            if step.get('uses', '').startswith('peter-evans/create-pull-request'):
                self.assertIs(step['with']['signoff'], True)

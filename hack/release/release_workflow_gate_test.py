"""Guard the promotion DAG and execute its source guard without cloud writes."""
from pathlib import Path
import os
import subprocess
import unittest
import yaml

ROOT=Path(__file__).resolve().parents[2]


# capability_id: rainbond.release.formal-workflow-order
class ReleaseWorkflowGateTests(unittest.TestCase):
    def test_candidate_requires_every_advertised_installation_and_immutable_entrypoint_bundle(self):
        jobs=yaml.safe_load((ROOT/'.github/workflows/release.yml').read_text())['jobs']
        self.assertTrue({'build','images','entrypoints','upgrade-acceptance','esgz','standalone','smoke'}.issubset(jobs['candidate']['needs']))
        self.assertNotIn('RELEASE_STANDALONE',jobs['standalone']['if'])
        self.assertEqual(jobs['build']['with']['platforms'],'linux/amd64,linux/arm64')
        for job in jobs.values():
            for step in job.get('steps',[]):
                command=step.get('run','')
                self.assertNotIn('--draft=false',command)
                self.assertNotIn('gh release create',command)

    def test_both_approval_environments_depend_on_real_acceptance(self):
        workflow=yaml.safe_load((ROOT/'.github/workflows/release-publish.yml').read_text());jobs=workflow['jobs']
        self.assertEqual(jobs['release-after-acceptance']['environment'],'release-go')
        self.assertEqual(jobs['release-after-acceptance']['needs'],'acceptance')
        self.assertIn('release-after-acceptance',jobs['prepare']['needs'])
        self.assertEqual(jobs['publish']['environment'],'release-publish')
        self.assertIn('acceptance',jobs['publish']['needs'])
        self.assertEqual(workflow['permissions']['actions'],'read')
        self.assertEqual(jobs['publish']['permissions']['actions'],'read')
        self.assertEqual(jobs['publish']['permissions']['contents'],'write')
        self.assertTrue(workflow[True]['workflow_dispatch']['inputs']['producer_ref_ap']['required'])
        self.assertTrue(workflow[True]['workflow_dispatch']['inputs']['acceptance_ref_ap']['required'])

    def test_official_main_dispatch_guard_rejects_fork_branch_and_tag(self):
        jobs=yaml.safe_load((ROOT/'.github/workflows/release-publish.yml').read_text())['jobs']
        guard=next(step for step in jobs['acceptance']['steps']if step.get('name')=='Require the official main dispatch')['run']
        baseline={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch','RAINBOND_REPO':'goodrain/rainbond','CONSOLE_REPO':'goodrain/rainbond-console','CHART_REPO':'goodrain/rainbond-chart','CHART_UPLOAD':'true'}
        for key,value in ((None,None),('GITHUB_REPOSITORY','example/rainbond'),('GITHUB_REF','refs/heads/old-green'),('GITHUB_EVENT_NAME','release')):
            environment={**os.environ,**baseline}
            if key:environment[key]=value
            result=subprocess.run(['bash','-e','-c',guard],env=environment,capture_output=True)
            self.assertEqual(result.returncode==0,key is None)


if __name__=='__main__':unittest.main()

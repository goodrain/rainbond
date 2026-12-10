"""Keep latest selection anonymous and immutable across both release approvals."""
from pathlib import Path
import unittest
import yaml

ROOT=Path(__file__).resolve().parents[2]
SECRETS=('DOMESTIC_DOCKER_USERNAME','DOMESTIC_DOCKER_PASSWORD')


# capability_id: rainbond.release.cnb-platform-image-workflow
class CnbImageReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load((ROOT/'.github/workflows/release-publish.yml').read_text())
        self.jobs=self.workflow['jobs']

    def test_only_approved_publication_sees_registry_writes(self):
        job=self.jobs['release-after-acceptance']
        self.assertEqual(job['environment'],'release-go')
        self.assertEqual(job['needs'],'acceptance')
        publisher=next(s for s in job['steps']if 'formal_release_publish.py publish' in s.get('run',''))
        for name in SECRETS:
            self.assertEqual(publisher['env'].get(name),'${{ secrets.'+name+' }}')
            self.assertNotIn(name,self.workflow.get('env',{}))
            for step in self.jobs['acceptance']['steps']:
                self.assertNotIn('${{ secrets.'+name+' }}',str(step))
        for unused in ('DOCKER_USERNAME','DOCKER_PASSWORD','CNB_REGISTRY_USERNAME','CNB_REGISTRY_PASSWORD'):
            self.assertNotIn(unused,publisher['env'])
        self.assertEqual(self.jobs['publish']['environment'],'release-publish')

    def test_post_approval_downloads_original_selection_before_reverification(self):
        steps=self.jobs['release-after-acceptance']['steps']
        download=next(s for s in steps if s.get('id')=='approved-cnb-selection')
        self.assertTrue(download['uses'].startswith('actions/download-artifact@'))
        self.assertEqual(download['with']['name'],'release-acceptance-${{ github.run_id }}.${{ github.run_attempt }}')
        restore=next(s for s in steps if s.get('name')=='Restore the original pre-approval CNB image selection')
        publish=next(s for s in steps if 'formal_release_publish.py publish' in s.get('run',''))
        self.assertLess(steps.index(download),steps.index(restore))
        self.assertLess(steps.index(restore),steps.index(publish))
        self.assertIn('cnb-image-selection.json',restore['run']);self.assertNotIn('*',restore['run'])
        self.assertEqual(self.workflow['env']['TAG'],'${{ github.event.release.tag_name || inputs.tag }}')
        self.assertNotIn('CNB_VERSION',str(self.workflow))
        for job in self.jobs.values():
            for step in job.get('steps',[]):
                self.assertNotIn('capabilities.py label',step.get('run',''))


    def test_second_approval_reads_same_selection_and_all_published_tags(self):
        steps=self.jobs['publish']['steps']
        selected=next(s for s in steps if s.get('id')=='final-cnb-selection')
        self.assertEqual(selected['with']['name'],'release-acceptance-${{ github.run_id }}.${{ github.run_attempt }}')
        check=next(s for s in steps if 'formal_release_publish.py verify' in s.get('run',''))
        self.assertLess(steps.index(selected),steps.index(check))
        self.assertIn('cnb-image-selection.json',check['run'])
        self.assertIn('--require-image-selection',check['run'])
        self.assertIn('--require-published-images',check['run'])
        for name in SECRETS:self.assertNotIn('${{ secrets.'+name+' }}',str(check))


if __name__=='__main__':unittest.main()

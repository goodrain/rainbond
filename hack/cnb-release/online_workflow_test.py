from pathlib import Path
import unittest,yaml
ROOT=Path(__file__).resolve().parents[2]
class EntryWorkflowTest(unittest.TestCase):
 def load(self,name):return yaml.safe_load((ROOT/'.github/workflows'/name).read_text())
 def test_online_assembly_does_not_depend_on_any_offline_package_success(self):
  w=self.load('prepare-cnb-release.yml');jobs=w['jobs']
  self.assertEqual(jobs['image-package']['if'],"inputs.delivery == 'offline'")
  online=next(s for s in jobs['assemble']['steps']if 'assemble-online' in s.get('run',''))
  self.assertEqual(online['if'],"inputs.delivery == 'online'")
  self.assertIn("inputs.delivery == 'online' || needs.image-package.result == 'success'",jobs['assemble']['if'])
  for arch in ('amd64','arm64'):
   self.assertEqual(jobs['dependencies-'+arch]['with']['delivery'],'${{ inputs.delivery }}')
   self.assertIn('assemble',jobs['smoke-'+arch]['needs'])
 # capability_id: rainbond.release.cnb-online-sdk-packages
 def test_online_sdk_job_uses_the_same_leased_dependency_archive_transaction(self):
  steps=self.load('cnb-package.yml')['jobs']['package']['steps']
  self.assertFalse(any('hosted.py resources' in step.get('run','')for step in steps))
  relay=next(step for step in steps if "'hack/cnb-release/relay.py', 'package'" in step.get('with',{}).get('script',''))
  self.assertEqual(relay['env']['KIND'],"${{ inputs.kind }}")
  self.assertNotIn('if',relay)
  self.assertIn('--artifact-upload-action',relay['with']['script'])
  self.assertEqual(relay['uses'],'actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea9')
if __name__=='__main__':unittest.main()

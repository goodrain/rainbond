from pathlib import Path
import unittest,yaml
ROOT=Path(__file__).resolve().parents[2]
class EntryWorkflowTest(unittest.TestCase):
 def load(self,name):return yaml.safe_load((ROOT/'.github/workflows'/name).read_text())
 def test_release_prepares_new_snapshot_before_exact_source_gate_without_changing_publication_approvals(self):
  w=self.load('release.yml');jobs=w['jobs']
  self.assertEqual(jobs['prepare']['uses'],'./.github/workflows/prepare-cnb-release.yml')
  self.assertFalse(jobs['prepare']['with']['refresh']);self.assertEqual(jobs['prepare']['with']['delivery'],'online')
  self.assertEqual(set(jobs['gate']['needs']),{'cnb-state','prepare'})
  gate='\n'.join(s.get('run','')for s in jobs['gate']['steps'])
  self.assertIn('normal PR review and merge',gate);self.assertIn('release_entry.py gate',gate)
  self.assertIn('--delivery online',gate);self.assertEqual(jobs['go']['environment'],'release-go')
  self.assertIn('Mains unchanged since the gate',[s.get('name')for s in jobs['go']['steps']])
  self.assertIn('release-publish.yml','\n'.join(s.get('run','')for s in jobs['go']['steps']))
 def test_online_assembly_does_not_depend_on_any_offline_package_success(self):
  w=self.load('prepare-cnb-release.yml');jobs=w['jobs']
  self.assertEqual(jobs['image-package']['if'],"inputs.delivery == 'offline'")
  online=next(s for s in jobs['assemble']['steps']if 'assemble-online' in s.get('run',''))
  self.assertEqual(online['if'],"inputs.delivery == 'online'")
  self.assertIn("inputs.delivery == 'online' || needs.image-package.result == 'success'",jobs['assemble']['if'])
  for arch in ('amd64','arm64'):
   self.assertEqual(jobs['dependencies-'+arch]['with']['delivery'],'${{ inputs.delivery }}')
   self.assertIn('assemble',jobs['smoke-'+arch]['needs'])
 def test_online_resource_job_uses_the_same_leased_relay_with_raw_only_kind(self):
  steps=self.load('cnb-package.yml')['jobs']['package']['steps']
  self.assertFalse(any('hosted.py resources' in step.get('run','')for step in steps))
  relay=next(step for step in steps if "'hack/cnb-release/relay.py', 'package'" in step.get('with',{}).get('script',''))
  self.assertEqual(relay['env']['KIND'],"${{ inputs.delivery == 'online' && 'resources' || inputs.kind }}")
  self.assertNotIn('if',relay)
  self.assertIn('--artifact-upload-action',relay['with']['script'])
  self.assertEqual(relay['uses'],'actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea9')
if __name__=='__main__':unittest.main()

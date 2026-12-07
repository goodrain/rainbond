"""Native acceptance ordering uses injected container I/O; no SDK is run here."""
import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import runtime_matrix as matrix

class RuntimeMatrixTests(unittest.TestCase):
 def test_all_versions_includes_unchanged_selectable_sdks_and_rejects_missing_native_sdk(self):
  lock,manifest=self.fixture();row={'version':'22.23.5','arch':'amd64','checksum':'sha256:'+'e'*64}
  lock['runtime_inputs']['roles']['node-engine']['amd64']['sdk_inputs'].append(row)
  manifest['languages']['nodejs'].append({'version':'22.23.5','default':False})
  with tempfile.TemporaryDirectory()as folder:
   root=Path(folder);p=root/'runtime-vendor/node-port3/runtime-profile.json';p.parent.mkdir(parents=True);p.write_text(json.dumps({'sdks':{'amd64/22.23.5':{'archive_sha256':'e'*64}}}))
   with patch.object(matrix,'HERE',root):
    self.assertNotIn(('22.23.5','npm'),matrix.matrix_inputs(lock,manifest,'amd64'))
    self.assertIn(('22.23.5','npm'),matrix.matrix_inputs(lock,manifest,'amd64',all_versions=True))
  lock['runtime_inputs']['roles']['node-engine']['amd64']['sdk_inputs'].remove(row)
  with self.assertRaisesRegex(ValueError,'selectable Node'):matrix.matrix_inputs(lock,manifest,'amd64',all_versions=True)
 def fixture(self):
  lock={'pnpm':{'version':'10.34.10'},'runtime_inputs':{'roles':{'node-engine':{'amd64':{'sdk_inputs':[{'version':'24.24.0','arch':'amd64','checksum':'sha256:'+'a'*64,'uri':'https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.xz'}]}}}}}
  manifest={'images':{'builder':'docker.io/example/builder:test@sha256:'+'b'*64,'run':'docker.io/example/run:test@sha256:'+'c'*64},'dependency_mirror':'https://public.example/cnb/dependencies','languages':{'nodejs':[{'version':'24.24.0','default':True}]}}
  return lock,manifest
 def test_matrix_covers_current_default_and_new_metadata_versions_without_downgrading(self):
  lock,manifest=self.fixture();pairs=matrix.matrix_inputs(lock,manifest,'amd64');self.assertEqual(set(pairs),{('24.24.0','npm'),('24.24.0','pnpm')})
  changed=copy.deepcopy(lock);changed['runtime_inputs']['roles']['node-engine']['amd64']['sdk_inputs'].append({'version':'26.15.0','arch':'amd64','checksum':'sha256:'+'d'*64,'uri':'https://nodejs.org/dist/v26.15.0/node-v26.15.0-linux-x64.tar.xz'})
  self.assertIn(('26.15.0','pnpm'),matrix.matrix_inputs(changed,manifest,'amd64'));self.assertEqual(matrix.matrix_inputs({},manifest,'amd64'),[])
 def test_scan_precedes_runtime_and_cold_warm_both_bind_actual_config(self):
  lock,manifest=self.fixture();events=[]
  with tempfile.TemporaryDirectory() as folder:
   root=Path(folder);profiles={k:root/(k+'.json') for k in ('node','pnpm')}
   for path in profiles.values():path.write_text('{}')
   def execute(argv):
    if argv[:2]==['pack','build']:events.append('warm-build' if '--clear-cache'not in argv else 'cold-build');return 'Reusing cached layer /layers/paketo-buildpacks_node-engine/node'
    if argv[:3]==['docker','image','inspect']:return json.dumps([{'Id':'sha256:'+'f'*64,'Os':'linux','Architecture':'amd64'}])
    if argv[:2]==['docker','run']:events.append('runtime');self.assertEqual(events[-2],'scan');return json.dumps({'node':'24.24.0','npm':'11.21.3','pnpm':'10.34.10','inventory_verified':True})
    return ''
   def scan(*args):events.append('scan')
   with patch.object(matrix,'profiles',return_value=profiles):result=matrix.accept(lock,manifest,'amd64','pinned-scanner',root/'accept',execute,scan)
   self.assertEqual(len(result['cases']),4);self.assertEqual(events.count('cold-build'),2);self.assertEqual(events.count('warm-build'),2);self.assertTrue(all(row['config_digest']=='sha256:'+'f'*64 for row in result['cases']))
 def test_scan_failure_never_executes_the_new_runtime(self):
  lock,manifest=self.fixture();calls=[]
  with tempfile.TemporaryDirectory() as folder:
   root=Path(folder)
   def execute(argv):
    calls.append(argv)
    if argv[:3]==['docker','image','inspect']:return json.dumps([{'Id':'sha256:'+'f'*64,'Os':'linux','Architecture':'amd64'}])
    return ''
   with patch.object(matrix,'profiles',return_value={'node':root/'node','pnpm':root/'pnpm'}),self.assertRaises(ValueError):matrix.accept(lock,manifest,'amd64','scanner',root/'output',execute,lambda *a:(_ for _ in ()).throw(ValueError('fixture blocking scan')))
   self.assertFalse(any(c[:2]==['docker','run'] for c in calls))
 def test_static_profile_copy_never_starts_a_container_and_always_removes_it(self):
  lock,manifest=self.fixture();lock['runtime_inputs']['roles']['node-engine']['amd64']['version']='8.13.1';manifest['buildpacks']=[{'id':'goodrain/pnpm-install','version':'2.3.3-rainbond.fixture','arch':'amd64'}];calls=[]
  with tempfile.TemporaryDirectory() as folder:
   root=Path(folder)
   def execute(args):
    calls.append(args)
    if args[:2]==['docker','create']:return 'f'*64
    if args[:2]==['docker','cp']:Path(args[-1]).write_text('{"fixture":true}')
    return ''
   result=matrix.profiles(lock,manifest,'amd64',root,execute)
   self.assertEqual(set(result),{'node','pnpm'});self.assertFalse(any(c[:2]==['docker','run'] for c in calls));self.assertEqual(calls[-1],['docker','rm','-f','f'*64])
if __name__=='__main__':unittest.main()

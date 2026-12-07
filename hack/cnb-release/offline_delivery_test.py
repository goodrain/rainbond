import copy,hashlib,io,json,os,subprocess,tarfile,tempfile,unittest
from pathlib import Path
import offline_set
import offline_delivery as module
from offline_set_test import fixture,write


class DeliveryTests(unittest.TestCase):
 def fixture(self,root):
  data={};pub=None;cnb=None;platform=None
  for arch in offline_set.legacy.ARCHES:
   part=root/arch;part.mkdir();values=fixture(part,arch)
   result=offline_set.prepare(*values[:4],'d'*40,part/'work',source_proofs=values[4],original_sdk_plan=json.loads(Path(values[4][0]['path']).read_bytes())['sdk_plan'])
   data[arch]={'path':str(part/'work/bootstrap-proof.json'),'sha256':offline_set.sha(part/'work/bootstrap-proof.json')}
   if pub is None:pub,cnb=values[0],values[1];platform=values[4][1]
  return pub,cnb,platform,data

 def test_document_binds_real_bootstrap_bytes_but_never_claims_native_acceptance(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);values=self.fixture(root);raw=module.document(*values);value=json.loads(raw)
   self.assertEqual(set(value),{'schema_version','kind','test_only','snapshot','platform_tag','cnb_manifest_sha256','platform_provenance_sha256','artifacts'})
   self.assertEqual(set(value['artifacts']['bootstraps']),{'amd64','arm64'})
   self.assertNotIn('ready',value);self.assertNotIn('native_verified',value)
   self.assertEqual(value['artifacts']['platform_images']['name'],'rainbond-platform-images-all.tar.zst')

 def test_old_source_wrong_arch_or_tampered_bootstrap_proof_rejected(self):
  for kind in('arch','cnb','hash'):
   with self.subTest(kind=kind),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
    root=Path(temporary);values=list(self.fixture(root));item=values[3]['arm64'];proof=json.loads(Path(item['path']).read_bytes())
    if kind=='arch':proof['architecture']='amd64'
    if kind=='cnb':proof['cnb_manifest_sha256']='0'*64
    if kind=='hash':item['sha256']='0'*64
    else:values[3]['arm64']=write(root,'changed-proof.json',proof)
    with self.assertRaises(ValueError):module.document(*values)

 def test_exact_bootstrap_extract_is_link_free_and_contains_no_sdk_bytes(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);values=self.fixture(root);raw=module.document(*values);value=json.loads(raw)
   proof=json.loads(Path(values[3]['amd64']['path']).read_bytes());source=root/'amd64/work'/proof['bootstrap']['name']
   folder=module.extract_bootstrap(source,value,'amd64',root/'consumer')
   self.assertTrue((folder/'download-assets.sh').is_file());self.assertFalse((folder/'offline-packages/cnb-images-all.tar.gz').exists())
   self.assertEqual((folder/'offline-packages/cnb-release.json').read_bytes(),Path(values[1]['path']).read_bytes())
   with self.assertRaises(ValueError):module.extract_bootstrap(source,value,'arm64',root/'wrong')

 def test_download_script_has_fixed_hashes_and_only_invokes_native_gate_after_all_files(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);values=self.fixture(root);proof=json.loads(Path(values[3]['amd64']['path']).read_bytes())
   script=root/'amd64/work'/('dev-cnb-6d76cd1fd77dcac7-4712.1-amd64')/'download-assets.sh'
   done=subprocess.run(['sh','-n',str(script)],capture_output=True);self.assertEqual(done.returncode,0,done.stderr)
   text=script.read_text();self.assertGreater(text.index('./verify-cnb --bundle'),text.rindex('curl --fail'))
   self.assertIn('sha256sum -c SHA256SUMS',text)
   for row in proof['remote_assets']:self.assertIn(row['url'],text);self.assertIn(row['sha256'],text)

 def test_transfer_estimate_is_honest_about_single_rate_and_optimistic_parallelism(self):
  value=module.transfer_estimate(1024**3,40*1024,workers=4,job_seconds=21600,overhead_seconds=900)
  self.assertFalse(value['fits_observed_single_channel']);self.assertTrue(value['fits_optimistic_independent_channels'])
  self.assertEqual(value['assumption'],'parallel throughput is unproven; use actual aggregate measurements before launch')

if __name__=='__main__':unittest.main()

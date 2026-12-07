import copy,hashlib,importlib.util,json,os,tarfile,tempfile,unittest
from pathlib import Path
import offline_set as module

import offline_test_fixtures as old


def write(root,name,value):
 p=root/name;p.parent.mkdir(parents=True,exist_ok=True)
 raw=module.canonical(value)+b'\n';p.write_bytes(raw);return {'path':str(p),'sha256':module.checksum(raw)}


def fixture(root,arch='amd64'):
 published,cnb=old.contract();public='https://buildpack.rainbond.com/cnb/releases/'+cnb['snapshot']+'/packages/'
 for i,p in enumerate(cnb['packages']):p.update(size=100+i,url=public+p['sha256']+'/'+p['name'])
 cnb_item=write(root,'cnb.json',cnb);published['cnb_manifest_sha256']=cnb_item['sha256']
 published['baseline_images']={str(i):{'image':'docker.io/rainbond/base'+str(i)+':fixed@sha256:'+'4'*64,'children':{a:'docker.io/rainbond/base'+str(i)+':fixed-'+a+'@sha256:'+'5'*64 for a in module.legacy.ARCHES}}for i in range(11)}
 pub_item=write(root,'published.json',published);locals=[]
 for name in('roi','verify-cnb','render-check','test-install.sh','cluster.yaml.example','README-test.txt','offline-packages/rainbond.tgz'):
  body=b'public small fixture'
  if name in('roi','verify-cnb','render-check'):
   header=bytearray(64);header[:6]=b'\x7fELF\x02\x01';header[18:20]={'amd64':62,'arm64':183}[arch].to_bytes(2,'little');body=bytes(header)
  if name=='cluster.yaml.example':body=b'arch: ${BUNDLE_ARCHITECTURE}\nversion: ${CNB_DESCRIPTOR_RELEASE}\n'
  path=root/'local'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(body)
  locals.append({'name':name,'path':str(path),'sha256':module.checksum(body)})
 sdk_names=['install.sh','rke2.linux-'+arch+'.tar.gz','rke2-images.linux-'+arch+'.tar.zst','rke2-images-calico.linux-'+arch+'.tar.zst','sha256sum-'+arch+'.txt']
 sdk_assets=[{'name':'offline-packages/'+n,'url':'https://buildpack.rainbond.com/existing/'+n,'sha256':'6'*64,'bytes':123,'upstream_uri':'https://github.com/rancher/rke2/releases/download/fixed/'+n}for n in sdk_names]
 verifier=next(v['sha256']for v in locals if v['name']=='verify-cnb')
 sdk_proof={'schema_version':1,'kind':'native-roi-sdk-source','architecture':arch,'roi_source_commit':'d'*40,'native_verifier_sha256':verifier,
  'cnb_manifest_sha256':cnb_item['sha256'],'platform_provenance_sha256':pub_item['sha256'],
  'sdk_plan':[{'Name':n,'URLs':['https://github.com/rancher/rke2/releases/download/fixed/'+n],'Required':True,'SHA256':'6'*64}for n in sdk_names],
  'assets':sdk_assets}
 sdk_item=write(root,'sdk-proof.json',sdk_proof)
 platform_asset={'name':'rainbond-platform-images-all.tar.zst','url':public+'7'*64+'/rainbond-platform-images-all.tar.zst','sha256':'7'*64,'bytes':321}
 platform_proof={'schema_version':1,'kind':'platform-oci-source','architecture':'all','cnb_manifest_sha256':cnb_item['sha256'],
  'platform_provenance_sha256':pub_item['sha256'],'full_original_indexes':True,'image_count':19,
  'images':{**published['images'],**published['baseline_images']},'legacy_oci_verifier_sha256':module.LEGACY_SHA,'artifact':platform_asset}
 platform_item=write(root,'platform-proof.json',platform_proof)
 remote=[{**{k:v for k,v in a.items()if k!='upstream_uri'},'source_proof_sha256':sdk_item['sha256']}for a in sdk_assets]
 for p in module.legacy.selected_cnb_packages(cnb,arch):remote.append({'name':'offline-packages/'+p['name'],'url':p['url'],'sha256':p['sha256'],'bytes':p['size'],'source_proof_sha256':cnb_item['sha256']})
 remote.append({**platform_asset,'name':'offline-packages/rainbond-images-'+arch+'.tar.zst','source_proof_sha256':platform_item['sha256']})
 remote_item=write(root,'remote.json',{'architecture':arch,'assets':remote})
 return pub_item,cnb_item,remote_item,locals,[sdk_item,platform_item]


class OfflineSetTests(unittest.TestCase):
 def prepare(self,root,values,**kw):return module.prepare(*values[:4],'d'*40,root/'work',source_proofs=values[4],original_sdk_plan=json.loads(Path(values[4][0]['path']).read_bytes())['sdk_plan'],**kw)

 def test_bootstrap_keeps_original_descriptor_and_only_references_big_cnb_assets(self):
  for arch in module.legacy.ARCHES:
   with self.subTest(arch=arch),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
    root=Path(temporary);values=fixture(root,arch);original=Path(values[1]['path']).read_bytes();result=self.prepare(root,values)
    self.assertEqual(result['sdk_bytes_reuploaded'],0);self.assertTrue(result['requires_postupload_native_acceptance']);self.assertFalse(result['ready'])
    with tarfile.open(root/'work'/result['bootstrap']['name'])as tar:
     names=tar.getnames();self.assertFalse(any('cnb-dependencies-'in n or 'cnb-images-all' in n for n in names))
     cnb=next(n for n in names if n.endswith('/offline-packages/cnb-release.json'));self.assertEqual(tar.extractfile(cnb).read(),original)
     self.assertTrue(any(n.endswith('/download-assets.sh')for n in names))
     self.assertFalse(any(m.issym()or m.islnk()for m in tar.getmembers()))
    self.assertEqual(Path(values[1]['path']).read_bytes(),original)

 def test_extra_or_generated_reserved_names_cannot_enter_bootstrap(self):
  for target in('private-tos.config','SHA256SUMS','test-bundle.json','offline-packages/cnb-release.json','offline-packages/extra.log'):
   with self.subTest(target=target),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
    root=Path(temporary);values=fixture(root);path=root/'unexpected';path.write_bytes(b'public canary')
    values[3].append({'name':target,'path':str(path),'sha256':module.sha(path)})
    with self.assertRaises(ValueError):self.prepare(root,values)
    self.assertFalse((root/'work').exists())

 def test_source_proof_hash_arch_body_or_missing_sdk_entry_fails_closed(self):
  for mode in('hash','arch','body','missing','platform'):
   with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
    root=Path(temporary);values=fixture(root);item=values[4][0];sdk=json.loads(Path(item['path']).read_bytes())
    if mode=='hash':item['sha256']='0'*64
    elif mode=='platform':
     pitem=values[4][1];proof=json.loads(Path(pitem['path']).read_bytes());proof['image_count']=18;values[4][1]=write(root,'platform-proof.json',proof)
    else:
     if mode=='arch':sdk['architecture']='arm64'
     if mode=='body':sdk['assets'][0]['sha256']='0'*64
     if mode=='missing':sdk['sdk_plan'].append({'Name':'required-missing.tar.gz','URLs':['https://example.org/required-missing.tar.gz'],'Required':True,'SHA256':'8'*64})
     values[4][0]=write(root,'sdk-proof.json',sdk)
    with self.assertRaises(ValueError):self.prepare(root,values)
    self.assertFalse((root/'work').exists())

 def test_sdk_proof_cannot_change_the_original_checker_plan_body(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);values=fixture(root);proof=json.loads(Path(values[4][0]['path']).read_bytes());actual=copy.deepcopy(proof['sdk_plan'])
   proof['sdk_plan'][0]['Size']=999
   values[4][0]=write(root,'sdk-proof.json',proof)
   with self.assertRaises(ValueError):module.prepare(*values[:4],'d'*40,root/'work',source_proofs=values[4],original_sdk_plan=actual)
   self.assertFalse((root/'work').exists())

 def test_wrong_descriptor_package_or_other_native_package_is_not_substituted(self):
  for mode in('sha','uri','opposite'):
   with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
    root=Path(temporary);values=list(fixture(root));remote=json.loads(Path(values[2]['path']).read_bytes());row=next(a for a in remote['assets']if'cnb-dependencies-amd64'in a['name'])
    if mode=='sha':row['sha256']='0'*64
    if mode=='uri':row['url']='https://example.org/changed.tar.gz'
    if mode=='opposite':row['name']=row['name'].replace('amd64','arm64')
    values[2]=write(root,'remote.json',remote)
    with self.assertRaises(ValueError):self.prepare(root,values)

 def test_budget_never_counts_sdk_or_giant_outer_copy(self):
  plan=module.disk_plan(100,200,10,1024,reserve_bytes=100)
  self.assertTrue(plan['fits']);self.assertEqual(plan['required_free_bytes'],620)
  self.assertEqual(plan['sdk_staging_bytes'],0);self.assertEqual(plan['outer_archive_bytes'],0)
  self.assertFalse(module.disk_plan(100,200,10,619,reserve_bytes=100)['fits'])

if __name__=='__main__':unittest.main()

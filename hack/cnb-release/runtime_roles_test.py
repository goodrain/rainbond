"""Fixture OCI metadata/content cases; no fixture is represented as native evidence."""
import copy,hashlib,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import noble_repair
import runtime_generation as generation
import runtime_roles as roles
import runtime_vendor

class RuntimeRoleTests(unittest.TestCase):
 def test_new_tag_in_the_same_official_parent_repository_reaches_content_verification(self):
  for role,original in runtime_vendor.load_contract()['node_roles'].items():
   image=original.split('@',1)[0].rsplit(':',1)[0]+':99.0.0@sha256:'+'e'*64
   with self.subTest(role=role),tempfile.TemporaryDirectory() as folder:
    value=roles.capture({role:{'image':image}},Path(folder),reader=self.fixture)
    self.assertEqual(value['roles'][role]['amd64']['image'],image)
    roles.validate(value,{role:{'image':image}})
 def test_another_official_repository_or_a_role_suffix_is_rejected(self):
  for repository in ('docker.io/paketobuildpacks/node-engine-other','docker.io/other/node-engine','docker.io/paketobuildpacks/java'):
   image=repository+':8.13.0@sha256:'+'e'*64
   with self.subTest(repository=repository),tempfile.TemporaryDirectory() as folder,self.assertRaises(ValueError):
    roles.capture({'node-engine':{'image':image}},Path(folder),reader=self.fixture)
 def fixture(self,image,arch,work):
  recipe=noble_repair.load_recipe();original=next(r for r in recipe['roles'] if r['role']=='buildpack-node-engine' and r['architecture']==arch)
  target=next(t for t in recipe['targets'] if t['role']==original['role'] and t['architecture']==arch)
  template='node-'+target['buildpack_version'];item=generation.templates()['sources'][template];proof={'kind':'node','template':template,'code_sha256':hashlib.sha256(generation.canonical(item['files'])).hexdigest(),'source_templates_sha256':generation.TEMPLATE_SHA,'metadata_sha256':'a'*64,'buildpack_version':None}
  return {'image':image,'architecture':arch,'child':image,'config_sha256':'b'*64,'catalog':{'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0/bin/run':{'type':'file','sha256':target['sha256']},'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0/buildpack.toml':{'type':'file','sha256':'a'*64},'unrelated':{'type':'file','sha256':'c'*64}},'prefix':'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0','version':'8.13.0','metadata_sha256':'a'*64,'metadata_text':item['metadata'],'source_commit':target['source_commit'],'source_archive_sha256':'d'*64,'source_proof':proof,'node_sha256':target['sha256'],'original_build_settings':target['original_build_settings'],'non_ar_modules_sha256':target['expected_non_ar_modules_sha256'],'layers':{target['buildpack_id']:{target['buildpack_version']:{'api':target['api'],'targets':target['targets'],'layerDiffID':target['original_layer_diff_id'],'descriptor':target['original_layer_descriptor']}}}}
 def test_changed_parent_digest_is_admitted_by_actual_unchanged_content_and_known_source(self):
  base=runtime_vendor.load_contract()['node_roles']['node-engine'];image=base.split('@')[0]+'@sha256:'+'e'*64
  with tempfile.TemporaryDirectory() as folder:
   value=roles.capture({'node-engine':{'image':image}},Path(folder),reader=self.fixture)
   self.assertEqual(set(value['roles']),{'node-engine'});self.assertEqual(value['roles']['node-engine']['amd64']['image'],image)
   roles.validate(value,{'node-engine':{'image':image}})
   recipe=roles.materialize(value,{'node-engine':{'image':image}},'amd64',Path(folder)/'native',reader=self.fixture)
   row=next(r for r in recipe['roles'] if r['role']=='buildpack-node-engine' and r['architecture']=='amd64');self.assertEqual(row['image'],image)
   target=next(t for t in recipe['targets'] if t['role']==row['role'] and t['architecture']=='amd64');self.assertIn('runtime_source',target)
 def test_changed_unknown_source_path_or_other_code_blocks_before_plan_acceptance(self):
  base=runtime_vendor.load_contract()['node_roles']['node-engine'];image=base.split('@')[0]+'@sha256:'+'e'*64
  for mode in ('path','source','other'):
   def reader(ref,arch,work):
    value=self.fixture(ref,arch,work)
    if ref==image:
     if mode=='path':value['catalog']['unknown/code']={'type':'file','sha256':'f'*64}
     elif mode=='source':value['source_proof']['code_sha256']='f'*64
     else:value['catalog']['unrelated']['sha256']='f'*64
    return value
   with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder,self.assertRaises(ValueError):roles.capture({'node-engine':{'image':image}},Path(folder),reader=reader)
 def test_plan_tampering_and_nonofficial_role_image_require_review(self):
  base=runtime_vendor.load_contract()['node_roles']['node-engine']
  with tempfile.TemporaryDirectory() as folder:
   value=roles.capture({'node-engine':{'image':base}},Path(folder),reader=self.fixture);value['roles']['node-engine']['amd64']['source_proof']['code_sha256']='f'*64
   with self.assertRaises(ValueError):roles.validate(value,{'node-engine':{'image':base}})
   with self.assertRaises(ValueError):roles.capture({'node-engine':{'image':'docker.io/unreviewed/node@sha256:'+'a'*64}},Path(folder),reader=self.fixture)
 def test_normal_selection_uses_measured_plan_and_preserves_exact_source_gate(self):
  import noble_selection,release
  base=runtime_vendor.load_contract()['node_roles']['node-engine'];image=base.split('@')[0]+'@sha256:'+'e'*64;packs={'node-engine':{'image':image}}
  with tempfile.TemporaryDirectory() as folder:
   plan=roles.capture(packs,Path(folder),reader=self.fixture)
   reference=generation.templates()['sources']['pnpm-2.3.3'];plan['pnpm_source']={'kind':'pnpm','template':'pnpm-2.3.3','code_sha256':hashlib.sha256(generation.canonical(reference['files'])).hexdigest(),'source_templates_sha256':generation.TEMPLATE_SHA,'source_commit':'a'*40}
   pnpm={'version':'10.34.10','uri':'https://registry.npmjs.org/pnpm/-/pnpm-10.34.10.tgz','checksum':'sha512:'+'b'*128};sources={'pnpm-install':{'repository':'goodrain/pnpm-install','commit':'a'*40}}
   runtime_vendor.validate_selection(packs,pnpm,sources,plan)
   selection=release.resolve_noble_repair(packs,plan);self.assertEqual(selection['upstream_images']['node-engine'],image);self.assertEqual(selection['selection_kind'],'controlled-runtime-data')
   bad=copy.deepcopy(plan);bad['pnpm_source']['code_sha256']='f'*64
   with self.assertRaises(ValueError):runtime_vendor.validate_selection(packs,pnpm,sources,bad)
   # No plan still takes the original exact-input rejection path, not an unsafe fallback.
   with self.assertRaises(ValueError):runtime_vendor.validate_selection(packs,pnpm,sources)
if __name__=='__main__':unittest.main()

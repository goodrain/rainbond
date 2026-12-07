"""One compilation binds all identical source+metadata targets before packaging."""
import copy,gzip,hashlib,io,json,tempfile,tarfile,tomllib,unittest
from pathlib import Path
import noble_repair,noble_selection,release,runtime_generation as generation,runtime_vendor
import runtime_generation_test as fixtures

class SharedRuntimeTargetTests(unittest.TestCase):
 def test_shared_java_node_target_receives_generated_assets_for_each_role(self):
  fixture=fixtures.RuntimeGenerationTests();fixture.setUp();self.addCleanup(fixture.tmp.cleanup)
  source=fixture.root/'node-8.13.0';amd,amd_body=fixture.node_fixture('amd64');arm,arm_body=fixture.node_fixture('arm64');metadata=tomllib.loads((source/'buildpack.toml').read_text());metadata['metadata']['dependencies']=[amd,arm];(source/'buildpack.toml').write_text(release.toml_text(metadata));proof=generation.attest_source(source,'node')
  base=copy.deepcopy(next(t for t in noble_repair.load_recipe()['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['buildpack_version']=='8.13.0' and t['architecture']=='amd64'));image=copy.deepcopy(metadata);image['buildpack']['version']='8.13.0';raw_meta=release.toml_text(image).encode();base.update(runtime_source=proof,runtime_metadata_text=raw_meta.decode(),runtime_original_metadata_sha256=hashlib.sha256(raw_meta).hexdigest())
  first=copy.deepcopy(base);first['role']='buildpack-java';second=copy.deepcopy(base);second['role']='buildpack-node-engine';other=copy.deepcopy(base);other['runtime_original_metadata_sha256']='e'*64;other['role']='different-metadata'
  output=fixture.root/'compiled';output.mkdir();runtime_vendor.stage_node_current([second],source,output,'amd64',fixture.root/'sdk-cache',lambda uri,path:Path(path).write_bytes(arm_body if 'arm64' in uri else amd_body))
  noble_selection.bind_generated([second],[first,second,other]);self.assertEqual(first['runtime_generated'],second['runtime_generated']);self.assertNotIn('runtime_generated',other)
  old=b'old fixture binary';new=fixture.root/'run';new.write_bytes(b'rebuilt fixture binary');prefix=base['image_path'].lstrip('/').rsplit('/bin/',1)[0]
  for target in (first,second):
   target['sha256']=hashlib.sha256(old).hexdigest();buf=io.BytesIO()
   with tarfile.open(fileobj=buf,mode='w') as tf:
    for name,body in [('/'+base['image_path'].lstrip('/'),old),('/'+prefix+'/buildpack.toml',raw_meta)]:
     member=tarfile.TarInfo(name);member.size=len(body);member.mode=0o755 if name.endswith('/run') else 0o644;tf.addfile(member,io.BytesIO(body))
   original=fixture.root/(target['role']+'-original.tgz');original.write_bytes(gzip.compress(buf.getvalue(),mtime=0));destination=fixture.root/(target['role']+'-new.tgz');files={base['image_path'].lstrip('/'):str(new),**runtime_vendor.node_package_files([target],output)}
   runtime_vendor.replace_layer(original,[target],files,destination)
   with tarfile.open(destination) as tf:
    profile=json.loads(tf.extractfile('/'+prefix+'/npm-security/runtime-profile.json').read());self.assertEqual(set(profile['sdks']),{'amd64/24.24.0','arm64/24.24.0'})
    self.assertEqual(tf.extractfile('/'+prefix+'/npm-security/payload.tgz').read(),(output/'runtime-assets/payload.tgz').read_bytes())

if __name__=='__main__':unittest.main()

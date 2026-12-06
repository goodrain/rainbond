"""Controlled data updates; synthetic SDK/registry I/O is labelled as fixtures."""
import copy,gzip,hashlib,io,json,os,tarfile,tempfile,tomllib,unittest
from pathlib import Path
from unittest.mock import patch
import runtime_generation as generation
import runtime_vendor
import release

HERE=Path(__file__).resolve().parent

def archive(files,root='package'):
 out=io.BytesIO()
 with tarfile.open(fileobj=out,mode='w') as tf:
  for name,body in sorted(files.items()):
   m=tarfile.TarInfo(root+'/'+name);m.size=len(body);m.mode=0o755 if name=='bin/node' else 0o644;tf.addfile(m,io.BytesIO(body))
 return gzip.compress(out.getvalue(),mtime=0)

class RuntimeGenerationTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve()
  with tarfile.open(HERE/'runtime-source-fixtures.tar.gz') as tf:tf.extractall(self.root,filter='data')
 def test_metadata_only_node_source_changes_use_full_known_code_fingerprint(self):
  source=self.root/'node-8.13.0';before=tomllib.loads((source/'buildpack.toml').read_text())
  item=generation.attest_source(source,'node');self.assertEqual(item['template'],'node-8.13.0')
  before['buildpack']['version']='8.13.1';(source/'buildpack.toml').write_text(release.toml_text(before))
  self.assertEqual(generation.attest_source(source,'node')['code_sha256'],item['code_sha256'])
  (source/'unreviewed.go').write_text('package nodeengine')
  with self.assertRaisesRegex(ValueError,'source.*review'):generation.attest_source(source,'node')
 def test_known_go_code_changes_and_metadata_api_changes_require_review(self):
  source=self.root/'node-8.13.0';old=(source/'build.go').read_bytes();(source/'build.go').write_bytes(old+b'\n// new code\n')
  with self.assertRaises(ValueError):generation.attest_source(source,'node')
  (source/'build.go').write_bytes(old);d=tomllib.loads((source/'buildpack.toml').read_text());d['api']='99.0';(source/'buildpack.toml').write_text(release.toml_text(d))
  with self.assertRaises(ValueError):generation.attest_source(source,'node')
 def node_fixture(self,arch='amd64'):
  elf=bytearray(128);elf[:6]=b'\x7fELF\x02\x01';elf[18:20]=(62 if arch=='amd64' else 183).to_bytes(2,'little');body=archive({'bin/node':elf},root='node-v24.24.0-linux-'+('x64' if arch=='amd64' else 'arm64'))
  row=copy.deepcopy(next(x for x in tomllib.loads((self.root/'node-8.13.0/buildpack.toml').read_text())['metadata']['dependencies'] if x['version']=='24.23.0' and x['arch']=='amd64'))
  old=row['version'];row['version']='24.24.0';row['arch']=arch;row['uri']=row['source']='https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-'+('x64' if arch=='amd64' else 'arm64')+'.tar.xz';row['checksum']=row['source-checksum']='sha256:'+hashlib.sha256(body).hexdigest();row['cpe']=row['cpe'].replace(old,row['version']);row['purl']='pkg:generic/node@v'+row['version']+'?checksum='+row['checksum'].split(':')[1]+'&download_url='+row['uri'];return row,body
 def test_two_fresh_node_generations_bind_new_sdk_and_original_uri_checksum(self):
  row,body=self.node_fixture();arm,arm_body=self.node_fixture('arm64');source=generation.attest_source(self.root/'node-8.13.0','node');results=[]
  for round in (1,2):
   out=self.root/('node-out-'+str(round));out.mkdir();result=generation.generate_node([row,arm],'amd64',self.root/'cache',out,source,fetch=lambda uri,path:Path(path).write_bytes(arm_body if 'arm64' in uri else body));results.append(result)
   p=json.loads((out/'runtime-profile.json').read_text());self.assertEqual(set(p['sdks']),{'amd64/24.24.0','arm64/24.24.0'});self.assertEqual(p['sdks']['amd64/24.24.0']['archive_sha256'],row['checksum'].split(':')[1]);native=next(x for x in result['inputs'] if x['architecture']=='amd64');self.assertEqual(native['uri'],row['uri']);self.assertEqual(native['checksum'],row['checksum'])
   self.assertEqual((out/'payload.tgz').read_bytes(),(runtime_vendor.ASSETS/'node-port3/payload.tgz').read_bytes())
  self.assertEqual(results[0],results[1]);self.assertFalse(results[0]['native_verified'])
 def test_sdk_archive_tampering_wrong_arch_or_unknown_paths_block_generation(self):
  row,body=self.node_fixture();arm,arm_body=self.node_fixture('arm64');source=generation.attest_source(self.root/'node-8.13.0','node')
  for mode in ('bytes','path','arch','major'):
   r=copy.deepcopy(row);b=body
   if mode=='bytes':b+=b'changed'
   elif mode=='path':b=archive({'../escape':b'bad'},root='node-v24.24.0-linux-x64');r['checksum']=r['source-checksum']='sha256:'+hashlib.sha256(b).hexdigest()
   elif mode=='arch':r['arch']='arm64'
   else:r['version']='28.0.0'
   out=self.root/('bad-'+mode);out.mkdir()
   with self.subTest(mode=mode),self.assertRaises(ValueError):generation.generate_node([r,arm],'amd64',self.root/('cache-'+mode),out,source,fetch=lambda uri,path:Path(path).write_bytes(arm_body if 'arm64' in uri else b))
 def test_parent_content_comparison_allows_metadata_and_known_node_data_only(self):
  a={'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0/buildpack.toml':{'type':'file','sha256':'a'*64},'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0/bin/run':{'type':'file','sha256':'b'*64},'other/runtime':{'type':'file','sha256':'c'*64}}
  b=copy.deepcopy(a);b[next(iter(b))]['sha256']='d'*64
  self.assertTrue(generation.compare_parent(a,b,'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0','cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0'))
  b['other/runtime']['sha256']='e'*64
  with self.assertRaises(ValueError):generation.compare_parent(a,b,'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0','cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0')
  b=copy.deepcopy(a);b['unknown/path']={'type':'file','sha256':'a'*64}
  with self.assertRaises(ValueError):generation.compare_parent(a,b,'cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0','cnb/buildpacks/paketo-buildpacks_node-engine/8.13.0')
 def pnpm_fixture(self):
  import importlib.util
  spec=importlib.util.spec_from_file_location('fixture_builder',HERE/'runtime-vendor/provenance/npm-build.py');builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
  # The fixture keeps only the reviewed adapter and enough owned files for inventory tests.
  original=gzip.decompress((HERE/'runtime-vendor/provenance/pnpm-tar8-adapter.patch.gz').read_bytes()).decode()
  profile=json.loads((HERE/'runtime-vendor/pnpm-port2/runtime-profile.json').read_text())
  with tarfile.open(HERE/'runtime-vendor/pnpm-port2/payload.tgz') as tf:
   installed=tf.extractfile('package/dist/node_modules/node-gyp/lib/install.js').read()
  work=self.root/'adapter';work.mkdir();path=work/'dist/node_modules/node-gyp/lib/install.js';path.parent.mkdir(parents=True);path.write_bytes(installed)
  part=original.split('--- a/dist/node_modules/node-gyp/package.json')[0]
  import subprocess
  subprocess.run(['git','apply','--reverse','-'],input=part.encode(),cwd=work,check=True,capture_output=True)
  config=generation.templates()['pnpm'];files={'package.json':json.dumps({'name':'pnpm','version':'10.34.10','engines':{'node':'>=18.12'}}).encode(),'bin/pnpm.cjs':b'fixture wrapper','bin/pnpx.cjs':b'fixture pnpx','dist/pnpm.cjs':b'unchanged fixture CLI','dist/node_modules/node-gyp/lib/install.js':path.read_bytes(),'dist/node_modules/node-gyp/package.json':json.dumps({'name':'node-gyp','version':'11.5.0','dependencies':config['node_gyp_dependencies']}).encode()}
  files['dist/node_modules/tar/package.json']=b'{"name":"tar","version":"7.4.3"}';files['dist/node_modules/cross-spawn/package.json']=json.dumps({'name':'cross-spawn','version':'7.0.6','dependencies':{'path-key':'^3.1.0','shebang-command':'^2.0.0','which':'^2.0.1'}}).encode()
  raw=archive(files);lock={'version':'10.34.10','uri':'https://registry.npmjs.org/pnpm/-/pnpm-10.34.10.tgz','checksum':'sha512:'+hashlib.sha512(raw).hexdigest()}
  # Source proof is a fixture; full source attestation itself is tested with real Node source above.
  source={'kind':'pnpm','template':'pnpm-2.3.3','code_sha256':hashlib.sha256(generation.canonical(generation.templates()['sources']['pnpm-2.3.3']['files'])).hexdigest(),'metadata_sha256':'a'*64,'source_templates_sha256':generation.TEMPLATE_SHA}
  def fetch(uri,path):
   if uri==lock['uri']:Path(path).write_bytes(raw)
   else:
    item=config['tar'] if '/tar/' in uri else config['cross_spawn'];body=archive({'package.json':json.dumps({'name':'tar' if '/tar/' in uri else 'cross-spawn','version':item['version']}).encode(),'index.js':b'fixture'});Path(path).write_bytes(body)
  return lock,source,raw,files,fetch
 def test_pnpm_generation_preserves_requested_cli_version_and_binds_two_round_outputs(self):
  lock,source,raw,files,fetch=self.pnpm_fixture();config=copy.deepcopy(generation.templates())
  for field in ('tar','cross_spawn'):
   item=config['pnpm'][field];body=archive({'package.json':json.dumps({'name':'tar' if field=='tar' else 'cross-spawn','version':item['version']}).encode(),'index.js':b'fixture'});item['sha256']=hashlib.sha256(body).hexdigest()
  results=[]
  with patch.object(generation,'templates',return_value=config):
   for round in (1,2):
    out=self.root/('pnpm-out-'+str(round));out.mkdir();result=generation.generate_pnpm(lock,self.root/'pnpm-cache',out,source,fetch);results.append(result)
    profile=json.loads((out/'runtime-profile.json').read_bytes());self.assertEqual(profile['version'],lock['version']);self.assertEqual(profile['original_checksums']['sha512'],lock['checksum'].split(':')[1]);self.assertFalse(result['native_verified'])
    with tarfile.open(out/'payload.tgz') as tf:
     self.assertEqual(tf.extractfile('package/dist/pnpm.cjs').read(),files['dist/pnpm.cjs']);self.assertEqual(json.loads(tf.extractfile('package/package.json').read())['version'],'10.34.10')
  self.assertEqual(results[0],results[1])
 def test_pnpm_unknown_major_or_adapter_changes_block_without_a_fallback_version(self):
  lock,source,raw,files,fetch=self.pnpm_fixture()
  with self.assertRaisesRegex(ValueError,'major'):generation.generate_pnpm({**lock,'version':'12.0.0'},self.root/'cache',self.root,source,fetch)
  files['dist/node_modules/node-gyp/lib/install.js']+=b'\n// changed adapter API';bad=archive(files);lock['checksum']='sha512:'+hashlib.sha512(bad).hexdigest()
  with self.assertRaisesRegex(ValueError,'adapter'):generation.generate_pnpm(lock,self.root/'cache-bad',self.root,source,lambda uri,path:Path(path).write_bytes(bad))
 def test_normal_pnpm_entry_generates_assets_and_compiled_fingerprint_before_packaging(self):
  lock,proof,raw,files,fetch=self.pnpm_fixture();config=copy.deepcopy(generation.templates())
  for field in ('tar','cross_spawn'):
   item=config['pnpm'][field];body=archive({'package.json':json.dumps({'name':'tar' if field=='tar' else 'cross-spawn','version':item['version']}).encode(),'index.js':b'fixture'});item['sha256']=hashlib.sha256(body).hexdigest()
  source=self.root/'normal-pnpm';source.mkdir()
  with tarfile.open(HERE/'runtime-vendor-fixtures.tar.gz') as tf:
   for member in tf:
    if not member.name.startswith('pnpm/'):continue
    target=source/member.name.split('/',1)[1];target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(tf.extractfile(member).read())
  proof['metadata_sha256']=generation.digest(source/'buildpack.toml')
  with patch.object(generation,'templates',return_value=config),patch.object(generation,'attest_source',return_value=proof):
   item=runtime_vendor.stage_pnpm_current(source,{'repository':'goodrain/pnpm-install','commit':'a'*40},lock,cache=self.root/'stage-cache',fetch=fetch,expected_source=proof)
  release.configure_pnpm_metadata(source,lock)
  document=tomllib.loads((source/'buildpack.toml').read_text());profile=(source/'pnpm-security/runtime-profile.json').read_bytes();fingerprint=hashlib.sha256(profile).hexdigest()
  self.assertIn('pnpm-security/payload.tgz',document['metadata']['include-files']);self.assertIn(fingerprint,(source/'runtime_pnpm_assets.go').read_text());self.assertEqual(document['metadata']['dependencies'][0]['checksum'],lock['checksum']);self.assertIn('sealedVersion',(source/'runtime_pnpm_test.go').read_text());self.assertEqual(item['generated']['inputs'][0]['version'],lock['version'])
 def test_normal_node_stage_generates_from_new_sdk_metadata_and_binds_image_metadata(self):
  import noble_repair
  source=self.root/'node-8.13.0';document=tomllib.loads((source/'buildpack.toml').read_text());row,body=self.node_fixture()
  # Actual source code is real; the one new SDK archive is explicitly a fixture.
  arm_row,arm_body=self.node_fixture('arm64');document['metadata']['dependencies']=[row,arm_row];(source/'buildpack.toml').write_text(release.toml_text(document));proof=generation.attest_source(source,'node')
  target=copy.deepcopy(next(t for t in noble_repair.load_recipe()['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['buildpack_version']=='8.13.0' and t['architecture']=='amd64'));target['runtime_source']=proof
  image_meta=copy.deepcopy(document);image_meta['buildpack']['version']='8.13.0';target['runtime_metadata_text']=release.toml_text(image_meta);target['runtime_original_metadata_sha256']=hashlib.sha256(target['runtime_metadata_text'].encode()).hexdigest();out=self.root/'stage-node';out.mkdir()
  item=runtime_vendor.stage_node_current([target],source,out,'amd64',cache=self.root/'stage-node-cache',fetch=lambda uri,path:Path(path).write_bytes(arm_body if 'arm64' in uri else body))
  runtime_vendor.verify_node_source(item,source)
  fingerprint=item['generated']['outputs_sha256']['runtime-profile.json'];self.assertIn(fingerprint,(source/'runtime_npm_assets.go').read_text());self.assertEqual(tomllib.loads((out/'runtime-buildpack.toml').read_text())['buildpack']['version'],'8.13.0')
  files=runtime_vendor.node_package_files([target],out);self.assertEqual(len(files),3);self.assertTrue(any('runtime-assets/payload.tgz' in name for name in files.values()))
if __name__=='__main__':unittest.main()

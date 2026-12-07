"""The actual three fixed Go loaders consume generated assets; no SDK runs."""
import copy,gzip,hashlib,json,os,shutil,subprocess,tarfile,tempfile,tomllib,unittest
from pathlib import Path
import noble_repair,release,runtime_generation as generation,runtime_vendor
import runtime_generation_test as fixtures

HERE=Path(__file__).resolve().parent
GO=os.environ.get('GO_TEST_BINARY') or shutil.which('go')

@unittest.skipUnless(GO,'Go compiler required for actual loader consumption')
class ActualGoLoaderTests(unittest.TestCase):
 def test_all_fixed_loaders_accept_the_generated_architecture_complete_profile(self):
  fixture=fixtures.RuntimeGenerationTests();fixture.setUp();self.addCleanup(fixture.tmp.cleanup)
  amd,amd_body=fixture.node_fixture('amd64');arm,arm_body=fixture.node_fixture('arm64')
  records=[]
  for version in ('8.12.3','8.12.4','8.13.0'):
   with self.subTest(version=version):
    source=fixture.root/('node-'+version);metadata=tomllib.loads((source/'buildpack.toml').read_text());metadata['metadata']['dependencies']=[amd,arm];(source/'buildpack.toml').write_text(release.toml_text(metadata));proof=generation.attest_source(source,'node')
    target=copy.deepcopy(next(t for t in noble_repair.load_recipe()['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['buildpack_version']==version and t['architecture']=='amd64'));target['runtime_source']=proof
    image=copy.deepcopy(metadata);image['buildpack']['version']=version;target['runtime_metadata_text']=release.toml_text(image);target['runtime_original_metadata_sha256']=hashlib.sha256(target['runtime_metadata_text'].encode()).hexdigest();out=fixture.root/('out-'+version);out.mkdir()
    runtime_vendor.stage_node_current([target],source,out,'amd64',fixture.root/'sdk-cache',lambda uri,path:Path(path).write_bytes(arm_body if 'arm64' in uri else amd_body))
    compiler=fixture.root/('loader-'+version);compiler.mkdir();(compiler/'go.mod').write_text('module runtime-loader-fixture\n\ngo 1.20\n')
    for name in ('runtime_npm.go','runtime_npm_assets.go'):shutil.copyfile(source/name,compiler/name)
    expected=runtime_vendor.load_contract()['node'][version]['after']['runtime_npm.go'];self.assertEqual(hashlib.sha256((compiler/'runtime_npm.go').read_bytes()).hexdigest(),expected)
    (compiler/'generated_profile_test.go').write_text(r'''package nodeengine
import("encoding/json";"os";"path/filepath";"strings";"testing")
func TestGeneratedProfileConsumption(t *testing.T){
 root:=os.Getenv("GENERATED_PROFILE_ROOT")
 repair:=NewRuntimeNpmRepairer().(*npmRuntimeRepair)
 profile,payload,err:=repair.load(root)
 if err!=nil{t.Fatal(err)}
 if len(payload)==0||len(profile.SDKs)!=2{t.Fatal("complete generated profile required")}
 for _,arch:=range []string{"amd64","arm64"}{if _,ok:=profile.SDKs[arch+"/24.24.0"];!ok{t.Fatal("generated SDK identity missing")}}
 // Keep the real loader protection: recompute the bad document hash so this
 // rejection exercises architecture completeness, rather than an outer SHA.
 delete(profile.SDKs,"arm64/24.24.0")
 bad:=t.TempDir();if err:=os.Mkdir(filepath.Join(bad,"npm-security"),0755);err!=nil{t.Fatal(err)}
 raw,err:=json.Marshal(profile);if err!=nil{t.Fatal(err)}
 if err:=os.WriteFile(filepath.Join(bad,runtimeNpmProfileAsset),raw,0644);err!=nil{t.Fatal(err)}
 repair.expectedProfileSHA=npmSHA(raw)
 if _,_,err:=repair.load(bad);err==nil||!strings.Contains(err.Error(),"missing an advertised native architecture"){t.Fatalf("real architecture guard changed: %v",err)}
}
''')
    env={**os.environ,'GOTOOLCHAIN':'local','GOPROXY':'off','GENERATED_PROFILE_ROOT':str(source)}
    done=subprocess.run([GO,'test','-count=1','-v','.'],cwd=compiler,env=env,capture_output=True,text=True,timeout=180);records.append((version,done.returncode,done.stdout+done.stderr));self.assertEqual(done.returncode,0,records[-1][2])
  self.assertEqual(len(records),3)

if __name__=='__main__':unittest.main()

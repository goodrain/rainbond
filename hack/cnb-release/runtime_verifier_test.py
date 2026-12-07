"""Host JS verifier fixtures; the downloaded Node SDK is never executed."""
import json,shutil,subprocess,tempfile,unittest
from pathlib import Path

HERE=Path(__file__).resolve().parent

@unittest.skipUnless(shutil.which('node'),'host Node required for verifier fixture')
class RuntimeVerifierTests(unittest.TestCase):
 def test_inventory_verifier_accepts_only_exact_files_and_requested_versions(self):
  driver=r'''
const fs=require('fs'),vm=require('vm'),path=require('path'),crypto=require('crypto');
const root=process.argv[1],script=fs.readFileSync(process.argv[2],'utf8');
fs.mkdirSync(root+'/npm',{recursive:true});fs.mkdirSync(root+'/pnpm',{recursive:true});
fs.writeFileSync(root+'/node','fixture data, never executable');fs.writeFileSync(root+'/npm/package.json','{"name":"npm","version":"11.21.3"}');fs.writeFileSync(root+'/pnpm/package.json','{"name":"pnpm","version":"10.34.10"}');
function sha(file){return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');}
function row(file){return {path:'package.json',type:'file',mode:fs.statSync(file).mode&0o777,bytes:fs.statSync(file).size,sha256:sha(file)};}
const node={npm_version:'11.21.3',sdks:{'amd64/24.24.0':{node_bytes:fs.statSync(root+'/node').size,node_sha256:sha(root+'/node')}},files:{'package.json':row(root+'/npm/package.json')}};
const pnpm={version:'10.34.10',files:[row(root+'/pnpm/package.json')]};
function translate(file){return file.replace('/layers/paketo-buildpacks_node-engine/node/lib/node_modules/npm',root+'/npm').replace('/layers/goodrain_pnpm-install/pnpm/package',root+'/pnpm').replace('/fixture-node',root+'/node');}
let cli='10.34.10';
const fakeFs={...fs,readFileSync(file,...args){if(file==='/tmp/runtime-node.json')return JSON.stringify(node);if(file==='/tmp/runtime-pnpm.json')return JSON.stringify(pnpm);return fs.readFileSync(translate(file),...args);},readdirSync(file,...args){return fs.readdirSync(translate(file),...args);},lstatSync(file){return fs.lstatSync(translate(file));},statSync(file){return fs.statSync(translate(file));},openSync(file,...args){return fs.openSync(translate(file),...args);}};
function check(){let output;vm.runInNewContext(script,{Buffer,process:{argv:['node','fixture','24.24.0','amd64','pnpm'],version:'v24.24.0',arch:'x64',execPath:'/fixture-node'},require(name){if(name==='fs')return fakeFs;if(name==='child_process')return {execFileSync(name){return name==='npm'?'11.21.3':cli;}};return require(name);},console:{log(value){output=JSON.parse(value);}}});return output;}
if(check().inventory_verified!==true)throw Error('fixture did not pass');
for(const mutation of ['changed','extra','version']){if(mutation==='changed')fs.writeFileSync(root+'/npm/package.json','changed');if(mutation==='extra')fs.writeFileSync(root+'/npm/extra.js','unexpected');if(mutation==='version')cli='10.34.9';let failed=false;try{check();}catch(e){failed=true;}if(!failed)throw Error('unsafe fixture accepted: '+mutation);fs.writeFileSync(root+'/npm/package.json','{"name":"npm","version":"11.21.3"}');if(fs.existsSync(root+'/npm/extra.js'))fs.unlinkSync(root+'/npm/extra.js');}
console.log('verified fixture and three rejection cases');
'''
  with tempfile.TemporaryDirectory() as directory:
   result=subprocess.run(['node','-e',driver,directory,str(HERE/'runtime_matrix_check.js')],capture_output=True,text=True,timeout=30)
  self.assertEqual(result.returncode,0,result.stderr);self.assertIn('three rejection cases',result.stdout)

if __name__=='__main__':unittest.main()

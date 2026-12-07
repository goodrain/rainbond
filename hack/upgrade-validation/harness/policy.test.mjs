import test from 'node:test'; import assert from 'node:assert/strict';
import fs from 'node:fs';import vm from 'node:vm';
import {expectedVersion,validateImages,roles,buildEnvs,changedParameters,changedCatalogPolicy,businessReasonMatches} from './policy.mjs';
const p = {available_versions:['22','24'], allowed_versions:['22','24'], default_version:'24', supported_architectures:['amd64'], runtime_state:'verified', runtime_identity:'measured-identity'};
test('Java fixture declares the launch command required by the actual 6.12 Maven specification',()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const start=source.indexOf('function fixture('),end=source.indexOf('function gitFixture(');
  assert(start>=0&&end>start);
  for(const version of ['8','17']){
    const files=vm.runInNewContext(source.slice(start,end)+`\nfixture('java','${version}',false);`);
    assert.equal(files.Procfile,'web: java -cp .:target/classes Main\n');
    assert.match(files['pom.xml'],/<mainClass>Main<\/mainClass>/);
    assert.match(files['src/main/java/Main.java'],/HttpServer/);
  }
});
test('valid existing selection survives a changed default regardless of source marker',()=>assert.deepEqual(expectedVersion('22',p,'amd64'),{kind:'retained',version:'22'}));
test('removed unconstrained version uses only a verified allowed default',()=>{ assert.equal(expectedVersion('20',p,'amd64').version,'24'); assert.equal(expectedVersion('20',{...p,runtime_state:'unknown'},'amd64').kind,'blocked'); assert.equal(expectedVersion('20',{...p,runtime_identity:''},'amd64').kind,'blocked'); });
test('project constraint and admin disabled versions block',()=>{assert.equal(expectedVersion('20',p,'amd64',true).reason,'project-constraint');assert.equal(expectedVersion('22',{...p,allowed_versions:['24']},'amd64').reason,'disabled');});
test('unsupported PHP arm is explicit and unknown architecture is never supported',()=>{assert.equal(expectedVersion('8.4',p,'arm64').kind,'unsupported');assert.equal(expectedVersion('22',{...p,supported_architectures:undefined},'amd64').kind,'unsupported');});
test('upgrade accepts exactly the official five pinned roles',()=>{const v=Object.fromEntries(roles.map(r=>[r,'docker.io/rainbond/'+r+':v6.13.0-release@sha256:'+'a'.repeat(64)]));assert.equal(validateImages(v),v);assert.throws(()=>validateImages({...v,'rainbond-operator':v['rbd-api']}));assert.throws(()=>validateImages({...v,'rbd-api':'mutable:tag'}));});
test('JDK8 remains selected while JDK17 is the allowed actual default',()=>assert.deepEqual(expectedVersion('8',{...p,available_versions:['8','17'],allowed_versions:['8','17'],default_version:'17'},'amd64'),{kind:'retained',version:'8'}));
test('nested build-env DTO cannot become an environment variable',()=>assert.deepEqual(buildEnvs({build_env_dict:{BP_JVM_VERSION:'8'},build_strategy:'cnb',cnb_version_policy:{}}),{BP_JVM_VERSION:'8'}));
test('configuration oracle keeps other fields and provenance without treating runtime replacement as parameter loss',()=>{
  const old={build_env_dict:{BP_JVM_VERSION:'8',BUILD_MAVEN_CUSTOM_GOALS:'clean package',CNB_RUNTIME_VERSION_SOURCE:'default'}};
  assert.deepEqual(changedParameters(old,{build_env_dict:{...old.build_env_dict,BP_JVM_VERSION:'17'}},'java'),[]);
  assert.deepEqual(changedParameters(old,{build_env_dict:{BP_JVM_VERSION:'8',CNB_RUNTIME_VERSION_SOURCE:'user'}},'java').sort(),['BUILD_MAVEN_CUSTOM_GOALS','CNB_RUNTIME_VERSION_SOURCE']);
});
test('catalog availability may change but administrator flags may not',()=>{
  const old=[{lang:'node',version:'20',build_strategy:'cnb',show:true,is_allowed:true,first_choice:true},{lang:'node',version:'22',build_strategy:'cnb',show:false,is_allowed:false}];
  assert.deepEqual(changedCatalogPolicy(old,[{...old[0],first_choice:false,is_available:false},old[1]]),[]);
  assert.deepEqual(changedCatalogPolicy(old,[{...old[0],show:false,is_allowed:false},old[1]]),['node/20/cnb']);
});
test('async build failure is not a business rejection without its exact semantic reason',()=>{
  assert.equal(businessReasonMatches('project-constraint','CNB nodejs project constraint =18 has no supported runtime'),true);
  assert.equal(businessReasonMatches('project-constraint','Starting CNB runtime; registry network timeout'),false);
  assert.equal(businessReasonMatches('disabled','nodejs version 24 is not allowed by cnb version policy'),true);
  assert.equal(businessReasonMatches('disabled','platform not ready: network failed'),false);
});

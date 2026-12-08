import test from 'node:test'; import assert from 'node:assert/strict';
import fs from 'node:fs';import vm from 'node:vm';
import crypto from 'node:crypto';
import {expectedVersion,validateImages,roles,buildEnvs,changedParameters,changedCatalogPolicy,businessReasonMatches,buildPanelSummary} from './policy.mjs';
const p = {available_versions:['22','24'], allowed_versions:['22','24'], default_version:'24', supported_architectures:['amd64'], runtime_state:'verified', runtime_identity:'measured-identity'};
test('Java fixture declares the launch command required by the actual 6.12 Maven specification',()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const start=source.indexOf('function fixture('),end=source.indexOf('function gitFixture(');
  assert(start>=0&&end>start);
  for(const version of ['8','17']){
    const files=vm.runInNewContext(source.slice(start,end)+`\nfixture('java','${version}',false);`);
    assert.equal(files.Procfile,'web: java -jar target/accept-1.jar\n');
    assert.match(files['pom.xml'],/<mainClass>Main<\/mainClass>/);
    assert.match(files['src/main/java/Main.java'],/HttpServer/);
  }
});
test('PHP fixture reuses the reviewed original empty composer lock and exact content hash',()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const files=vm.runInNewContext(source.slice(source.indexOf('function fixture('),source.indexOf('function gitFixture('))+"\nfixture('php','8.3',false);");
  const pkg=JSON.parse(files['composer.json']),lock=JSON.parse(files['composer.lock']);
  assert.equal(pkg.name,'rainbond/php-security-smoke');assert.deepEqual(pkg.require,{});
  const canonical=JSON.stringify({name:pkg.name,require:[]}).replaceAll('/','\\/');
  assert.equal(crypto.createHash('md5').update(canonical).digest('hex'),lock['content-hash']);
  assert.equal(lock['content-hash'],'934bde2136ff0ae1a6a72874c13ea61c');assert.deepEqual(lock.packages,[]);
});
test('Node empty dependency lock preserves the same explicit project constraint',()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  for(const hard of [false,true]){
    const files=vm.runInNewContext(source.slice(source.indexOf('function fixture('),source.indexOf('function gitFixture('))+`\nfixture('nodejs','22.23.5',${hard});`);
    const pkg=JSON.parse(files['package.json']),lock=JSON.parse(files['package-lock.json']);
    assert.equal(lock.lockfileVersion,3);assert.equal(lock.name,pkg.name);assert.equal(lock.version,pkg.version);
    assert.deepEqual(lock.packages[''].engines,pkg.engines);assert.equal(pkg.scripts.start,'node index.js');
  }
});
test('build settings opens the actual declared application overview route',async()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const start=source.indexOf('  async function ui('),end=source.indexOf('  async function blocked(');
  assert(start>=0&&end>start);let observed;const stop=new Error('stop after real navigation');
  const result=vm.runInNewContext(source.slice(start,end)+"\nui({alias:'fixture-component',name:'fixture',phase:'before'},'17');",
    {baseURL:'http://127.0.0.1:7070',team:'fixture-team',region:'rainbond',groupId:123,save:()=>{},page:{on:()=>{},off:()=>{},goto:async url=>{observed=url;throw stop;}}});
  await assert.rejects(result,error=>error===stop);
  assert.equal(observed,'http://127.0.0.1:7070/#/team/fixture-team/region/rainbond/apps/123/overview?type=components&componentID=fixture-component&tab=advancedSettings&subTab=resource');
});
test('failure panel evidence excludes arbitrary labels, source values and response content',()=>{
  const secret='private-value-that-must-never-be-exported';
  const value=buildPanelSummary({active_tabs:['高级',secret,'123'],active_menus:['构建源',secret,'456'],source_heading_visible:true,radios:[{label:'17',checked:true},{label:'1.8'},{label:secret},{label:'22 ('+secret+')'}],component:{create_status:'checked',build_strategy:'cnb',status:secret,password:secret},build_envs_http:[{method:'GET',status:200,body:secret},{method:'POST',status:403}],route_kind:'create-check',tab:'advancedSettings',subTab:'resource',componentTab:secret});
  assert.equal(JSON.stringify(value).includes(secret),false);assert.equal(value.unrecognized_radio_count,2);
  assert.deepEqual(value.radios.map(r=>r.label),['17','1.8']);assert.deepEqual(value.component,{create_status:'checked',build_strategy:'cnb'});
  assert.deepEqual(value.build_envs_http,[{method:'GET',status:200}]);assert.equal(value.route_kind,'create-check');
  assert.deepEqual(value.active_tabs,['高级']);assert.deepEqual(value.active_menus,['构建源']);assert.equal(value.tab,'advancedSettings');assert.equal(value.subTab,'resource');
});
test('build settings keeps direct navigation and closes only the measured first-visit guide',async()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const start=source.indexOf('  async function ui('),end=source.indexOf('  async function blocked(');
  for(const guideInitiallyVisible of [false,true]){
    const calls=[];let guideVisible=guideInitiallyVisible;
    const guide={isVisible:async()=>guideVisible,getByRole:(role,options)=>{assert.equal(role,'button');assert.match('关闭',options.name);return{click:async()=>{guideVisible=false;calls.push('close-guide');}};}};
    const radio={locator:()=>({})};
    const page={on:()=>{},off:()=>{},goto:async()=>calls.push('navigate'),locator:selector=>({filter:options=>({selector,pattern:options.hasText})}),getByRole:role=>{if(role==='dialog')return{filter:options=>{assert.match('组件节点',options.hasText);return guide;}};assert.equal(role,'radio');return radio;},screenshot:async()=>{assert.equal(guideVisible,false);}};
    await vm.runInNewContext(source.slice(start,end)+"\nui({alias:'fixture-component',name:'fixture',phase:'before'},'17',false,false);",{page,baseURL:'http://127.0.0.1:7070',team:'fixture-team',region:'rainbond',groupId:123,save:()=>{},expect:value=>({toHaveCount:async count=>{assert.equal(count,1);if(value.selector==='.ant-tabs-tab-active'){assert.match('高级',value.pattern);calls.push('assert-advanced-active');}else{assert.equal(value.selector,'.ant-menu-item-selected');assert.match('构建源',value.pattern);calls.push('assert-build-source-active');}},toBeHidden:async()=>{assert.equal(value,guide);assert.equal(guideVisible,false);},toBeChecked:async()=>{assert.equal(value,radio);calls.push('assert-saved-version');}}),path:{join:()=>'/tmp/fixture.png'},out:'/tmp'});
    assert.deepEqual(calls,['navigate','assert-advanced-active','assert-build-source-active',...(guideInitiallyVisible?['close-guide']:[]),'assert-saved-version']);
  }
});
test('normal registration completes checked source components without deploying or substituting a build',async()=>{
  const source=fs.readFileSync(new URL('./upgrade.spec.mjs',import.meta.url),'utf8');
  const start=source.indexOf('  async function finishCreation('),end=source.indexOf('  for(const def of definitions)',start);assert(start>=0&&end>start);
  for(const finalState of ['complete','checked']){
    const posts=[];let reads=0;const c={alias:'fixture-component',name:'fixture'};
    const result=vm.runInNewContext(source.slice(start,end)+'\nfinishCreation(c);',{c,team:'fixture-team',region:'rainbond',save:()=>{},buildPanelSummary,expect:value=>({toBe:expected=>assert.equal(value,expected)}),boundary:async(_,action)=>action(),sources:{getComponentDetail:async()=>({create_status:reads++===0?'checked':finalState,build_strategy:'cnb'})},api:{post:async(...args)=>posts.push(args)}});
    if(finalState==='complete')await result;else await assert.rejects(result);
    assert.equal(posts.length,1);assert.equal(posts[0][0],'/console/teams/fixture-team/apps/fixture-component/build');
    assert.equal(posts[0][1].json.is_deploy,false);assert.equal(posts[0][1].params.region_name,'rainbond');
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

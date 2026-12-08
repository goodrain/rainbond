import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { ApiClient, ApiError } from './api/client.ts';
import { AppsApi } from './api/apps.api.ts';
import { ComponentsApi } from './api/components.api.ts';
import { SourceBuildApi } from './api/source-build.api.ts';
import { LifecycleApi } from './api/lifecycle.api.ts';
import { expectedVersion, validateImages, buildEnvs, runtimeAliases, changedParameters, changedCatalogPolicy, businessReasonMatches, buildPanelSummary } from './policy.mjs';
import {errorSummary} from './error_summary.mjs';
import {observeCheckGet,probeFixture} from './source_check_evidence.mjs';
import {runtimeFailureSummary} from './runtime_failure.mjs';

const root = path.resolve(import.meta.dirname, '..');
const out = path.join(root, 'evidence');
const baseURL = 'http://127.0.0.1:7070';
const definitions = [
  ['java','openJDK','jdk','BP_JVM_VERSION'], ['python','python','cpython','BP_CPYTHON_VERSION'],
  ['golang','golang','go','BP_GO_VERSION'], ['php','php','php','BP_PHP_VERSION'],
  ['nodejs','node','nodejs','CNB_NODE_VERSION'], ['dotnet','dotnet','framework','BP_DOTNET_FRAMEWORK_VERSION']
];
function save(name, value) { fs.mkdirSync(out,{recursive:true}); fs.writeFileSync(path.join(out,name), JSON.stringify(value,null,2)+'\n'); }
async function boundary(context, action) {
  save('progress.json',context);
  try{return await action();}catch(error){save('failure-summary.json',errorSummary(error,context));throw error;}
}
function shell(argv,timeout=20*60*1000) { return execFileSync(argv[0],argv.slice(1),{encoding:'utf8',timeout,stdio:['ignore','pipe','pipe']}).trim(); }
function kc(...args) { return shell(['docker','exec',process.env.UPGRADE_CONTAINER,'/bin/k3s','kubectl',...args]); }
function normalized(language, version) {
  const value=String(version).match(/\d+(?:\.\d+)*/)?.[0];
  if (!value) throw Error('actual catalog version has unknown format');
  return language==='java'?(value.startsWith('1.')?value.split('.')[1]:value.split('.')[0]):language==='nodejs'?value:value.split('.').slice(0,2).join('.');
}
function fixture(language, version, hard=false) {
  const response='cnb-upgrade-accept';
  if(language==='nodejs') {
    const pkg={name:'upgrade-accept',version:'1.0.0',scripts:{start:'node index.js'},...(hard?{engines:{node:'='+version}}:{})};
    const lock={name:pkg.name,version:pkg.version,lockfileVersion:3,requires:true,packages:{'':{name:pkg.name,version:pkg.version,...(hard?{engines:pkg.engines}:{})}}};
    return {'package.json':JSON.stringify(pkg),'package-lock.json':JSON.stringify(lock,null,2)+'\n','index.js':`require('http').createServer((q,r)=>r.end('${response} '+process.version)).listen(process.env.PORT||8080,'0.0.0.0');`};
  }
  if(language==='python') return {'requirements.txt':'','Procfile':'web: python app.py\n','app.py':`import os,sys\nfrom http.server import HTTPServer,BaseHTTPRequestHandler\nclass Handler(BaseHTTPRequestHandler):\n def do_GET(self):\n  self.send_response(200); self.end_headers(); self.wfile.write(('${response} '+sys.version).encode())\nHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()\n`};
  if(language==='golang') return {'go.mod':'module upgrade.example/accept\n\ngo 1.18\n','main.go':`package main\nimport("net/http";"fmt";"os";"runtime")\nfunc main(){p:=os.Getenv("PORT");if p==""{p="8080"};http.HandleFunc("/",func(w http.ResponseWriter,r *http.Request){fmt.Fprint(w,"${response} "+runtime.Version())});http.ListenAndServe(":"+p,nil)}\n`};
  if(language==='php') return {'composer.json':"{\"name\":\"rainbond/php-security-smoke\",\"require\":{}}\n",'composer.lock':"{\n  \"content-hash\": \"934bde2136ff0ae1a6a72874c13ea61c\",\n  \"packages\": [],\n  \"packages-dev\": [],\n  \"aliases\": [],\n  \"minimum-stability\": \"stable\",\n  \"stability-flags\": {},\n  \"prefer-stable\": false,\n  \"prefer-lowest\": false,\n  \"platform\": {},\n  \"platform-dev\": {},\n  \"plugin-api-version\": \"2.11.0\"\n}\n",'index.php':`<?php echo '${response} '.PHP_VERSION;`};
  if(language==='dotnet') return {'Upgrade.csproj':`<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net${version.split('.')[0]}.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>`,'Program.cs':`var b=WebApplication.CreateBuilder(args);b.WebHost.UseUrls("http://0.0.0.0:"+(Environment.GetEnvironmentVariable("PORT")??"8080"));var app=b.Build();app.MapGet("/",()=>"${response} "+Environment.Version);app.Run();`};
  return {'pom.xml':'<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion><groupId>upgrade</groupId><artifactId>accept</artifactId><version>1</version><properties><maven.compiler.source>8</maven.compiler.source><maven.compiler.target>8</maven.compiler.target></properties><build><plugins><plugin><groupId>org.apache.maven.plugins</groupId><artifactId>maven-jar-plugin</artifactId><version>3.4.2</version><configuration><archive><manifest><mainClass>Main</mainClass></manifest></archive></configuration></plugin></plugins></build></project>', 'Procfile':'web: java -jar target/accept-1.jar\n', 'src/main/java/Main.java':`import com.sun.net.httpserver.HttpServer;import java.net.InetSocketAddress;public class Main{public static void main(String[]a)throws Exception{HttpServer s=HttpServer.create(new InetSocketAddress(Integer.parseInt(System.getenv().getOrDefault("PORT","8080"))),0);s.createContext("/",x->{byte[]b=("${response} "+System.getProperty("java.version")).getBytes();x.sendResponseHeaders(200,b.length);x.getResponseBody().write(b);x.close();});s.start();}}`};
}
function gitFixture(name, language, version, hard=false) {
  const work=path.join(root,'sources',name+'-work'), bare=path.join(root,'sources',name+'.git');fs.mkdirSync(work);
  const files=fixture(language,version,hard);
  for(const [name,body] of Object.entries(files)){const p=path.join(work,name);fs.mkdirSync(path.dirname(p),{recursive:true});fs.writeFileSync(p,body);}
  const env={...process.env,GIT_CONFIG_GLOBAL:'/dev/null',GIT_CONFIG_NOSYSTEM:'1',GIT_AUTHOR_NAME:'upgrade-fixture',GIT_COMMITTER_NAME:'upgrade-fixture',GIT_AUTHOR_EMAIL:'fixture@example.invalid',GIT_COMMITTER_EMAIL:'fixture@example.invalid'};
  const git=(...args)=>execFileSync('git',args,{cwd:work,env,encoding:'utf8',stdio:['ignore','pipe','pipe']}).trim();
  git('init','--initial-branch=main');git('add','.');git('commit','-m','test: isolated upgrade fixture');const commit=git('rev-parse','HEAD');
  const tag='upgrade-'+commit.slice(0,16);git('tag',tag);git('clone','--bare',work,bare);
  save('source-'+name+'.json',{commit,ref:'tag:'+tag,language,files,hard_constraint:hard||language==='dotnet'});
  return {url:'http://'+process.env.SOURCE_HOST+':9080/'+name+'.git',commit,ref:'tag:'+tag};
}

test.afterEach(async({},info)=>{save('run-status.json',{status:info.status,expected_status:info.expectedStatus,actual_test_body_executed:true,upgrade_request_acknowledged:fs.existsSync(path.join(out,'upgrade-response.json')),candidate_pods_verified:fs.existsSync(path.join(out,'candidate-pods.json'))});});

test('real 6.12 installation preserves build settings through the exact 6.13 candidate upgrade',async({page,request})=>{
  save('progress.json',{phase:'before',operation:'bootstrap'});
  page.setDefaultTimeout(60000);page.setDefaultNavigationTimeout(60000);
  expect(process.env.RUNNER_ENVIRONMENT).toBe('github-hosted');expect(process.env.GITHUB_REPOSITORY).toBe('goodrain/rainbond');
  const candidate=validateImages(JSON.parse(process.env.CANDIDATE_IMAGES));
  const install=JSON.parse(fs.readFileSync(path.join(out,'baseline-install.json')));
  const architecture=install.architecture;const cases=[];const gaps=[];const baselineCatalogs=new Map();
  // Temporary account exists only in this newly installed cluster and this process.
  const username='upgrade-ci', secret=crypto.randomBytes(32).toString('base64url');
  const registration=await request.post(baseURL+'/console/users/register',{data:{user_name:username,email:'upgrade@example.invalid',password:secret,password_repeat:secret,enter_name:'upgrade-ci'}});
  expect(registration.ok(),'fresh isolated registration must succeed').toBeTruthy();
  const account=(await registration.json()).data.bean;const api=new ApiClient(request,baseURL);await api.login(username,secret);
  observeCheckGet(api,value=>save('detector-status.json',value));
  const region='rainbond', added=await api.post('/console/teams/add-teams',{json:{team_alias:'upgrade-ci',namespace:'upgrade-ci',useable_regions:region,bind_existing_namespace:false}});
  const team=added.bean.tenant_name ?? added.bean.team_name;expect(team,'actual created team name').toBeTruthy();
  const regions=await api.get('/console/enterprise/'+account.enterprise_id+'/regions');
  const regionRow=regions.list.find(row=>row.region_name===region);expect(regionRow).toBeTruthy();
  const catalogPath='/console/enterprise/'+account.enterprise_id+'/regions/'+regionRow.region_id+'/lang_version';
  const apps=new AppsApi(api,team,region), components=new ComponentsApi(api,team,region), sources=new SourceBuildApi(api,team,region), lifecycle=new LifecycleApi(api,team,region);
  const appName='upgrade-accept';await apps.createAppGroup(appName);const group=await apps.findAppGroupByName(appName);const groupId=group.group_id??group.app_id;
  save('route-target.json',{app_id_present:groupId!==undefined,app_id_positive_integer:Number.isInteger(Number(groupId))&&Number(groupId)>0});
  expect(Number.isInteger(Number(groupId))&&Number(groupId)>0,'UI must target the actual created application ID').toBe(true);
  await page.goto(baseURL);await page.locator('#nick_name').fill(username);await page.locator('#password').fill(secret);await page.locator('button[type="submit"]').click();await page.waitForURL('**/#/**',{timeout:60000});
  async function envs(c){return (await api.get(`/console/teams/${team}/apps/${c.alias}/build_envs`,{params:{region_name:region}})).bean;}
  function runtime(c,env){const p=env.cnb_version_policy?.[c.language]?.[c.runtime];if(!p)throw Error('actual runtime policy missing for '+c.language);return p;}
  async function versions(c){return api.get(`/console/teams/${team}/apps/${c.alias}/version`,{params:{region_name:region,page_num:1,page_size:100}});}
  async function newFinishedBuild(c,old,success){
    const known=new Set((old.list??[]).map(row=>row.event_id??row.build_version));const deadline=Date.now()+25*60*1000;
    while(Date.now()<deadline){
      const data=await versions(c);const row=(data.list??[]).find(item=>!known.has(item.event_id??item.build_version));
      if(row&&['success','failure'].includes(row.status))save(c.name+'-'+c.phase+'-build-result.json',{event_id:row.event_id,build_version:row.build_version,actual_build_status:row.status,current_version_matched:data.bean?.current_version===row.build_version,git_commit:c.commit});
      if(row?.status==='failure'){if(success)throw Error('actual build failed: '+c.name);return row;}
      if(row?.status==='success'){
        if(!success)throw Error('expected business block unexpectedly built: '+c.name);
        if(data.bean?.current_version===row.build_version)return row;
      }
      await new Promise(resolve=>setTimeout(resolve,3000));
    }
    throw Error('new actual build/deployment result missing: '+c.name);
  }
  async function ui(c,selected,warning=false,saveForm=true){
    save('progress.json',{phase:c.phase??'before',operation:'UI-build-settings',component:c.name});
    const responses=[];
    const observe=response=>{if(new URL(response.url()).pathname.endsWith('/build_envs')&&['GET','PUT'].includes(response.request().method()))responses.push({method:response.request().method(),status:response.status()});};
    page.on('response',observe);
    try{
    await page.goto(`${baseURL}/#/team/${team}/region/${region}/apps/${groupId}/overview?type=components&componentID=${c.alias}&tab=advancedSettings&subTab=resource`);
    save('progress.json',{phase:c.phase??'before',operation:'UI-assert-build-settings',component:c.name});
    // The measured 6.12 page already opens this exact tab/menu from the URL.
    await expect(page.locator('.ant-tabs-tab-active').filter({hasText:/^(?:高级|Advanced(?: Settings)?)$/i})).toHaveCount(1,{timeout:60000});
    await expect(page.locator('.ant-menu-item-selected').filter({hasText:/^(?:构建源|Build Source)$/i})).toHaveCount(1,{timeout:60000});
    // The original failed-run screenshot shows this first-visit topology guide over the form.
    const guide=page.getByRole('dialog').filter({hasText:/组件节点|Component nodes?/i});
    if(await guide.isVisible()){
      await guide.getByRole('button',{name:/^(?:关闭|Close)$/i}).click();
      await expect(guide).toBeHidden({timeout:10000});
    }
    const radio=page.getByRole('radio',{name:new RegExp('^'+selected.replaceAll('.','\\.')+'(?:\\s|$)')});await expect(radio).toBeChecked({timeout:60000});
    const card=radio.locator('xpath=ancestor::*[contains(concat(" ",normalize-space(@class)," ")," ant-card ")][1]');
    if(warning){
      const alert=card.locator('.ant-alert-warning').filter({hasText:saveForm?c.saved:selected}).first();
      await expect(alert).toBeVisible();
      if(saveForm)await expect(alert).toContainText(selected);
      else await expect(alert).toContainText(/禁止|not allowed|not permitted/i);
    }
    if(c.marker==='new-default')await expect(card.getByText(/当前构建环境不支持已保存的版本|系统不会自动升级语言版本|\(不可用\)/)).toHaveCount(0);
    await page.screenshot({path:path.join(out,c.name+'-'+c.phase+'.png'),fullPage:true});
    if(saveForm){
      save('progress.json',{phase:c.phase??'before',operation:'UI-save-build-envs',component:c.name});
      const r=await boundary({phase:c.phase??'before',operation:'UI-save-build-envs',component:c.name},()=>Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname.endsWith('/build_envs')&&r.request().method()==='PUT',{timeout:60000}),
        (async()=>{
          await card.getByRole('button',{name:/确认|确定|保存|Save|Confirm/i}).last().click();
          const ok=page.locator('.ant-modal-confirm .ant-btn-primary');
          await expect(ok).toBeVisible({timeout:10000});await ok.click();
        })()
      ]).then(([response])=>response));
      expect(r.ok()).toBeTruthy();expect((await r.json()).code).toBe(200);
    }
    }finally{
      page.off('response',observe);
      try{
        const hash=new URL(page.url()).hash;const query=new URLSearchParams(hash.split('?')[1]??'');
        const route_kind=/\/create\/create-check\//.test(hash)?'create-check':/\/create\/create-setting\//.test(hash)?'create-setting':/\/create\/create-configPort\//.test(hash)?'create-configPort':/\/apps\/[^/?]+\/overview/.test(hash)?'app-overview':/login/.test(hash)?'login':'other';
        const active_tabs=await page.locator('.ant-tabs-tab-active').allTextContents();
        const active_menus=await page.locator('.ant-menu-item-selected').allTextContents();
        const source_heading_visible=await page.locator('.ant-card-head-title').filter({hasText:/构建参数|Build Parameters/i}).first().isVisible();
        const radios=await page.getByRole('radio').evaluateAll(items=>items.map(item=>({label:item.getAttribute('aria-label')||item.closest('label')?.textContent||'',checked:item.checked,disabled:item.disabled})));
        const component=await sources.getComponentDetail(c.alias);
        save(c.name+'-'+c.phase+'-ui-panel.json',buildPanelSummary({active_tabs,active_menus,source_heading_visible,radios,component,build_envs_http:responses,route_kind,tab:query.get('tab'),componentTab:query.get('componentTab'),subTab:query.get('subTab')}));
      }catch(error){save(c.name+'-'+c.phase+'-ui-panel.json',{metadata_capture_failed:true,error_type:['Error','TypeError','TimeoutError','ApiError'].includes(error.name)?error.name:'unknown'});}
    }
  }
  async function blocked(c,label){
    const old=await versions(c);
    let error;try{await api.post(`/console/teams/${team}/apps/${c.alias}/build`,{params:{region_name:region},json:{is_deploy:true}});}catch(e){error=e;}
    if(!error){
      const failure=await newFinishedBuild(c,old,false);
      const logs=(await api.get(`/console/teams/${team}/apps/${c.alias}/event_log`,{params:{region_name:region,event_id:failure.event_id}})).list;
      expect(businessReasonMatches(label,JSON.stringify(logs)),'new failure must have the expected business reason, not a network/runtime failure').toBe(true);
      save(c.name+'-'+label+'.json',{blocked:true,async_failure:true,event_id:failure.event_id,build_version:failure.build_version,reason_verified:true});
      return;
    }
    expect(error instanceof ApiError,'business rejection required; a network/timeout failure is not proof').toBeTruthy();
    const businessCode=Number(error.body?.code);expect((error.status>=400&&error.status<500)||(businessCode>=400&&businessCode<500),'explicit HTTP or envelope business rejection').toBeTruthy();
    const reason=String(error.body?.msg_show??error.body?.msg??error.message);expect(businessReasonMatches(label,reason),'explicit expected business reason required').toBe(true);
    save(c.name+'-'+label+'.json',{blocked:true,status:error.status,code:error.body?.code,reason_verified:true});
  }
  async function build(c){
    save('progress.json',{phase:c.phase,operation:'actual-build-and-run',component:c.name});
    const disk=fs.statfsSync(root);if(disk.bavail*disk.bsize<8*1024**3)throw Error('blocked_resources: fewer than 8GiB remain before '+c.name+' '+c.phase);
    const previous=await versions(c);
    // Let this real build finish before any other asynchronous component action.
    await boundary({phase:c.phase,operation:'actual-build-request',component:c.name,endpoint_pattern:'POST /console/teams/{team}/apps/{component}/build'},()=>components.build(c.alias,{lowResources:false}));
    save('progress.json',{phase:c.phase,operation:'actual-build-result',component:c.name});
    const actual=await newFinishedBuild(c,previous,true);
    save(c.name+'-'+c.phase+'-build-result.json',{event_id:actual.event_id,build_version:actual.build_version,actual_build_status:actual.status,current_version_matched:true,git_commit:c.commit});
    save('progress.json',{phase:c.phase,operation:'actual-runtime-ready',component:c.name});
    try{await boundary({phase:c.phase,operation:'actual-runtime-ready',component:c.name},()=>components.waitComponentStatus(groupId,c.name,['running','运行中'],25*60*1000));}
    catch(error){
      try{
        const command=(...args)=>shell(['docker','exec',process.env.UPGRADE_CONTAINER,'/bin/k3s','kubectl','--request-timeout=10s','-n','upgrade-ci',...args],20000);
        const pods=JSON.parse(command('get','pods','-l','name='+c.alias,'-o','json')).items.filter(p=>p.metadata.namespace==='upgrade-ci'&&p.metadata.labels?.name===c.alias);
        const logs=[];
        for(const pod of pods.slice(0,2))for(const previous of [true,false]){
          let text;try{text=command('logs',pod.metadata.name,'-c',c.name,'--tail=40','--limit-bytes=16384',...(previous?['--previous']:[]));}catch{}
          logs.push({stream:previous?'previous':'current',text});
        }
        save(c.name+'-'+c.phase+'-runtime-failure.json',runtimeFailureSummary(pods,logs));
      }catch{save(c.name+'-'+c.phase+'-runtime-failure.json',{diagnostic_only:true,evidence_unavailable:true});}
      throw error;
    }
    const detail=await sources.getComponentDetail(c.alias);
    if(c.phase==='before')c.service_id=detail.service_id;else expect(detail.service_id).toBe(c.service_id);
    const pods=JSON.parse(kc('-n','upgrade-ci','get','pods','-l','name='+c.alias,'-o','json')).items.filter(p=>!p.metadata.deletionTimestamp);
    expect(pods.length).toBeGreaterThan(0);const pod=pods.find(p=>p.status.containerStatuses?.every(x=>x.ready));expect(pod,'actual Ready application pod').toBeTruthy();
    save('progress.json',{phase:c.phase,operation:'actual-runtime-http',component:c.name});
    const body=shell(['docker','exec',process.env.UPGRADE_CONTAINER,'curl','--fail','--max-time','20','http://'+pod.status.podIP+':8080/']);expect(body).toContain('cnb-upgrade-accept');
    const runningVersion=body.replace('cnb-upgrade-accept','').trim().split(/\s+/)[0];expect(normalized(c.language,runningVersion)).toBe(c.effective??c.saved);
    save(c.name+'-'+c.phase+'-build.json',{service_id:detail.service_id,service_alias:c.alias,git_commit:c.commit,event_id:actual.event_id,build_version:actual.build_version,actual_build_status:actual.status,actual_response:body,pod_uid:pod.metadata.uid,images:pod.status.containerStatuses.map(x=>({image:x.image,imageID:x.imageID,ready:x.ready}))});
    save('progress.json',{phase:c.phase,operation:'actual-stop',component:c.name});await lifecycle.stop([detail.service_id]);
    await components.waitComponentStatus(groupId,c.name,['closed','stopped','已关闭','已停止'],180000);
  }
  async function create(def,name,version,marker='user',hard=false){
    const [language,lang,runtimeKey,key]=def, git=gitFixture(name,language,version,hard);
    const context={phase:'before',component:name};
    const alias=await boundary({...context,operation:'createSourceComponent',endpoint_pattern:'POST /console/teams/{team}/apps/source_code'},()=>sources.createSourceComponent({groupId,appName,componentName:name,gitUrl:git.url,codeVersion:git.ref,arch:architecture}));
    save(name+'-creation-contract.json',{return_type:typeof alias,nonempty_alias:typeof alias==='string'&&alias.length>0});
    expect(typeof alias,'fixed createSourceComponent return contract').toBe('string');
    expect(alias.length,'actual source component alias is required').toBeGreaterThan(0);
    save(name+'-git-transport.json',await boundary({...context,operation:'git-fixture-transport'},()=>probeFixture(git,process.env.SOURCE_HOST,process.env.UPGRADE_CONTAINER)));
    await boundary({...context,operation:'runCheck'},()=>components.runCheck(alias,10*60*1000));
    const c={language,lang,runtime:runtimeKey,key,name,alias,commit:git.commit,saved:version,marker,hard:hard||language==='dotnet',phase:'before'};
    const current=await boundary({...context,operation:'first-build-settings-get',endpoint_pattern:'GET /console/teams/{team}/apps/{component}/build_envs'},()=>envs(c));const clean=buildEnvs(current);
    const selected=Object.fromEntries(runtimeAliases[language].filter(alias=>alias===key||Object.hasOwn(clean,alias)).map(alias=>[alias,version]));
    await api.put(`/console/teams/${team}/apps/${alias}/build_envs`,{params:{region_name:region},json:{build_strategy:'cnb',build_env_dict:{...clean,...selected,CNB_RUNTIME_VERSION_SOURCE:marker}}});
    const observed=await envs(c);expect(observed.build_strategy).toBe('cnb');expect(String(observed[key])).toBe(version);save(name+'-before-settings.json',{...c,envs:observed});
    await finishCreation(c);
    return c;
  }
  async function finishCreation(c){
    const before=await sources.getComponentDetail(c.alias);
    save(c.name+'-creation-state.json',{before:buildPanelSummary({component:before}).component});
    if(before.create_status!=='complete'){
      expect(before.create_status,'source detection must finish before normal component registration').toBe('checked');
      await boundary({phase:c.phase??'before',component:c.name,operation:'finalize-source-component',endpoint_pattern:'POST /console/teams/{team}/apps/{component}/build'},()=>api.post(`/console/teams/${team}/apps/${c.alias}/build`,{params:{region_name:region},json:{is_deploy:false}}));
    }
    const after=await sources.getComponentDetail(c.alias);
    save(c.name+'-creation-state.json',{before:buildPanelSummary({component:before}).component,after:buildPanelSummary({component:after}).component,deployment_requested:false});
    expect(after.create_status,'normal source component registration must actually complete before UI settings').toBe('complete');
  }
  for(const def of definitions){
    if(def[0]==='php'&&architecture==='arm64'){gaps.push({language:'php',architecture,kind:'unsupported'});continue;}
    const rows=(await api.get(catalogPath,{params:{language:def[1],build_strategy:'cnb'}})).list;
    save(def[0]+'-baseline-catalog.json',rows);
    const eligible=rows.filter(r=>r.is_available!==false&&r.is_allowed!==false&&r.show!==false);
    const defaults=eligible.filter(r=>r.first_choice===true||r.first_choice===1);expect(defaults.length,'exact actual baseline default').toBe(1);
    const version=normalized(def[0],defaults[0].version);
    const c=await create(def,def[0]+'-existing',version);await ui(c,version);await build(c);cases.push(c);
    if(def[0]==='java'){
      expect(eligible.some(row=>normalized('java',row.version)==='8'),'real 6.12 baseline must allow JDK8').toBeTruthy();
      const automatic=await create(def,'java-default-origin','8','default');await ui(automatic,'8');await build(automatic);cases.push(automatic);
    }
    if(def[0]==='nodejs'){
      const old=eligible.map(r=>normalized('nodejs',r.version)).sort((a,b)=>a.localeCompare(b,undefined,{numeric:true}))[0];
      const legacy=await create(def,'node-old',old,'default');await build(legacy);cases.push(legacy);
      const hard=await create(def,'node-project-hard',old,'user',true);await build(hard);cases.push(hard);
    }
  }
  // Capture persisted parameters only after the baseline UI round-trip/builds.
  for(const c of cases){c.beforeSettings=await envs(c);save(c.name+'-before-settings.json',{...c,envs:c.beforeSettings});}
  // This is a disposable cluster: exercise a real existing administrator denial.
  const javaDefinition=definitions.find(def=>def[0]==='java');
  const javaRows=(await api.get(catalogPath,{params:{language:javaDefinition[1],build_strategy:'cnb'}})).list;
  const unused=javaRows.find(row=>![...cases.filter(c=>c.language==='java').map(c=>c.saved)].includes(normalized('java',row.version))&&!row.first_choice&&row.is_allowed!==false);
  expect(unused,'a non-fixture baseline version is needed to verify administrator denial persistence').toBeTruthy();
  save('progress.json',{phase:'before',operation:'administrator-policy'});
  await api.put(catalogPath,{json:{language:javaDefinition[1],version:unused.version,show:unused.show,first_choice:false,build_strategy:'cnb',is_allowed:false}});
  for(const def of definitions)baselineCatalogs.set(def[0],(await api.get(catalogPath,{params:{language:def[1],build_strategy:'cnb'}})).list);
  save('baseline-admin-policy.json',Object.fromEntries(baselineCatalogs));
  save('baseline-components.json',{cases,unsupported:gaps});
  // This is the existing product upgrade API. Reuse the installation and data.
  save('progress.json',{phase:'upgrade',operation:'official-console-update-five-roles'});
  const upgrade=await api.post('/console/update',{json:candidate});save('upgrade-response.json',upgrade);
  for(const part of Object.values(upgrade.bean??{})){const errors=Array.isArray(part)?part:part?.bean;if(Array.isArray(errors))expect(errors,'official upgrade API per-region error list').toEqual([]);}
  save('progress.json',{phase:'upgrade',operation:'candidate-console-version'});
  const deadline=Date.now()+25*60*1000;let upgraded=false;
  while(Date.now()<deadline){try{const r=await request.get(baseURL+'/console/config/info');const value=(await r.json()).data.bean.version.value;if(value.startsWith('v6.13.0')){upgraded=true;break;}}catch{}await new Promise(r=>setTimeout(r,10000));}
  expect(upgraded,'candidate Console must actually serve 6.13').toBeTruthy();await api.login(username,secret);
  save('progress.json',{phase:'upgrade',operation:'candidate-image-verification'});shell(['python3',path.join(root,'harness/runner.py'),'verify-images']);
  expect(JSON.parse(kc('get','ns','rbd-system','-o','json')).metadata.uid).toBe(install.rbd_system_uid);
  for(const def of definitions){
    save('progress.json',{phase:'upgrade',operation:'candidate-catalog'});
    const current=(await api.get(catalogPath,{params:{language:def[1],build_strategy:'cnb'}})).list;
    const old=baselineCatalogs.get(def[0]);expect(changedCatalogPolicy(old,current),'existing administrator Show/IsAllowed changed').toEqual([]);
    const oldKeys=new Set(old.map(row=>String(row.version)));
    for(const row of current.filter(row=>row.system&&!oldKeys.has(String(row.version))&&row.is_available!==false)){
      expect(row.is_allowed,'fresh release seed unexpectedly disabled (inspect old-pod restart evidence)').toBe(true);
      expect(row.show??row.is_show,'fresh release seed unexpectedly hidden').toBe(true);
    }
    save(def[0]+'-after-catalog.json',current);
  }
  if(architecture==='arm64'){
    const php=(await api.get(catalogPath,{params:{language:'php',build_strategy:'cnb'}})).list;
    save('php-arm-capability.json',php);
    expect(php.some(r=>Array.isArray(r.supported_architectures)&&r.supported_architectures.includes('amd64')&&!r.supported_architectures.includes('arm64'))).toBeTruthy();
    expect(php.some(r=>r.is_available!==false&&r.supported_architectures?.includes('arm64'))).toBeFalsy();
  }
  const results=[];
  for(const c of cases){
    c.phase='after';const after=await envs(c), p=runtime(c,after), expected=expectedVersion(c.saved,p,architecture,c.hard);
    save(c.name+'-after-settings.json',{saved:c.saved,source:c.marker,expected,envs:after});
    if(expected.kind==='unsupported'){gaps.push({language:c.language,architecture,kind:'unexpected-unsupported'});throw Error('previously supported language became unsupported');}
    if(expected.kind==='blocked'){await blocked(c,expected.reason);results.push({...c,expected});continue;}
    c.effective=expected.version;expect(String(after[c.key])).toBe(expected.version);expect(p.runtime_state).toBe('verified');expect(p.runtime_identity).toBeTruthy();
    expect(changedParameters(c.beforeSettings,after,c.language),'upgrade changed non-runtime build settings or provenance').toEqual([]);
    if(c.name==='java-default-origin')expect(p.default_version,'JDK8 fixture must differ from the current default').not.toBe(c.saved);
    await ui(c,expected.version,expected.kind==='fallback');const persisted=await envs(c);expect(String(persisted[c.key])).toBe(expected.version);
    expect(changedParameters(c.beforeSettings,persisted,c.language),'read/edit/save lost baseline parameters').toEqual([]);
    await build(c);results.push({...c,expected});
  }
  // Reproduce the original regression without pre-writing a language version:
  // detection, the first build-settings response and the first UI render must
  // all use the candidate's actual allowed default for a newly created app.
  const freshDefinition=definitions.find(def=>def[0]==='nodejs');
  const [freshLanguage,freshLang,freshRuntime,freshKey]=freshDefinition;
  const freshName='node-after-upgrade', freshGit=gitFixture(freshName,freshLanguage,'',false);
  save('progress.json',{phase:'after-new',operation:'fresh-default-create',component:freshName});
  const freshAlias=await sources.createSourceComponent({groupId,appName,componentName:freshName,gitUrl:freshGit.url,codeVersion:freshGit.ref,arch:architecture});
  await components.runCheck(freshAlias,10*60*1000);
  const fresh={language:freshLanguage,lang:freshLang,runtime:freshRuntime,key:freshKey,name:freshName,alias:freshAlias,commit:freshGit.commit,marker:'new-default',hard:false,phase:'after-new'};
  const freshSettings=await envs(fresh), freshPolicy=runtime(fresh,freshSettings);
  expect(freshSettings.build_strategy).toBe('cnb');
  expect(freshPolicy.runtime_state).toBe('verified');expect(freshPolicy.runtime_identity).toBeTruthy();
  expect(freshPolicy.supported_architectures).toContain(architecture);
  fresh.saved=freshPolicy.default_version;expect(typeof fresh.saved).toBe('string');expect(fresh.saved).not.toBe('');
  expect(freshPolicy.available_versions).toContain(fresh.saved);expect(freshPolicy.allowed_versions).toContain(fresh.saved);
  expect(String(freshSettings[freshKey]),'new creation must start with the actual allowed default before any settings PUT').toBe(fresh.saved);
  await finishCreation(fresh);
  fresh.service_id=(await sources.getComponentDetail(freshAlias)).service_id;expect(fresh.service_id).toBeTruthy();
  save(freshName+'-initial-settings.json',{...fresh,envs:freshSettings});
  await ui(fresh,fresh.saved);
  const freshPersisted=await envs(fresh);expect(String(freshPersisted[freshKey])).toBe(fresh.saved);
  expect(changedParameters(freshSettings,freshPersisted,fresh.language),'first UI save changed new-app build parameters').toEqual([]);
  save(freshName+'-saved-settings.json',{...fresh,envs:freshPersisted});
  await build(fresh);results.push({...fresh,expected:{kind:'fresh-default',version:fresh.saved}});
  // Disable the exact saved Node version through the existing administrator API.
  const node=cases.find(c=>c.name==='nodejs-existing'), current=await envs(node), policy=runtime(node,current), selected=String(current[node.key]);
  save('progress.json',{phase:'after',operation:'administrator-policy',component:node.name});
  const rows=(await api.get(catalogPath,{params:{language:node.lang,build_strategy:'cnb'}})).list;
  const row=rows.find(r=>normalized('nodejs',r.version)===selected);expect(row).toBeTruthy();
  try{
    await api.put(catalogPath,{json:{language:node.lang,version:row.version,show:true,first_choice:false,build_strategy:'cnb',is_allowed:false}});
    const denied=runtime(node,await envs(node));expect(denied.allowed_versions).not.toContain(selected);await blocked(node,'administrator-disabled');
    await ui(node,selected,true,false);await expect(page.getByRole('radio',{name:new RegExp('^'+selected.replaceAll('.','\\.'))}).first()).toBeDisabled();
  }finally{await api.put(catalogPath,{json:{language:node.lang,version:row.version,show:row.show,first_choice:row.first_choice,build_strategy:'cnb',is_allowed:row.is_allowed!==false}});}
  const retired=results.find(r=>r.language==='nodejs'&&r.expected.kind==='fallback');
  if(!retired) gaps.push({case:'removed-version-and-project-constraint',kind:'not_exercised',reason:'actual baseline/candidate Node catalogs had no removed saved version'});
  else expect(results.find(r=>r.name==='node-project-hard')?.expected.kind).toBe('blocked');
  const builds=results.filter(r=>['retained','fallback'].includes(r.expected.kind)).map(r=>r.language);
  const required=definitions.map(d=>d[0]).filter(l=>!(l==='php'&&architecture==='arm64'));
  expect(required.filter(l=>!builds.includes(l)),'each supported language needs an actual after-upgrade successful build').toEqual([]);
  if(!results.some(r=>r.marker==='default'&&r.expected.kind==='retained'))gaps.push({case:'saved-default-origin-retained',kind:'not_exercised'});
  const complete=gaps.every(g=>g.kind==='unsupported');
  save('result.json',{actual_upgrade_executed:true,complete,baseline:install.standalone,candidate,architecture,results,coverage_gaps:gaps,notifications_sent:false});
  expect(complete,'unexercised upgrade scenarios remain incomplete').toBeTruthy();
});

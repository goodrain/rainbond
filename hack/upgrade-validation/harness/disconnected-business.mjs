// Public orchestration imports only the five private helpers pinned by prepare_private.py.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFileSync, spawn } from 'node:child_process';

export const MARKER = 'rainbond-offline-dependency-1.0.0';
const definitions = {
  npm: ['nodejs','nodejs','nodejs','CNB_NODE_VERSION'], pip: ['python','python','cpython','BP_CPYTHON_VERSION'],
  go: ['golang','golang','go','BP_GO_VERSION'], maven: ['java','java','jdk','BP_JVM_VERSION'],
  nuget: ['dotnet','dotnet','framework','BP_DOTNET_FRAMEWORK_VERSION'], composer: ['php','php','php','BP_PHP_VERSION']
};
export function ensure(condition, reason) { if (!condition) throw Error(reason); }
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
export function imageDigest(value) { return String(value ?? '').match(/sha256:[a-f0-9]{64}$/)?.[0] ?? ''; }
export function runtimeMatches(language, requested, actual) {
  let left = String(requested).match(/\d+(?:\.\d+)*/)?.[0], right = String(actual).match(/\d+(?:\.\d+)*/)?.[0];
  if (!left || !right) return false;
  if (language === 'java') { left = left.startsWith('1.') ? left.split('.')[1] : left.split('.')[0]; right = right.startsWith('1.') ? right.split('.')[1] : right.split('.')[0]; }
  return right === left || right.startsWith(left + '.');
}
export function selectRuntimeVersion(policy,language,requested,probeExpected) {
  const choices=policy.available_versions.filter(value=>policy.allowed_versions.includes(value));
  if(!requested&&!probeExpected){ensure(choices.includes(policy.default_version),'actual allowed default required');return policy.default_version;}
  const compatible=value=>(!requested||runtimeMatches(language,requested,value)||runtimeMatches(language,value,requested))
    &&(!probeExpected||runtimeMatches(language,value,probeExpected));
  if(choices.includes(requested)){ensure(compatible(requested),'requested selection contradicts the expected compiler');return requested;}
  const matching=choices.filter(compatible).sort((a,b)=>String(b).length-String(a).length);
  ensure(matching.length&&(!matching[1]||matching[0].length!==matching[1].length),'explicit requested runtime is ambiguous or unavailable');return matching[0];
}
export function verifyRuntimeResponse(component,body) {
  ensure(body.startsWith(MARKER+' runtime='),'actual dependency marker or runtime probe missing');
  const runtime=body.slice((MARKER+' runtime=').length).trim().split(/\s+/)[0];
  const compiler=body.match(/\bcompiler=([0-9][0-9.]*)/)?.[1]??null;
  if(component.fixture!=='dockerfile') {
    ensure(runtimeMatches(component.language,component.version,runtime),'actual app runtime differs from selected framework');
    if(component.probeExpected)ensure(runtimeMatches(component.language,component.probeExpected,component.language==='dotnet'?compiler:runtime),
      'actual compiler/runtime differs from the signed probe');
  }
  return {runtime,compiler};
}
const shell = argv => execFileSync(argv[0], argv.slice(1), {encoding:'utf8',timeout:180000,stdio:['ignore','pipe','pipe']}).trim();
export const kc = (context,...args) => shell(['sudo','-n','/var/lib/rancher/rke2/bin/kubectl','--kubeconfig',context.kubeconfig,...args]);
const save = (context, name, value) => fs.writeFileSync(path.join(context.output,name),JSON.stringify(value,null,2)+'\n');
const hash = value => crypto.createHash('sha256').update(value).digest('hex');
const validName = name => typeof name === 'string' && /^[a-z0-9][a-z0-9-]{1,48}$/.test(name);

function safeEnvironment() {
  const env = Object.fromEntries(['PATH','LANG','LC_ALL','TMPDIR'].filter(key=>process.env[key]).map(key=>[key,process.env[key]]));
  return {...env,GIT_CONFIG_GLOBAL:'/dev/null',GIT_CONFIG_NOSYSTEM:'1',GIT_TERMINAL_PROMPT:'0',
    GIT_AUTHOR_NAME:'offline-acceptance',GIT_COMMITTER_NAME:'offline-acceptance',GIT_AUTHOR_EMAIL:'fixture@example.invalid',GIT_COMMITTER_EMAIL:'fixture@example.invalid'};
}
function git(cwd,...args) { return execFileSync('git',['--no-replace-objects','-c','core.hooksPath=/dev/null',...args],{cwd,env:safeEnvironment(),encoding:'utf8',stdio:['ignore','pipe','pipe']}).trim(); }
function filesBelow(root) {
  const files=[];
  for(const entry of fs.readdirSync(root,{withFileTypes:true})) {
    const target=path.join(root,entry.name);
    ensure(!entry.isSymbolicLink(),'linked source fixture rejected');
    if(entry.isDirectory())files.push(...filesBelow(target));else {ensure(entry.isFile(),'special source fixture rejected');files.push(target);}
  }
  return files;
}
function defaultVersion(snapshot,language) {
  const defaults=(snapshot.languages?.[language]??[]).filter(row=>row.default===true);
  ensure(defaults.length===1,'one actual signed runtime default required');return defaults[0].version;
}
export function makeFixtureSource(context,key,name,options={}) {
  ensure(validName(name) && (Object.hasOwn(definitions,key)||key==='dockerfile'),'invalid fixture identity');
  const root=path.join(context.private_root,'sources'), work=path.join(root,name+'-work'), bare=path.join(root,name+'.git');
  ensure(!fs.existsSync(work)&&!fs.existsSync(bare),'fresh source repository required');fs.mkdirSync(work);
  const files={};
  if(key==='dockerfile') {
    ensure(/^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$/.test(options.baseImage),'actual pushed base image digest required');
    files.Dockerfile=`FROM ${options.baseImage}\nLABEL rainbond.offline.acceptance="buildkit"\n`;
  } else {
    const sample=path.join(context.fixture_root,'samples',key);
    for(const filename of filesBelow(sample))files[path.relative(sample,filename)]=fs.readFileSync(filename,'utf8').replaceAll('@MIRROR@',context.mirror_url);
    if(key==='npm') {
      files['index.js']=files['index.js'].replace("const marker = require('offline-fixture');", "const marker = require('offline-fixture') + ' runtime=' + process.version;");
      files['.npmrc']=`registry=${context.mirror_url}/npm/\naudit=false\nfund=false\n`;
    }
    if(key==='pip') {
      files['main.py']=files['main.py'].replace('from offline_fixture import MARKER','from offline_fixture import MARKER as FIXTURE_MARKER\nimport sys\nfrom pathlib import Path\nMARKER = FIXTURE_MARKER + " runtime=" + sys.version.split()[0]');
      files['main.py']=files['main.py'].replace('self.wfile.write(MARKER.encode())','self.wfile.write((Path("/acceptance-data/watermark").read_text() if self.path == "/watermark" else MARKER).encode())');
    }
    if(key==='go')files['main.go']=files['main.go'].replace('"os"','"os"\n "runtime"').replaceAll('marker.Value','(marker.Value + " runtime=" + runtime.Version())');
    if(key==='maven') {
      files['src/main/java/Main.java']=files['src/main/java/Main.java'].replace('marker = java.util.Arrays.copyOf(data, count);','marker = (new String(data, 0, count, StandardCharsets.UTF_8) + " runtime=" + System.getProperty("java.version")).getBytes(StandardCharsets.UTF_8);');
      files['settings.xml']=`<settings><mirrors><mirror><id>acceptance-internal</id><mirrorOf>*</mirrorOf><url>${context.mirror_url}/maven/</url></mirror></mirrors></settings>`;
      files['.mvn/maven.config']='--settings\nsettings.xml\n';
    }
    if(key==='nuget') {
      const version=options.version??defaultVersion(context.runtime_snapshot,'dotnet'), major=String(version).match(/\d+/)?.[0];
      ensure(/^(8|9|10)$/.test(major),'reviewed .NET framework required');
      files['probe.csproj']=files['probe.csproj'].replace('net8.0',`net${major}.0`);
      files['probe.csproj']=files['probe.csproj'].replace('</Project>','<ItemGroup><AssemblyMetadata Include="Acceptance.CompilerSDK" Value="$(NETCoreSdkVersion)"/></ItemGroup></Project>');
      const sdk='System.Linq.Enumerable.Single(System.Reflection.CustomAttributeExtensions.GetCustomAttributes<System.Reflection.AssemblyMetadataAttribute>(System.Reflection.Assembly.GetExecutingAssembly()), attribute => attribute.Key == "Acceptance.CompilerSDK").Value';
      files['Program.cs']=files['Program.cs'].replaceAll('OfflineFixture.Marker',`(OfflineFixture.Marker + " runtime=" + System.Environment.Version.ToString() + " compiler=" + ${sdk})`);
      files['NuGet.Config']=`<configuration><packageSources><clear/><add key="internal" value="${context.mirror_url}/nuget/index.json" allowInsecureConnections="true"/></packageSources></configuration>`;
    }
    if(key==='composer')files['main.php']=files['main.php'].replace('echo offline_fixture_marker(), "\\n";', 'echo offline_fixture_marker(), " runtime=", PHP_VERSION, "\\n";');
  }
  for(const [filename,body] of Object.entries(files)){const target=path.join(work,filename);fs.mkdirSync(path.dirname(target),{recursive:true});fs.writeFileSync(target,body);}
  git(work,'init','--initial-branch=main');git(work,'add','.');git(work,'commit','-m','test: disconnected source fixture');
  const commit=git(work,'rev-parse','HEAD'), tag='accept-'+commit.slice(0,16);git(work,'tag',tag);git(work,'clone','--bare',work,bare);
  const source={url:context.source_origin+'/'+name+'.git',ref:'tag:'+tag,commit,repository_name:name,local_bare:bare,
    source_files:Object.fromEntries(Object.entries(files).map(([file,body])=>[file,hash(body)])),
    gate_file:path.join(context.git_gate_root,name+'.json'),observation_file:path.join(context.git_observations_root,name+'.json')};
  context.sources[key]=source;
  if(context.context_file)fs.writeFileSync(context.context_file,JSON.stringify(context),{mode:0o600});
  save(context,name+'-source.json',{...source,local_bare:undefined,gate_file:undefined,observation_file:undefined});return source;
}

export function makeAlias(context,source,name) {
  ensure(validName(name)&&source.local_bare?.startsWith(context.git_root+path.sep),'source alias must use this run repository');
  ensure(!fs.lstatSync(source.local_bare).isSymbolicLink()&&path.dirname(fs.realpathSync(source.local_bare))===fs.realpathSync(context.git_root),'linked or escaping source alias rejected');
  const bare=path.join(context.git_root,name+'.git');ensure(!fs.existsSync(bare),'fresh alias required');
  git(context.git_root,'clone','--bare',source.local_bare,bare);
  ensure(git(bare,'rev-parse',source.ref.replace('tag:','refs/tags/'))===source.commit,'alias source commit differs');
  return {...source,url:context.source_origin+'/'+name+'.git',local_bare:bare,repository_name:name,
    gate_file:path.join(context.git_gate_root,name+'.json'),observation_file:path.join(context.git_observations_root,name+'.json')};
}

export async function createSession(request,context) {
  const [{ApiClient},{AppsApi},{ComponentsApi},{SourceBuildApi},{LifecycleApi}] = await Promise.all([
    import('./api/client.ts'),import('./api/apps.api.ts'),import('./api/components.api.ts'),import('./api/source-build.api.ts'),import('./api/lifecycle.api.ts')]);
  const api=new ApiClient(request,context.console_url);let session;
  if(fs.existsSync(context.session_file)) {
    const info=fs.lstatSync(context.session_file);
    ensure(info.isFile()&&!info.isSymbolicLink()&&info.nlink===1&&(info.mode&0o777)===0o600,'private synthetic session permissions differ');
    session=JSON.parse(fs.readFileSync(context.session_file));await api.login(session.username,session.secret);
  } else {
    const suffix=crypto.randomBytes(6).toString('hex'), username='offline-'+suffix, secret=crypto.randomBytes(32).toString('base64url');
    const registration=await request.post(context.console_url+'/console/users/register',{data:{user_name:username,email:'offline-'+suffix+'@example.invalid',password:secret,password_repeat:secret,enter_name:'offline-acceptance'}});
    ensure(registration.ok(),'isolated registration failed');const account=(await registration.json()).data.bean;
    await api.login(username,secret);
    const region='rainbond', namespace='offline-'+suffix;
    const added=await api.post('/console/teams/add-teams',{json:{team_alias:namespace,namespace,useable_regions:region,bind_existing_namespace:false}});
    const team=added.bean.tenant_name??added.bean.team_name;ensure(team,'created team identity missing');
    const apps=new AppsApi(api,team,region),appName='offline-acceptance';await apps.createAppGroup(appName);const group=await apps.findAppGroupByName(appName);
    session={username,secret,team,namespace,region,enterprise_id:account.enterprise_id,appName,groupId:group.group_id??group.app_id};
    fs.writeFileSync(context.session_file,JSON.stringify(session),{mode:0o600,flag:'wx'});
  }
  return {...session,api,apps:new AppsApi(api,session.team,session.region),components:new ComponentsApi(api,session.team,session.region),
    sources:new SourceBuildApi(api,session.team,session.region),lifecycle:new LifecycleApi(api,session.team,session.region)};
}
export const getBuildSettings = async(session,c)=>(await session.api.get(`/console/teams/${session.team}/apps/${c.alias}/build_envs`,{params:{region_name:session.region}})).bean;
export const versions = (session,c)=>session.api.get(`/console/teams/${session.team}/apps/${c.alias}/version`,{params:{region_name:session.region,page_num:1,page_size:100}});
const identityText = value => typeof value==='string' && /^[A-Za-z0-9._-]{1,200}$/.test(value);
export function responseBuildIdentity(response,c) {
  const candidates=[response,response?.bean,response?.data,response?.data?.bean,response?.data?.data,response?.data?.data?.bean]
    .filter(value=>value&&typeof value==='object'&&!Array.isArray(value));
  const events=[...new Set(candidates.filter(value=>value.event_id!==undefined).map(value=>value.event_id))];
  ensure(events.every(identityText)&&events.length<=1,'build response event identity is ambiguous');
  if(!events.length)return null;
  const rows=candidates.filter(value=>value.event_id===events[0]);
  const builds=[...new Set(rows.flatMap(value=>[value.build_version,value.deploy_version]).filter(value=>value!==undefined))];
  ensure(builds.every(value=>typeof value==='string'&&/^[0-9]{1,32}$/.test(value))&&builds.length<=1,'build response version identity is ambiguous');
  ensure(rows.every(value=>value.service_id===undefined||value.service_id===c.service_id),'build response belongs to another component');
  return Object.freeze({service_id:c.service_id,event_id:events[0],build_version:builds[0]??null});
}
export function bindBuildIdentity(c,ticket,data) {
  ensure(ticket.service_id===c.service_id&&Array.isArray(data?.list),'scoped component version response required');
  ensure(!ticket.terminal_failure,'the original build request already failed');
  const rows=data.list;
  const valid=row=>identityText(row?.event_id)&&typeof row.build_version==='string'&&/^[0-9]{1,32}$/.test(row.build_version)
    &&(row.service_id===undefined||row.service_id===c.service_id);
  const hint=ticket.identity??ticket.response_identity;
  let selected;
  if(hint){
    ensure(hint.service_id===c.service_id,'locked build belongs to another component');
    const matches=rows.filter(row=>row.event_id===hint.event_id);
    ensure(matches.length<=1,'the original event appears more than once');
    if(!matches.length)return null;
    selected=matches[0];ensure(valid(selected),'original build version row is invalid');
    ensure(hint.build_version===null||hint.build_version===selected.build_version,'original event changed its build version');
    ensure(!rows.some(row=>row.build_version===selected.build_version&&row.event_id!==selected.event_id),'the original version belongs to another event');
  }else{
    const old=ticket.previous?.list??[];
    const knownEvents=new Set(old.map(row=>row.event_id)),knownVersions=new Set(old.map(row=>row.build_version));
    const added=rows.filter(row=>!knownEvents.has(row.event_id)||!knownVersions.has(row.build_version));
    ensure(added.length<=1,'more than one new build prevents exact request attribution');
    if(!added.length)return null;
    selected=added[0];ensure(valid(selected)&&!knownEvents.has(selected.event_id)&&!knownVersions.has(selected.build_version),'new build reused a previous event or version');
  }
  if(!ticket.identity)ticket.identity=Object.freeze({event_id:selected.event_id,build_version:selected.build_version,service_id:c.service_id});
  ensure(ticket.identity.event_id===selected.event_id&&ticket.identity.build_version===selected.build_version,'locked build identity drifted');
  if(selected.status==='failure'){ticket.terminal_failure=true;throw Error('the original source build failed');}
  return selected;
}
export async function createComponent(session,key,context,{name=key+'-'+crypto.randomBytes(4).toString('hex'),persistent=false,baseImage,version,probeExpected,source:fixedSource}={}) {
  ensure(validName(name),'safe component fixture name required');
  const source=fixedSource??makeFixtureSource(context,key,name,{baseImage,version:probeExpected??version});
  const alias=await session.sources.createSourceComponent({groupId:session.groupId,appName:session.appName,componentName:name,gitUrl:source.url,codeVersion:source.ref,arch:context.architecture});
  await session.components.runCheck(alias,10*60*1000);
  const c={fixture:key,name,alias,source,...(key==='dockerfile'?{}:{language:definitions[key][0],runtime:definitions[key][2],key:definitions[key][3]})};
  const settings=await getBuildSettings(session,c), clean={...(settings.build_env_dict??settings)};
  for(const key of ['build_env_dict','build_strategy','cnb_version_policy','runtime_info'])delete clean[key];
  if(key!=='dockerfile') {
    const policy=settings.cnb_version_policy?.[c.language]?.[c.runtime];
    ensure(policy?.runtime_state==='verified'&&policy.runtime_identity&&policy.supported_architectures?.includes(context.architecture),'actual verified runtime policy required');
    const selected=selectRuntimeVersion(policy,c.language,version,probeExpected);
    ensure(policy.available_versions.includes(selected)&&policy.allowed_versions.includes(selected),'actual allowed default required');
    ensure((context.runtime_snapshot.languages?.[c.language]??[]).some(row=>runtimeMatches(c.language,row.version,selected)||runtimeMatches(c.language,selected,row.version)),
      'actual selected policy version is absent from the signed active inventory');
    c.version=selected;c.probeExpected=probeExpected;
    c.runtime_identity=policy.runtime_identity;
    const buildEnv={...clean,[c.key]:selected,CNB_RUNTIME_VERSION_SOURCE:'user',NO_CACHE:'true',BUILD_NO_CACHE:'true',
      PIP_INDEX_URL:context.mirror_url+'/pip/simple/',PIP_EXTRA_INDEX_URL:'',PIP_TRUSTED_HOST:context.node_ip,
      GOPROXY:context.mirror_url+'/go',GOSUMDB:'off',GONOPROXY:'none',GOPRIVATE:'',CNB_NPM_REGISTRY:context.mirror_url+'/npm/'};
    await session.api.put(`/console/teams/${session.team}/apps/${alias}/build_envs`,{params:{region_name:session.region},json:{build_strategy:'cnb',build_env_dict:buildEnv}});
  } else await session.api.put(`/console/teams/${session.team}/apps/${alias}/build_envs`,{params:{region_name:session.region},json:{build_env_dict:{...clean,NO_CACHE:'true',BUILD_NO_CACHE:'true'}}});
  c.service_id=(await session.sources.getComponentDetail(alias)).service_id;ensure(c.service_id,'original component identity missing');
  if(persistent) {
    const options=await session.api.get(`/console/teams/${session.team}/apps/${alias}/volume-opts`,{params:{region_name:session.region}});
    const option=(options.list??[]).find(row=>['local-path','local','hostpath'].includes(row.volume_type));
    ensure(option,'an advertised local persistent volume provider is required');
    await session.api.post(`/console/teams/${session.team}/apps/${alias}/volumes`,{params:{region_name:session.region},json:{volume_name:'acceptance-data',volume_type:option.volume_type,volume_path:'/acceptance-data',volume_capacity:1,access_mode:'RWO'}});
    c.persistent=true;
  }
  return c;
}

const safeMirror = value => typeof value==='string'&&/^file:\/\/\.\.\/\.\.\/\.\.\/\.\.\/grdata\/cnb\/releases\/[a-f0-9]{64}\/(?:amd64|arm64)$/.test(value)?value:null;
export function redactPod(pod) {
  const statuses=Object.fromEntries([...(pod.status?.initContainerStatuses??[]),...(pod.status?.containerStatuses??[])].map(row=>[row.name,row]));
  const volumes=Object.fromEntries((pod.spec?.volumes??[]).map(volume=>[volume.name,volume]));
  const annotation=pod.metadata?.annotations?.['cnb-bp-dependency-mirror'];
  return {uid:pod.metadata?.uid,name:pod.metadata?.name,namespace:pod.metadata?.namespace,created:pod.metadata?.creationTimestamp,
    service:pod.metadata?.labels?.service,phase:pod.status?.phase,dependency_mirror_annotation:safeMirror(annotation),
    dependency_mirror_annotation_present:annotation!==undefined,
    containers:[...(pod.spec?.initContainers??[]),...(pod.spec?.containers??[])].map(row=>{
      const mirrors=(row.env??[]).filter(variable=>variable.name==='BP_DEPENDENCY_MIRROR');
      const platform=(row.args??[]).find(value=>typeof value==='string'&&value.startsWith('-platform='))?.slice(10);
      const projection=(row.volumeMounts??[]).some(mount=>mount.mountPath===platform&&(volumes[mount.name]?.projected?.sources??[]).some(source=>
        (source.downwardAPI?.items??[]).some(item=>item.path==='env/BP_DEPENDENCY_MIRROR'&&item.fieldRef?.fieldPath==="metadata.annotations['cnb-bp-dependency-mirror']")));
      const dependencyMounts=(row.volumeMounts??[]).filter(mount=>/^\/grdata\/cnb\/releases\//.test(mount.mountPath)).map(mount=>({
        mount_path:mount.mountPath,read_only:mount.readOnly===true,sub_path:mount.subPath??null,
        host_path:/^\/opt\/rainbond\/grdata\/cnb\/releases\/[a-f0-9]{64}\/(?:amd64|arm64)$/.test(volumes[mount.name]?.hostPath?.path??'')?volumes[mount.name].hostPath.path:null}));
      return {name:row.name,image:row.image,
      run_image:(row.args??[]).find(value=>typeof value==='string'&&value.startsWith('-run-image='))?.slice(11),
      skip_restore:(row.args??[]).includes('-skip-restore'),imageID:statuses[row.name]?.imageID,
      dependency_mirror_environment:mirrors.length===1?safeMirror(mirrors[0].value):null,
      dependency_mirror_environment_present:mirrors.length>0,platform_dependency_mirror_projection:projection,dependency_mounts:dependencyMounts,
      ready:statuses[row.name]?.ready===true,exit_code:statuses[row.name]?.state?.terminated?.exitCode};})};
}
export function parseWatchDocuments(buffer) {
  let depth=0,string=false,escaped=false,start=-1,consumed=0;const values=[];
  for(let index=0;index<buffer.length;index++){
    const char=buffer[index];
    if(start<0){if(/\s/.test(char)){consumed=index+1;continue;}ensure(char==='{','unexpected Kubernetes watch stream');start=index;}
    if(string){if(escaped)escaped=false;else if(char==='\\')escaped=true;else if(char==='"')string=false;}
    else if(char==='"')string=true;else if(char==='{')depth++;else if(char==='}')depth--;
    if(depth===0&&!string){values.push(JSON.parse(buffer.slice(start,index+1)));consumed=index+1;start=-1;}
  }
  return {values,rest:buffer.slice(consumed)};
}
export function observeBuildPods(context,service) {
  const observations=new Map();let failed=false,buffer='',stopping=false;
  const child=spawn('sudo',['-n','/var/lib/rancher/rke2/bin/kubectl','--kubeconfig',context.kubeconfig,'get','pods','-A','--watch','--output-watch-events','-o','json'],{env:safeEnvironment(),stdio:['ignore','pipe','pipe']});
  child.on('error',()=>{failed=true;});child.stderr.on('data',()=>{});
  child.on('exit',()=>{if(!stopping)failed=true;});
  child.stdout.on('data',chunk=>{
    buffer+=chunk.toString();if(buffer.length>16*1024**2){failed=true;child.kill();return;}
    try{const parsed=parseWatchDocuments(buffer);buffer=parsed.rest;
      for(const value of parsed.values){const pod=value.object??value;if(pod.metadata?.labels?.service===service)observations.set(pod.metadata.uid,redactPod(pod));}
      ensure(observations.size<=1024,'build observation count exceeded its bound');}
    catch{failed=true;child.kill();}
  });
  return {observations,get failed(){return failed;},stop:()=>{stopping=true;child.kill('SIGTERM');}};
}
export async function submitBuild(session,c,context) {
  ensure((await session.sources.getComponentDetail(c.alias)).service_id===c.service_id,'component identity changed before build submission');
  const previous=await versions(session,c),observer=observeBuildPods(context,c.service_id),started=Date.now();
  const ticket={previous,observer,started,service_id:c.service_id};
  try{
    const response=await session.components.build(c.alias,{lowResources:false});
    ticket.submission_responded=true;
    ticket.response_identity=responseBuildIdentity(response,c);
    const deadline=Date.now()+60000;
    while(Date.now()<deadline){if(bindBuildIdentity(c,ticket,await versions(session,c)))break;await pause(500);}
    ensure(ticket.identity,'the submitted build did not expose one exact event and version');
    await session.components.applyLowResources(c.alias,{cpu:100,memory:512});
    save(context,c.name+'-accepted-request.json',{request_identity:ticket.identity,identity_source:ticket.response_identity?'response-and-scoped-version':'first-unique-scoped-version'});
  }
  catch(error){observer.stop();save(context,c.name+'-request-failure.json',{request_identity:ticket.identity??null,
    submission_responded:ticket.submission_responded===true,terminal_failure:ticket.terminal_failure===true});throw error;}
  return ticket;
}
export async function waitBuildPod(session,c,ticket,context) {
  const deadline=Date.now()+20*60*1000;
  while(Date.now()<deadline){bindBuildIdentity(c,ticket,await versions(session,c));
    ensure(ticket.identity,'a running build requires the submitted event identity');
    const pods=[...ticket.observer.observations.values()].filter(p=>p.name===ticket.identity.service_id+'-'+ticket.identity.build_version&&p.phase==='Running'&&Date.parse(p.created)>=ticket.started-1000);
    ensure(!ticket.observer.failed,'actual build observation failed');if(pods.length)return pods[0];await pause(500);}
  throw Error('actual running build Pod not observed');
}
function observedDependencySelection(pod,container,snapshot) {
  const mirrors=[];
  if(container.dependency_mirror_environment_present){ensure(container.dependency_mirror_environment,'actual dependency environment is not a safe imported mirror');mirrors.push(container.dependency_mirror_environment);}
  if(container.platform_dependency_mirror_projection){ensure(pod.dependency_mirror_annotation_present&&pod.dependency_mirror_annotation,'actual projected dependency environment is absent');mirrors.push(pod.dependency_mirror_annotation);}
  ensure(mirrors.length&&new Set(mirrors).size===1,'actual dependency mirror is absent or ambiguous');
  const mirror=mirrors[0],parts=mirror.match(/^file:\/\/\.\.\/\.\.\/\.\.\/\.\.\/grdata\/cnb\/releases\/([a-f0-9]{64})\/(amd64|arm64)$/);
  ensure(parts&&parts[1]===snapshot.id&&parts[2]===snapshot.runtime_architecture
    &&snapshot.dependency_mirrors?.[parts[2]]===mirror,'actual dependency mirror belongs to another snapshot or architecture');
  const mounts=container.dependency_mounts??[],mount=mounts[0];
  ensure(mounts.length===1&&mount.read_only===true&&!mount.sub_path
    &&mount.mount_path==='/grdata/cnb/releases/'+parts[1]+'/'+parts[2]
    &&mount.host_path==='/opt/rainbond/grdata/cnb/releases/'+parts[1]+'/'+parts[2],
    'actual SDK volume must expose only the matching readonly snapshot directory');
  return {observed_snapshot_id:parts[1],observed_dependency_mirror:mirror,
    observed_dependency_mount:{mount_path:mount.mount_path,host_path:mount.host_path,read_only:mount.read_only,architecture:parts[2]}};
}
export function verifyBuildObservation(pods,c,snapshot,started,identity) {
  ensure(identity?.service_id===c.service_id&&identityText(identity.event_id)&&typeof identity.build_version==='string'&&/^[0-9]{1,32}$/.test(identity.build_version),
    'the original submitted event, version and component are required');
  const role=c.fixture==='dockerfile'?'buildkit':c.fixture==='composer'?'php_builder':'builder';
  const selected=c.fixture==='dockerfile'?snapshot.buildkit_config:snapshot.accepted_images[role];ensure(selected,'expected runtime role missing');
  const matchingPods=pods.filter(p=>p.name===identity.service_id+'-'+identity.build_version&&p.service===c.service_id&&Date.parse(p.created)>=started-1000);
  const matches=matchingPods.flatMap(p=>p.containers.map(container=>({...container,pod_uid:p.uid,pod_name:p.name})));
  const executed=matches.find(row=>(c.fixture==='dockerfile'?row.image===(selected.configured_reference??selected.reference):imageDigest(row.image)===imageDigest(selected.reference))
    &&selected.digests.includes(imageDigest(row.imageID))&&(row.exit_code===0||row.ready)&&(c.fixture==='dockerfile'||row.run_image));
  ensure(executed,'actual new builder/BuildKit Pod imageID did not match the frozen environment');
  let dependency={observed_snapshot_id:null,observed_dependency_mirror:null,observed_dependency_mount:null};
  if(c.fixture!=='dockerfile'){
    const run=snapshot.accepted_images[c.fixture==='composer'?'php_run':'run'];
    ensure(imageDigest(executed.run_image)===imageDigest(run.reference)&&executed.skip_restore,'actual lifecycle run image or cold-cache arguments differ');
    for(const pod of matchingPods)for(const container of pod.containers.filter(row=>row.run_image)){
      ensure(imageDigest(container.image)===imageDigest(selected.reference)&&imageDigest(container.run_image)===imageDigest(run.reference),
        'one attempt of the original request changed its builder or run image');
      const observed=observedDependencySelection(pod,container,snapshot);
      if(pod.uid===executed.pod_uid&&container.name===executed.name)dependency=observed;
    }
    ensure(dependency.observed_snapshot_id,'the executed lifecycle container has no original SDK observation');
  }
  const actualPod=matchingPods.find(pod=>pod.uid===executed.pod_uid);
  return {...executed,...dependency,observed_build_version:actualPod.name.slice(actualPod.service.length+1),observed_service_id:actualPod.service};
}
export async function waitBuild(session,c,ticket,context,{expectedSnapshot=context.runtime_snapshot}={}) {
  try {
    let actual;
    const deadline=Date.now()+25*60*1000;
    while(Date.now()<deadline){const data=await versions(session,c),row=bindBuildIdentity(c,ticket,data);
      if(row?.status==='success'&&data.bean?.current_version===ticket.identity.build_version){actual=row;break;}await pause(1500);}
    ensure(actual,'actual successful build/deployment result missing');
    await session.components.waitComponentStatus(session.groupId,c.name,['running','运行中'],25*60*1000);
    ensure((await session.sources.getComponentDetail(c.alias)).service_id===c.service_id,'component identity changed');
    ensure(!ticket.observer.failed,'the actual build observation stream was interrupted');
    const build=verifyBuildObservation([...ticket.observer.observations.values()],c,expectedSnapshot,ticket.started,ticket.identity);
    const pods=JSON.parse(kc(context,'-n',session.namespace,'get','pods','-l','name='+c.alias,'-o','json')).items.filter(row=>!row.metadata.deletionTimestamp);
    const pod=pods.find(row=>row.status?.containerStatuses?.length&&row.status.containerStatuses.every(state=>state.ready));ensure(pod,'actual Ready application Pod missing');
    const state=pod.status.containerStatuses[0],spec=pod.spec.containers.find(row=>row.name===state.name);
    ensure(imageDigest(state.imageID)&&Date.parse(pod.metadata.creationTimestamp)>=ticket.started-1000
      &&spec.image.split('@')[0].endsWith(':'+actual.build_version),'new application Pod did not pull the actual completed build version');
    const body=shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+pod.status.podIP+':8080/']);
    const probe=verifyRuntimeResponse(c,body);
    const image=JSON.parse(shell(['sudo','-n','/var/lib/rancher/rke2/bin/crictl','--runtime-endpoint','unix:///run/k3s/containerd/containerd.sock','inspecti',imageDigest(state.imageID)]));
    const repository=spec.image.split('@')[0].replace(/:[^/:]+$/,'');
    const pushed=(image.status?.repoDigests??[]).filter(reference=>reference.split('@')[0]===repository&&imageDigest(reference));
    ensure(pushed.length===1,'actual runtime must expose one pulled registry digest for the pushed application');
    const evidence={fixture:c.fixture,service_id:c.service_id,service_alias:c.alias,git_commit:c.source.commit,event_id:actual.event_id,
      build_version:actual.build_version,actual_build_status:actual.status,pod_uid:pod.metadata.uid,image:spec.image,imageID:state.imageID,
      actual_response:body,pushed_reference:pushed[0],dependency_marker_verified:true,runtime_version_verified:true,builder_run_verified:true,new_pod_pull_verified:true,
      request_identity:ticket.identity,snapshot_id:build.observed_snapshot_id,observed_snapshot_id:build.observed_snapshot_id,
      observed_dependency_mirror:build.observed_dependency_mirror,observed_dependency_mount:build.observed_dependency_mount,
      requested_snapshot_id:expectedSnapshot.id,runtime_identity:c.runtime_identity??null,selected_version:c.version??null,
      actual_runtime_version:probe.runtime,actual_compiler_version:probe.compiler,build_pod:build};
    save(context,c.name+'-build.json',evidence);return {...evidence,pod};
  } finally {
    ticket.observer.stop();
    save(context,c.name+'-build-observations.json',{service_id:c.service_id,requested_snapshot_id:expectedSnapshot.id,
      observer_failed:ticket.observer.failed,observed_pods:[...ticket.observer.observations.values()]});
  }
}
export async function buildComponent(session,c,context,options={}) {return waitBuild(session,c,await submitBuild(session,c,context),context,options);}

export async function verifyPersistence(session,c,built,context) {
  ensure(c.persistent,'actual persistent volume required');
  const container=built.pod.spec.containers[0], mount=(container.volumeMounts??[]).find(row=>row.mountPath==='/acceptance-data');
  const volume=built.pod.spec.volumes.find(row=>row.name===mount?.name);ensure(volume?.persistentVolumeClaim?.claimName,'application persistent PVC missing');
  const claim=volume.persistentVolumeClaim.claimName,pvc=JSON.parse(kc(context,'-n',session.namespace,'get','pvc',claim,'-o','json'));
  ensure(pvc.status.phase==='Bound','application PVC is not Bound');
  const watermark=crypto.randomBytes(32).toString('hex'),wanted=hash(watermark);
  kc(context,'-n',session.namespace,'exec',built.pod.metadata.name,'-c',container.name,'--','python','-c',`from pathlib import Path;Path('/acceptance-data/watermark').write_text('${watermark}')`);
  ensure(hash(shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+built.pod.status.podIP+':8080/watermark']))===wanted,'application did not read the written persistent data');
  kc(context,'-n',session.namespace,'delete','pod',built.pod.metadata.name,'--wait=true');
  const deadline=Date.now()+5*60*1000;let replacement;
  while(Date.now()<deadline){const pods=JSON.parse(kc(context,'-n',session.namespace,'get','pods','-l','name='+c.alias,'-o','json')).items;
    replacement=pods.find(row=>row.metadata.uid!==built.pod.metadata.uid&&!row.metadata.deletionTimestamp&&row.status?.containerStatuses?.length&&row.status.containerStatuses.every(state=>state.ready));if(replacement)break;await pause(1500);}
  ensure(replacement?.status?.podIP,'replacement application Pod did not become Ready');
  const after=JSON.parse(kc(context,'-n',session.namespace,'get','pvc',claim,'-o','json'));
  ensure(after.metadata.uid===pvc.metadata.uid,'persistent volume claim identity changed');
  ensure(hash(shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+replacement.status.podIP+':8080/watermark']))===wanted,'persistent data was lost after real Pod replacement');
  ensure((await session.sources.getComponentDetail(c.alias)).service_id===c.service_id,'persistent component identity changed');
  const result={operation:'workload-pod-replacement',platform_upgrade_exercised:false,same_service_id:true,same_pvc_uid:true,same_data_sha256:true,service_id:c.service_id,pvc_uid:pvc.metadata.uid,data_sha256:wanted,
    previous_pod_uid:built.pod.metadata.uid,replacement_pod_uid:replacement.metadata.uid};save(context,'persistent-component.json',result);return result;
}

if(process.env.BUSINESS_RUN_MODE==='business') {
  const {test}=await import('@playwright/test');
  test('real disconnected language dependencies build, push, pull and serve HTTP',async({request})=>{
    const context=JSON.parse(fs.readFileSync(process.env.BUSINESS_CONTEXT)),session=await createSession(request,context),results=[];let persistence,python;
    for(const key of Object.keys(definitions).filter(key=>!(key==='composer'&&context.architecture==='arm64'))) {
      const c=await createComponent(session,key,context,{persistent:key==='pip'}),built=await buildComponent(session,c,context);
      results.push({...built,pod:undefined});
      if(key==='pip'){persistence=await verifyPersistence(session,c,built,context);python={c,built};}
      else {await session.lifecycle.stop([c.service_id]);await session.components.waitComponentStatus(session.groupId,c.name,['closed','stopped','已关闭','已停止'],180000);}
    }
    const baseImage=python.built.pushed_reference,docker=await createComponent(session,'dockerfile',context,{baseImage});
    const built=await buildComponent(session,docker,context);
    const retained=JSON.parse(kc(context,'-n',session.namespace,'get','pods','-l','name='+python.c.alias,'-o','json')).items
      .filter(pod=>!pod.metadata.deletionTimestamp&&pod.status?.containerStatuses?.length&&pod.status.containerStatuses.every(state=>state.ready));
    ensure(retained.length===1&&hash(shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+retained[0].status.podIP+':8080/watermark']))===persistence.data_sha256,
      'the retained data component must remain Running after all business builds');
    const networkProbe={namespace:session.namespace,service_id:python.c.service_id,service_alias:python.c.alias,
      container_name:retained[0].spec.containers[0].name,ready_pod_uid:retained[0].metadata.uid,ready_pod_name:retained[0].metadata.name};
    const value={schema_version:1,kind:'rainbond-disconnected-business',architecture:context.architecture,complete:true,
      source_build_push_pull_http_passed:true,persistent_data_preserved:true,results,persistence,network_probe:networkProbe,
      buildkit:{actual_pod_verified:true,app_http_verified:true,...built,pod:undefined}};
    save(context,'business-result.json',value);
  });
}

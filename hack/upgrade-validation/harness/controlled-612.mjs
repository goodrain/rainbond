// The sole actor for a disposable official612 instance. No queue endpoint exists here.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {execFileSync,spawn} from 'node:child_process';
import {createSession,submitBuild,versions,kc,ensure,imageDigest,parseWatchDocuments} from './disconnected-business.mjs';

const ROLES=['rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'];
const MARKER='rainbond-controlled612-python';
const sha=value=>crypto.createHash('sha256').update(value).digest('hex');
const publicApp=({image_pull_secrets,...value})=>value;
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const exactTriple=row=>row&&Object.keys(row).sort().join()===['event_id','service_id','build_version'].sort().join()
  &&['event_id','service_id','build_version'].every(name=>typeof row[name]==='string'&&row[name]);
export function bindAcceptedRequest(identity,request){
  ensure(exactTriple(identity)&&request&&Object.keys(request).sort().join()===['request_kind','source_commit','submitted_at_ms'].sort().join()
    &&request.request_kind==='source-build'&&/^[a-f0-9]{40}$/.test(request.source_commit??'')
    &&Number.isSafeInteger(request.submitted_at_ms)&&request.submitted_at_ms>0,'original POST identity and initial source request required');
  return Object.freeze({...identity,...request});
}
export function sealAcceptedRequests(requests,sealed_at_ms){
  ensure(Array.isArray(requests)&&requests.length&&Number.isSafeInteger(sealed_at_ms)&&sealed_at_ms>0
    &&requests.every(row=>Number.isSafeInteger(row.submitted_at_ms)&&row.submitted_at_ms>0&&row.submitted_at_ms<=sealed_at_ms),
    'the finite accepted ledger must seal after every initial request');
  return Object.freeze({sealed_at_ms,requests:Object.freeze(requests.map(row=>Object.freeze({...row})))});
}
export function renderSourceDockerfile(template,reference){
  ensure(typeof template==='string'&&template.split('@@APP_BASE@@').length===2&&!template.replace('@@APP_BASE@@','').includes('@@')
    &&template.split('\n')[0]==='FROM @@APP_BASE@@'&&(template.match(/^[ \t]*FROM[ \t]+/gim)??[]).length===1,'one candidate-owned app-base FROM token required');
  ensure(typeof reference==='string'&&/^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}$/.test(reference),'independently locked Python base required');
  return template.replace('@@APP_BASE@@',reference);
}
export function dockerfileBuildFacts(pod,inventory,identity){
  ensure(pod.metadata?.name===identity.service_id+'-'+identity.build_version&&pod.metadata?.labels?.service===identity.service_id
    &&typeof pod.metadata?.uid==='string'&&pod.metadata.uid&&pod.status?.phase==='Succeeded','the actual terminal Dockerfile Pod must belong to the original request');
  const containers=(pod.spec?.containers??[]).filter(row=>row.image===inventory.configured_reference);
  ensure(containers.length===1,'one actual configured BuildKit container required');const container=containers[0],args=container.args??[];
  const options=name=>args.flatMap((arg,index)=>arg===name?[args[index+1]]:arg.startsWith(name+'=')?[arg.slice(name.length+1)]:[]);
  const frontend=options('--frontend'),local=options('--local'),filename=options('--opt').filter(value=>value?.startsWith('filename=')).map(value=>value.slice(9));
  const contexts=local.filter(value=>value?.startsWith('context=')).map(value=>value.slice(8));
  const dockerfiles=local.filter(value=>value?.startsWith('dockerfile=')).map(value=>value.slice(11));
  const status=(pod.status.containerStatuses??[]).find(row=>row.name===container.name);
  ensure(frontend.length===1&&frontend[0]==='dockerfile.v0'&&contexts.length===1&&dockerfiles.length===1&&contexts[0]===dockerfiles[0]
    &&/^\/[A-Za-z0-9_./-]+$/.test(contexts[0])&&!contexts[0].split('/').includes('..')
    &&filename.length<=1&&(!filename.length||['Dockerfile','./Dockerfile'].includes(filename[0]))
    &&status?.state?.terminated?.exitCode===0&&inventory.digests.includes(imageDigest(status.imageID))
    &&typeof status.containerID==='string'&&/^[a-z][a-z0-9+.-]*:\/\/\S+$/.test(status.containerID)
    &&Number.isSafeInteger(Date.parse(status.state.terminated.finishedAt))&&Date.parse(status.state.terminated.finishedAt)>0,
    'actual BuildKit frontend, root Dockerfile path, successful exit and native imageID required');
  return {request_identity:{...identity},actual_build_pod_uid:pod.metadata.uid,frontend:frontend[0],dockerfile_filename:filename[0]??'Dockerfile',
    context_path:contexts[0],dockerfile_context_path:dockerfiles[0],configured_reference:container.image,imageID:status.imageID,
    container_id:status.containerID,finished_at_ms:Date.parse(status.state.terminated.finishedAt)};
}
function observeDockerfilePods(context,service){
  const pods=new Map();let failed=false,stopping=false,buffer='';
  const child=spawn('sudo',['-n','/var/lib/rancher/rke2/bin/kubectl','--kubeconfig',context.kubeconfig,'get','pods','-A','--watch','--output-watch-events','-o','json'],
    {env:{PATH:process.env.PATH,LANG:'C.UTF-8'},stdio:['ignore','pipe','pipe']});
  child.on('error',()=>{failed=true;});child.stderr.on('data',()=>{});child.on('exit',()=>{if(!stopping)failed=true;});
  child.stdout.on('data',chunk=>{try{buffer+=chunk.toString();ensure(buffer.length<=16*1024**2,'bounded private Dockerfile Pod watch required');
    const result=parseWatchDocuments(buffer);buffer=result.rest;
    for(const value of result.values){const pod=value.object??value;if(pod.metadata?.labels?.service===service)pods.set(pod.metadata.uid,pod);}
    ensure(pods.size<=128,'bounded per-service Dockerfile Pod ledger required');
  }catch{failed=true;child.kill();}});
  return {pods,get failed(){return failed;},stop(){stopping=true;child.kill('SIGTERM');}};
}
export function canonicalTargets(value){
  ensure(value&&typeof value==='object'&&!Array.isArray(value)&&Object.keys(value).sort().join()===ROLES.slice().sort().join(),'ordinary upgrade must contain exact four immutable roles');
  ensure(Object.values(value).every(ref=>typeof ref==='string'&&/^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}$/.test(ref)),'immutable target image required');
  return {...value};
}
export function validateCompleted(accepted,completed){
  ensure(Array.isArray(accepted)&&accepted.length&&accepted.every(exactTriple)&&Array.isArray(completed)&&completed.length===accepted.length,'all original accepted triples must close');
  const key=row=>JSON.stringify([row.event_id,row.service_id,row.build_version]),original=new Set(accepted.map(key));
  ensure(original.size===accepted.length&&new Set(completed.map(key)).size===completed.length,'duplicate original identity rejected');
  for(const row of completed)ensure(original.has(key(row))&&row.actual_deploy_version===row.build_version&&row.status==='success'
    &&/^[a-f0-9]{40}$/.test(row.source_commit??'')&&Array.isArray(row.terminal_build_pod_uids)&&row.terminal_build_pod_uids.length
    &&row.terminal_build_pod_uids.every(uid=>typeof uid==='string'&&uid)&&typeof row.actual_app_pod_uid==='string'&&row.actual_app_pod_uid
    &&/^[a-f0-9]{64}$/.test(row.http_marker_sha256??'')&&Array.isArray(row.roles_used)&&row.roles_used.length===ROLES.length
    &&new Set(row.roles_used.map(role=>role.component)).size===ROLES.length&&row.roles_used.every(role=>ROLES.includes(role.component)
      &&typeof role.uid==='string'&&role.uid&&/sha256:[a-f0-9]{64}$/.test(role.imageID??'')),
    'OLD consumer completion must retain the original event/version and actual Pod/HTTP facts');
  return true;
}
function atomic(file,value){const temporary=file+'.new';fs.writeFileSync(temporary,JSON.stringify(value),{mode:0o600});fs.renameSync(temporary,file);}
function shell(argv){return execFileSync(argv[0],argv.slice(1),{encoding:'utf8',timeout:180000,stdio:['ignore','pipe','pipe']}).trim();}
function auditRequest(request,context,state){
  const verbs=new Set(['get','post','put','patch','delete','fetch','head']);
  return new Proxy(request,{get(target,key){const method=Reflect.get(target,key);
    if(typeof method!=='function')return method;
    if(!verbs.has(key))return method.bind(target);
    return async(...args)=>{
      const url=new URL(typeof args[0]==='string'?args[0]:args[0].url(),context.console_url);
      ensure(url.origin===new URL(context.console_url).origin,'actor may only use its own isolated Console');
      const verb=String(key==='fetch'?(args[1]?.method??'GET'):key).toUpperCase();
      if(!['GET','HEAD'].includes(verb)){
        ensure(!state.gate.blocked,'the actor write gate is closed');
        ensure(!state.oldClosed||state.phase!=='old','the OLD request window is permanently closed');
        if(state.phase==='migration')ensure(verb==='POST'&&url.pathname==='/console/update','only canonical migration is admitted in this phase');
      }
      const started=Date.now(),response=await method.apply(target,args);
      ensure(state.actions.length<16384,'bounded actual actor request ledger required');
      state.actions.push({sequence:state.actions.length+1,phase:state.phase,method:verb,path:url.pathname,
        started_at_ms:started,finished_at_ms:Date.now(),status:response.status(),terminal:true});
      return response;
    };
  }});
}
function createSource(context){
  const name='controlled612-'+crypto.randomBytes(6).toString('hex'),root=path.join(context.private_root,'sources'),work=path.join(root,name+'-work'),bare=path.join(root,name+'.git');
  fs.mkdirSync(work);const base=context.legacy_sourcebuild.app_base.reference;
  ensure(/^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}$/.test(base),'independently locked Python base required');
  const app=`import os,sys,json\nfrom pathlib import Path\nfrom http.server import HTTPServer,BaseHTTPRequestHandler\nclass H(BaseHTTPRequestHandler):\n def log_message(self,*a): pass\n def do_GET(self):\n  data=Path('/acceptance-data/watermark').read_bytes() if self.path=='/watermark' else json.dumps({'marker':'${MARKER}','runtime':sys.version.split()[0]}).encode()\n  self.send_response(200);self.end_headers();self.wfile.write(data)\nHTTPServer(('0.0.0.0',int(os.environ.get('PORT','8080'))),H).serve_forever()\n`;
  const template=fs.readFileSync(new URL('../fixtures/controlled-612.Dockerfile.in',import.meta.url),'utf8');
  const dockerfile=renderSourceDockerfile(template,base);
  fs.writeFileSync(path.join(work,'app.py'),app);fs.writeFileSync(path.join(work,'Dockerfile'),dockerfile);fs.writeFileSync(path.join(work,'.dockerignore'),'.git\n');
  const env={PATH:process.env.PATH,GIT_CONFIG_GLOBAL:'/dev/null',GIT_CONFIG_NOSYSTEM:'1',GIT_TERMINAL_PROMPT:'0',
    GIT_AUTHOR_NAME:'controlled612',GIT_COMMITTER_NAME:'controlled612',GIT_AUTHOR_EMAIL:'fixture@example.invalid',GIT_COMMITTER_EMAIL:'fixture@example.invalid'};
  const git=(...args)=>execFileSync('git',['--no-replace-objects','-c','core.hooksPath=/dev/null',...args],{cwd:work,env,encoding:'utf8',stdio:['ignore','pipe','pipe']}).trim();
  git('init','--initial-branch=main');git('add','.');git('commit','-m','test: controlled official612 Python source');const commit=git('rev-parse','HEAD');
  const tag='controlled-'+commit.slice(0,16);git('tag',tag);git('clone','--bare',work,bare);
  return {url:context.source_origin+'/'+name+'.git',ref:'tag:'+tag,commit,repository_name:name,local_bare:bare,
    source_files:{'Dockerfile':sha(dockerfile),'app.py':sha(app),'.dockerignore':sha('.git\n')},
    recipe:{template_path:'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in',template_sha256:sha(template),
      app_base_reference:context.legacy_sourcebuild.app_base.origin_reference??base,build_base_reference:base,
      native_manifest_digest:context.legacy_sourcebuild.app_base.native_manifest_digest,
      original_dockerfile_sha256:sha(renderSourceDockerfile(template,context.legacy_sourcebuild.app_base.origin_reference??base)),
      same_native_manifest_digest:imageDigest(base)===context.legacy_sourcebuild.app_base.native_manifest_digest,
      generated_dockerfile_sha256:sha(dockerfile)}};
}
function discoverFacts(context,c){
  // Only non-sensitive selected fields leave the actual Console ORM process.
  const script="import os,sys,json;os.environ.setdefault('DJANGO_SETTINGS_MODULE','goodrain_web.settings');import django;django.setup();from www.models import TenantServiceInfo;s=TenantServiceInfo.objects.get(service_id=sys.argv[1]);print(json.dumps({'service_id':s.service_id,'language':s.language,'dockerfile':s.dockerfile or 'Dockerfile','code_version':s.code_version}))";
  const value=JSON.parse(kc(context,'-n','rbd-system','exec','deployment/rbd-app-ui','--','python','-c',script,c.service_id));
  ensure(value.service_id===c.service_id&&value.language==='dockerfile'&&['Dockerfile','./Dockerfile'].includes(value.dockerfile),'actual source discovery must select the root Dockerfile');
  return value;
}
function consumers(context,phase){
  const pods=JSON.parse(kc(context,'-n','rbd-system','get','pods','-o','json')).items,facts=[];
  const roles={'rbd-api':'rbd-api','rbd-app-ui':'rainbond','rbd-chaos':'rbd-chaos','rbd-worker':'rbd-worker'};
  for(const [component,role] of Object.entries(roles)){
    for(const pod of pods.filter(row=>!row.metadata.deletionTimestamp))for(const container of pod.spec?.containers??[]){
      if(container.image.split('@')[0].split('/').at(-1).split(':')[0]!==role)continue;
      const status=(pod.status?.containerStatuses??[]).find(row=>row.name===container.name);if(!status?.ready)continue;
      const expected=phase==='old'?context.old_platform_images[container.image]:context.expected.platform_images[role];
      ensure(expected,'the actual consumer does not belong to the locked platform graph');
      const allowed=phase==='old'?[expected.index_digest,expected.manifest_digest,expected.config_digest]:
        [imageDigest(expected.image),imageDigest(expected.children[context.architecture]),expected.configs[context.architecture]];
      ensure(allowed.includes(imageDigest(status.imageID)),'actual consumer imageID does not match its OLD/candidate epoch');
      facts.push({component,uid:pod.metadata.uid,imageID:status.imageID});
    }
    ensure(facts.filter(row=>row.component===component).length===1,'one actual Ready consumer per role required');
  }
  return facts;
}
function application(context,session,c,expectedData){
  const pods=JSON.parse(kc(context,'-n',session.namespace,'get','pods','-l','name='+c.alias,'-o','json')).items
    .filter(pod=>!pod.metadata.deletionTimestamp&&pod.status?.containerStatuses?.length&&pod.status.containerStatuses.every(row=>row.ready));
  ensure(pods.length===1,'one actual Ready synthetic app Pod required');const pod=pods[0];
  const container=pod.spec.containers.find(row=>row.name===pod.status.containerStatuses[0].name);
  ensure(pod.metadata.labels?.service_id===c.service_id,'actual app Pod must retain the original service identity');
  const mount=(container.volumeMounts??[]).find(row=>row.mountPath==='/acceptance-data'),volume=pod.spec.volumes.find(row=>row.name===mount?.name);
  ensure(volume?.persistentVolumeClaim?.claimName,'actual synthetic app PVC missing');
  const claim=JSON.parse(kc(context,'-n',session.namespace,'get','pvc',volume.persistentVolumeClaim.claimName,'-o','json'));
  ensure(claim.status.phase==='Bound'&&claim.metadata.labels?.service_id===c.service_id,'original synthetic service PVC must be Bound');
  const body=shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+pod.status.podIP+':8080/']);
  ensure(JSON.parse(body).marker===MARKER,'actual Python application must serve its synthetic marker');
  let dataSha=null;
  if(expectedData){dataSha=sha(shell(['curl','--noproxy','*','--fail','--max-time','20','http://'+pod.status.podIP+':8080/watermark']));
    ensure(dataSha===expectedData.data_sha256&&claim.metadata.uid===expectedData.pvc_uid,'original persistent watermark or claim changed');}
  const pulled=JSON.parse(shell(['sudo','-n','/var/lib/rancher/rke2/bin/crictl','--runtime-endpoint','unix:///run/k3s/containerd/containerd.sock','inspecti',imageDigest(pod.status.containerStatuses[0].imageID)]));
  const repository=container.image.split('@')[0].replace(/:[^/:]+$/,'');
  const digests=(pulled.status?.repoDigests??[]).filter(reference=>reference.split('@')[0]===repository&&imageDigest(reference));
  ensure(digests.length===1,'one actual pulled application Registry reference required');
  return {service_id:pod.metadata.labels.service_id,service_alias:c.alias,namespace:session.namespace,pvc_uid:claim.metadata.uid,
    data_sha256:dataSha,pod_uid:pod.metadata.uid,pod_name:pod.metadata.name,container_name:container.name,
    http_marker_sha256:sha(body),image:container.image,imageID:pod.status.containerStatuses[0].imageID,
    actual_deploy_version:container.image.split('@')[0].split(':').at(-1),pushed_reference:digests[0],image_pull_secrets:(pod.spec.imagePullSecrets??[]).map(row=>row.name)};
}
async function createOldComponent(session,context){
  const source=createSource(context),name=source.repository_name;
  const alias=await session.sources.createSourceComponent({groupId:session.groupId,appName:session.appName,componentName:name,
    gitUrl:source.url,codeVersion:source.ref,arch:context.architecture});
  await session.components.runCheck(alias,10*60*1000);
  const service_id=(await session.sources.getComponentDetail(alias)).service_id,c={name,alias,service_id,source,fixture:'dockerfile'};
  c.discovery=discoverFacts(context,c);
  const settings=(await session.api.get(`/console/teams/${session.team}/apps/${alias}/build_envs`,{params:{region_name:session.region}})).bean;
  const clean={...(settings.build_env_dict??settings)};for(const key of ['build_env_dict','build_strategy','cnb_version_policy','runtime_info'])delete clean[key];
  await session.api.put(`/console/teams/${session.team}/apps/${alias}/build_envs`,{params:{region_name:session.region},json:{build_env_dict:{...clean,NO_CACHE:'true',BUILD_NO_CACHE:'true'}}});
  const options=await session.api.get(`/console/teams/${session.team}/apps/${alias}/volume-opts`,{params:{region_name:session.region}});
  const local=(options.list??[]).find(row=>['local-path','local','hostpath'].includes(row.volume_type));ensure(local,'advertised local persistent provider required');
  await session.api.post(`/console/teams/${session.team}/apps/${alias}/volumes`,{params:{region_name:session.region},json:{volume_name:'acceptance-data',volume_type:local.volume_type,volume_path:'/acceptance-data',volume_capacity:1,access_mode:'RWO'}});
  return c;
}
async function buildKnown(session,c,context,inventory,epoch){
  const {bindBuildIdentity}=await import('./disconnected-business.mjs');
  const submitted_at_ms=Date.now(),initialRequest={request_kind:'source-build',source_commit:c.source.commit,submitted_at_ms};
  const dockerfileWatch=observeDockerfilePods(context,c.service_id);let ticket,finished;
  try{
    ticket=await submitBuild(session,c,context);
    const accepted_request=bindAcceptedRequest(ticket.identity,initialRequest);
    const deadline=Date.now()+25*60*1000;
    while(Date.now()<deadline){const data=await versions(session,c),row=bindBuildIdentity(c,ticket,data);
      if(row?.status==='success'&&data.bean?.current_version===ticket.identity.build_version){finished={row,current:data.bean.current_version};break;}await delay(1000);}
    ensure(finished&&finished.row.code_version===c.source.commit,'actual completed version must build the locked source commit');
    await session.components.waitComponentStatus(session.groupId,c.name,['running','运行中'],20*60*1000);
    ensure(!ticket.observer.failed,'original build Pod watch was interrupted');
    const jobs=[...ticket.observer.observations.values()].filter(pod=>pod.name===c.service_id+'-'+ticket.identity.build_version&&pod.service===c.service_id);
    ensure(jobs.length&&jobs.every(pod=>pod.phase==='Succeeded'&&pod.containers.some(row=>
      row.image===inventory.configured_reference&&inventory.digests.includes(imageDigest(row.imageID))&&row.exit_code===0)),
      'actual BuildJobs must finish in the intended old or new BuildKit consumers');
    const watchDeadline=Date.now()+60000;let actualPods;
    while(Date.now()<watchDeadline){ensure(!dockerfileWatch.failed,'actual Dockerfile Pod argument watch failed');
      actualPods=[...dockerfileWatch.pods.values()].filter(pod=>jobs.some(job=>job.uid===pod.metadata?.uid)&&pod.status?.phase==='Succeeded');
      if(actualPods.length===jobs.length)break;await delay(100);}
    ensure(actualPods?.length===jobs.length,'all actual Dockerfile Pod argument observations required');
    const dockerfile_builds=actualPods.map(pod=>dockerfileBuildFacts(pod,inventory,ticket.identity));
    const raw=application(context,session,c);
    ensure(raw.actual_deploy_version===ticket.identity.build_version,'the actual app Pod did not consume this request version');
    return {accepted:{...ticket.identity},accepted_request,completed:{...ticket.identity,actual_deploy_version:raw.actual_deploy_version,status:'success',
      source_commit:finished.row.code_version,submitted_at_ms,finished_at_ms:Date.now(),
      terminal_build_pod_uids:jobs.map(pod=>pod.uid),actual_app_pod_uid:raw.pod_uid,http_marker_sha256:raw.http_marker_sha256,
      roles_used:consumers(context,epoch)},
      build_jobs:jobs,dockerfile_builds,app:raw};
  }finally{ticket?.observer.stop();dockerfileWatch.stop();}
}

if(process.env.BUSINESS_RUN_MODE==='controlled-612'){
  const {test}=await import('@playwright/test');
  test('finite OLD Dockerfile work completes before four-role migration with retained MQ',async({request})=>{
    const context=JSON.parse(fs.readFileSync(process.env.BUSINESS_CONTEXT)),control=context.legacy_control;
    const state={phase:'old',oldClosed:false,oldAccepted:null,gate:{blocked:false,owner:null},actions:[],work:[],handlers:{old:null,candidate:null}};
    const session=await createSession(auditRequest(request,context,state),context),c=await createOldComponent(session,context);
    const old=await buildKnown(session,c,context,context.legacy_sourcebuild.buildkit,'old');state.work.push(old);state.oldClosed=true;
    validateCompleted([old.accepted],[old.completed]);
    const watermark=crypto.randomBytes(32).toString('hex'),pod=application(context,session,c);
    kc(context,'-n',session.namespace,'exec',pod.pod_name,'-c',pod.container_name,'--','python','-c',`from pathlib import Path;Path('/acceptance-data/watermark').write_text('${watermark}')`);
    const baseline=application(context,session,c,{pvc_uid:pod.pvc_uid,data_sha256:sha(watermark)});
    const old_source_window_closed_at_ms=Date.now();
    atomic(path.join(control,'old-ready.json'),{accepted_work:[old.accepted_request],completed_work:[old.completed],source_discovery:c.discovery,
      source_manifest:{source_commit:c.source.commit,git_ref:c.source.ref,repository_name:c.source.repository_name,
        source_files:c.source.source_files,recipe:c.source.recipe},
      actual_build_jobs:old.build_jobs,dockerfile_builds:old.dockerfile_builds,old_app:publicApp(baseline),old_actions:state.actions.filter(row=>row.phase==='old'),
      old_source_window_closed:true,old_source_window_closed_at_ms});
    let sequence=0;
    while(true){
      const file=path.join(control,'command.json');let command;
      try{command=JSON.parse(fs.readFileSync(file));}catch{await delay(100);continue;}
      if(command.sequence<=sequence){await delay(100);continue;}sequence=command.sequence;
      ensure(command.owner===context.legacy_owner&&Number.isInteger(sequence),'actor command owner differs');
      let value,success=true;
      try{
        if(command.operation==='set-writes'){
          ensure(typeof command.blocked==='boolean'&&typeof command.gate_owner==='string'&&command.gate_owner,'typed write gate owner required');
          ensure(!state.gate.blocked||state.gate.owner===command.gate_owner,'another scoped owner holds the writer gate');
          state.gate={blocked:command.blocked,owner:command.blocked?command.gate_owner:null};
          if(command.blocked&&state.phase==='old'&&!state.oldAccepted)state.oldAccepted=sealAcceptedRequests([old.accepted_request],Date.now());
          value={...state.gate};
        }else if(command.operation==='observe-app'){value=publicApp(application(context,session,c,baseline));}
        else if(command.operation==='registry-target'){const app=application(context,session,c,baseline);
          value={reference:app.pushed_reference,namespace:session.namespace,image_pull_secrets:app.image_pull_secrets};}
        else if(command.operation==='seal-handlers'){
          const observed=command.observation,phase=observed?.phase;
          ensure(['old','candidate'].includes(phase)&&state.phase===phase&&observed.scope_owner===context.legacy_owner
            &&observed.kind==='rainbond-controlled612-'+phase+'-handler-observation'&&observed.active===0
            &&observed.metric_name==='builder_exporter_builder_current_concurrent_task'&&/^[a-f0-9]{64}$/.test(observed.metrics_sha256??'')
            &&Number.isSafeInteger(observed.observed_at_ms)&&Date.now()-observed.observed_at_ms>=0&&Date.now()-observed.observed_at_ms<60000,
            'actual current-epoch handler closure required');
          const last=state.work.at(-1),consumer=last.completed.roles_used.find(row=>row.component==='rbd-chaos');
          ensure(consumer.uid===observed.pod_uid&&consumer.imageID===observed.imageID&&observed.known_request_ids?.length===1
            &&observed.known_request_ids[0]===last.accepted.event_id,'handler closure must observe this original request consumer');
          state.handlers[phase]=observed;value={sealed:true,phase,active:observed.active};
        }
        else if(command.operation==='known-work'){
          value={kind:'rainbond-known-harness-work',scope_owner:context.legacy_owner,submissions_blocked:state.oldClosed,
            actor_writes_blocked:state.gate.blocked,all_known_requests_terminal:state.work.every(row=>row.completed.status==='success')&&state.handlers[state.phase]?.active===0,
            requests:state.work.map(row=>({...row.accepted,status:row.completed.status})),
            jobs:state.work.flatMap(row=>row.completed.terminal_build_pod_uids.map(uid=>({uid,status:'Succeeded'}))),
            unknown_queues_observed:false,legacy_mq_empty_claimed:false,old_messages_new_freeze_claimed:false};
        }else if(command.operation==='journey-facts'){
          ensure(state.oldClosed&&state.oldAccepted&&state.handlers.old?.active===0,'the known OLD request window, accepted ledger or actual OLD source handlers are still open');
          const ownership=context.controlled_isolation;
          const probe=JSON.parse(fs.readFileSync(path.join(context.output,'old-workload-network.json')));
          const denied=ownership.internal_network===true&&Array.isArray(ownership.published_ports)&&ownership.published_ports.length===0
            &&ownership.actor_container_ids?.length===1&&ownership.actor_container_ids[0]===ownership.container_id
            &&probe.complete===true&&probe.actual_pod_probe_executed===true&&probe.service_id===c.service_id&&probe.host_network===false;
          value={admission:{cluster_uid:context.cluster_uid,scope_owner:context.legacy_owner,old_source_window_closed:true,new_legacy_requests_allowed:false,
              external_traffic_denied:denied,actor_writes_blocked:state.gate.blocked,
              started_at_ms:old.completed.submitted_at_ms,finished_at_ms:old.completed.finished_at_ms,sealed_at_ms:state.oldAccepted.sealed_at_ms,
              old_user_actions:state.actions.filter(row=>row.phase==='old').map(({terminal,...row})=>({...row,closed:terminal})),
              source_handlers:{active:state.handlers.old.active,completed_request_ids:[old.accepted.event_id]},
              build_jobs:{active_uids:old.build_jobs.filter(pod=>pod.phase!=='Succeeded').map(pod=>pod.uid),completed_uids:old.completed.terminal_build_pod_uids},
              unknown_queues_observed:false,legacy_mq_empty_claimed:false,old_messages_new_freeze_claimed:false},
            accepted_work:{cluster_uid:context.cluster_uid,scope_owner:context.legacy_owner,
              requests:state.oldAccepted.requests,sealed_at_ms:state.oldAccepted.sealed_at_ms},
            completed_work:{cluster_uid:context.cluster_uid,scope_owner:context.legacy_owner,requests:[old.completed],
              build_jobs:old.build_jobs,old_consumers:old.completed.roles_used}};
        }else if(command.operation==='upgrade-four'){
          ensure(!state.gate.blocked&&state.oldClosed&&state.phase==='old'&&state.handlers.old?.active===0,'canonical migration is not currently admitted');
          state.phase='migration';const targets=canonicalTargets(command.targets);
          const response=await session.api.post('/console/update',{json:targets});
          const parts=Object.values(response.bean??{});
          ensure(parts.length&&parts.every(part=>Array.isArray(part?.list)?part.list.length===0:Array.isArray(part)?part.length===0:part&&part.bean&&Array.isArray(part.bean)&&part.bean.length===0),
            'old upgrade acceptance contained region/component errors');value={submitted:true,updated_components:ROLES,retained_component:'rbd-mq'};
          state.phase='candidate';
        }else if(command.operation==='candidate-business'){
          ensure(!state.gate.blocked&&state.phase==='candidate','candidate source work is not admitted');
          state.handlers.candidate=null;
          const current=(await session.sources.getComponentDetail(c.alias)).service_id;ensure(current===c.service_id,'original service identity changed');
          const globals=command.buildkit_config;ensure(globals,'actual candidate global BuildKit configuration required');
          const fresh=await buildKnown(session,c,context,globals,'candidate');state.work.push(fresh);
          const kept=application(context,session,c,baseline);
          value={original_service_id_preserved:current===baseline.service_id,original_pvc_watermark_preserved:true,new_request_completed:true,
            new_accepted:fresh.accepted,new_completed:fresh.completed,original_app:publicApp(baseline),current_app:publicApp(kept),
            old_consumer_work_closed_before_migration:true,unknown_queues_observed:false,legacy_mq_empty_claimed:false,old_messages_new_freeze_claimed:false};
        }else if(command.operation==='finish'){atomic(path.join(control,'response-'+sequence+'.json'),{sequence,owner:command.owner,success:true,value:{finished:true}});break;}
        else throw Error('unrecognized controlled command');
      }catch{success=false;value={failed:true,details:'controlled actor withheld raw connection and response diagnostics'};}
      atomic(path.join(control,'response-'+sequence+'.json'),{sequence,owner:command.owner,success,value});
    }
  });
}

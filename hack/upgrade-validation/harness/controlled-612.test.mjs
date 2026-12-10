// Synthetic contract fixtures only; no platform is installed by these tests.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { canonicalTargets, validateCompleted, renderSourceDockerfile, dockerfileBuildFacts, bindAcceptedRequest, sealAcceptedRequests } from './controlled-612.mjs';

test('the finite accepted ledger seals after the last accepted request, independently of completion',()=>{
  const facts=bindAcceptedRequest({event_id:'event',service_id:'service',build_version:'version'},
    {request_kind:'source-build',source_commit:'a'.repeat(40),submitted_at_ms:1000});
  const rows=[facts],sealed=sealAcceptedRequests(rows,2000);rows.length=0;
  assert.equal(sealed.requests.length,1);assert.equal(sealed.sealed_at_ms,2000);
  assert.ok(Object.isFrozen(sealed.requests));assert.ok(Object.isFrozen(sealed));
  for(const time of [0,999,NaN])assert.throws(()=>sealAcceptedRequests([facts],time));
  assert.throws(()=>sealAcceptedRequests([],2000));
});

test('accepted facts freeze only the actual initial request and POST identity',()=>{
  const identity={event_id:'actual-post-event',service_id:'service',build_version:'version'};
  const request={request_kind:'source-build',source_commit:'a'.repeat(40),submitted_at_ms:1000};
  const facts=bindAcceptedRequest(identity,request);
  identity.event_id='later-event';request.source_commit='b'.repeat(40);
  assert.deepEqual(facts,{event_id:'actual-post-event',service_id:'service',build_version:'version',
    request_kind:'source-build',source_commit:'a'.repeat(40),submitted_at_ms:1000});
  assert.ok(Object.isFrozen(facts));
  for(const changed of [{...request,submitted_at_ms:0},{...request,source_commit:'not-a-commit'},
    {...request,request_kind:'completion'},{...request,status:'success'}])assert.throws(()=>bindAcceptedRequest(identity,changed));
});

test('actual Dockerfile BuildPod frontend, root filename, service and version must agree',()=>{
  const identity={event_id:'event',service_id:'service',build_version:'version'},inventory={configured_reference:'inside/buildkit:v0.12.0',digests:['sha256:'+'a'.repeat(64)]};
  const pod={metadata:{uid:'actual-build',name:'service-version',labels:{service:'service'}},spec:{containers:[{name:'build',image:inventory.configured_reference,
    args:['build','--frontend','dockerfile.v0','--local','context=/cache/service','--local','dockerfile=/cache/service','--output','type=image,name=goodrain.me/image:version,push=true']}]},
    status:{phase:'Succeeded',containerStatuses:[{name:'build',imageID:'containerd://sha256:'+'a'.repeat(64),
      containerID:'containerd://actual-build-process',state:{terminated:{exitCode:0,finishedAt:'2026-12-10T00:00:00Z'}}}]}};
  const actual=dockerfileBuildFacts(pod,inventory,identity);
  assert.equal(actual.frontend,'dockerfile.v0');assert.equal(actual.dockerfile_filename,'Dockerfile');assert.equal(actual.actual_build_pod_uid,'actual-build');
  for(const mutate of [p=>{p.spec.containers[0].args[2]='gateway.v0';},p=>{p.metadata.name='other-version';},p=>{p.metadata.labels.service='other';},
    p=>{p.spec.containers[0].args.push('--opt=filename=../Dockerfile');},p=>{p.status.containerStatuses[0].state.terminated.exitCode=1;},
    p=>{delete p.status.containerStatuses[0].containerID;},p=>{delete p.status.containerStatuses[0].state.terminated.finishedAt;}]){
    const changed=structuredClone(pod);mutate(changed);assert.throws(()=>dockerfileBuildFacts(changed,inventory,identity));
  }
});

test('controlled Dockerfile uses the exact candidate-owned recipe and one immutable base',()=>{
  const raw=fs.readFileSync(new URL('../fixtures/controlled-612.Dockerfile.in',import.meta.url),'utf8');
  const reference='goodrain.me/controlled-base@sha256:'+'a'.repeat(64);
  assert.equal(renderSourceDockerfile(raw,reference),`FROM ${reference}\nENTRYPOINT []\nWORKDIR /app\nCOPY app.py /app/controlled612.py\nEXPOSE 8080\nCMD ["python","/app/controlled612.py"]\n`);
  for(const template of [raw.replace('@@APP_BASE@@','base:latest'),raw+'# @@APP_BASE@@\n',raw+'# @@OTHER@@\n',raw+'FROM another:latest\n'])
    assert.throws(()=>renderSourceDockerfile(template,reference));
  for(const ref of ['base:latest','https://user:secret@base@sha256:'+'a'.repeat(64),reference+'\nRUN false'])
    assert.throws(()=>renderSourceDockerfile(raw,ref));
});

function targets() {
  return Object.fromEntries(['rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'].map((name,index)=>[
    name,'registry.internal/'+name+':v6.13.0-release@sha256:'+String(index+1).repeat(64)]));
}
function accepted() {
  return [{event_id:'accepted-a',service_id:'synthetic-python',build_version:'100'},
    {event_id:'accepted-b',service_id:'synthetic-secondary',build_version:'101'}];
}
function completed() {
  return accepted().map((row,index)=>({...row,actual_deploy_version:row.build_version,status:'success',
    source_commit:String(index+1).repeat(40),terminal_build_pod_uids:['old-build-'+index],
    actual_app_pod_uid:'old-app-'+index,http_marker_sha256:String(index+3).repeat(64),
    roles_used:['rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'].map((component,role)=>({component,
      uid:'old-'+component+'-'+index,imageID:'containerd://sha256:'+String(role+5).repeat(64)}))}));
}

test('canonical request contains exactly four immutable targets and does not change input',()=>{
  const value=targets(),original=structuredClone(value);
  assert.deepEqual(canonicalTargets(value),original);
  assert.deepEqual(value,original);
  for(const changed of [{...value,'rbd-mq':'registry.internal/rbd-mq@sha256:'+'a'.repeat(64)},
    Object.fromEntries(Object.entries(value).filter(([name])=>name!=='rbd-worker')),
    {...value,'rbd-api':'registry.internal/rbd-api:latest'},
    {...value,'rbd-api':'registry.internal/rbd-api@sha256:'+'a'.repeat(63)},
    {...value,unexpected:value['rbd-api']},{},null,[]])assert.throws(()=>canonicalTargets(changed));
});

test('a finite OLD workload closure requires every original accepted triple',()=>{
  const before=accepted(),after=completed(),originalBefore=structuredClone(before),originalAfter=structuredClone(after);
  assert.doesNotThrow(()=>validateCompleted(before,after));
  assert.deepEqual(before,originalBefore);assert.deepEqual(after,originalAfter);
  assert.throws(()=>validateCompleted([],[]));
  assert.throws(()=>validateCompleted(before,after.slice(0,1)));
  assert.throws(()=>validateCompleted(before,[...after,structuredClone(after[0])]));
  assert.throws(()=>validateCompleted([...before,structuredClone(before[0])],after));
});

test('another event or deploy version cannot stand in for the original request',()=>{
  for(const field of ['event_id','service_id','build_version','actual_deploy_version']){
    const after=completed();after[0][field]='another-value';
    assert.throws(()=>validateCompleted(accepted(),after),field);
  }
  for(const field of ['event_id','service_id','build_version']){
    const before=accepted();delete before[0][field];
    assert.throws(()=>validateCompleted(before,completed()),field);
  }
});

test('failure, nonterminal jobs and missing original Pod or HTTP evidence reject closure',()=>{
  for(const change of [row=>{row.status='failure';},row=>{row.status='pending';},
    row=>{row.source_commit='partial';},row=>{row.terminal_build_pod_uids=[];},
    row=>{row.actual_app_pod_uid='';},row=>{row.http_marker_sha256='partial';},
    row=>{delete row.terminal_build_pod_uids;},row=>{delete row.http_marker_sha256;}]){
    const after=completed();change(after[0]);assert.throws(()=>validateCompleted(accepted(),after));
  }
});

test('identity closure keeps the exact triple while frozen initial facts use a separate record',()=>{
  const before=accepted();before[0].source_commit='a'.repeat(40);
  assert.throws(()=>validateCompleted(before,completed()));
});

test('completion must retain actual OLD consumer UID and imageID for all four roles',()=>{
  const changes=[row=>{delete row.roles_used;},row=>{row.roles_used=[];},
    row=>{row.roles_used=row.roles_used.slice(0,3);},
    row=>{row.roles_used[3]=structuredClone(row.roles_used[0]);},
    row=>{row.roles_used[3].component='rbd-mq';},
    row=>{delete row.roles_used[0].uid;},row=>{row.roles_used[0].uid='';},
    row=>{delete row.roles_used[0].imageID;},row=>{row.roles_used[0].imageID='';}];
  for(const change of changes){
    const after=completed();change(after[0]);
    assert.throws(()=>validateCompleted(accepted(),after));
  }
});

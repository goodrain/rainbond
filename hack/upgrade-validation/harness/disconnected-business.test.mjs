import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { makeFixtureSource, makeAlias, parseWatchDocuments, verifyBuildObservation, runtimeMatches, selectRuntimeVersion, verifyRuntimeResponse,
  bindBuildIdentity, responseBuildIdentity, redactPod } from './disconnected-business.mjs';

test('a submitted build locks its original event and never chooses a later successful event',()=>{
  const component={service_id:'fixture-service'},old={event_id:'old',build_version:'99',status:'success'};
  const ticket={service_id:component.service_id,previous:{list:[old]}};
  const original={event_id:'request-a',build_version:'100',status:'pending'};
  assert.equal(bindBuildIdentity(component,ticket,{list:[old,original]}).event_id,'request-a');
  assert.deepEqual(ticket.identity,{event_id:'request-a',build_version:'100',service_id:'fixture-service'});
  assert.throws(()=>bindBuildIdentity(component,ticket,{list:[old,{...original,status:'failure'},
    {event_id:'request-b',build_version:'101',status:'success'}]}));
  assert.equal(ticket.identity.event_id,'request-a');
  const resumed={service_id:component.service_id,previous:{list:[old]},identity:{event_id:'request-a',build_version:'100',service_id:component.service_id}};
  assert.equal(bindBuildIdentity(component,resumed,{list:[{event_id:'request-b',build_version:'101',status:'success'}]}),null);
  assert.equal(resumed.identity.event_id,'request-a');
  assert.throws(()=>bindBuildIdentity(component,resumed,{list:[{...original,build_version:'102'}]}));
  assert.throws(()=>bindBuildIdentity({...component,service_id:'another-service'},resumed,{list:[original]}));
});

test('an explicit response event disambiguates concurrent rows but an unscoped response cannot',()=>{
  const c={service_id:'fixture-service'},rows=[{event_id:'a',build_version:'100',status:'pending'},{event_id:'b',build_version:'101',status:'success'}];
  assert.throws(()=>bindBuildIdentity(c,{service_id:c.service_id,previous:{list:[]}},{list:rows}));
  const ticket={service_id:c.service_id,previous:{list:[]},response_identity:responseBuildIdentity({bean:{event_id:'a'}},c)};
  assert.equal(bindBuildIdentity(c,ticket,{list:rows}).event_id,'a');
  assert.throws(()=>responseBuildIdentity({event_id:'a',bean:{event_id:'b'}},c));
});

test('partial Kubernetes JSON watch chunks retain one exact observation',()=>{
  const raw=JSON.stringify({type:'ADDED',object:{metadata:{name:'quoted-"-brace-}'},status:{phase:'Running'}}});
  const first=parseWatchDocuments(raw.slice(0,27));assert.equal(first.values.length,0);
  const second=parseWatchDocuments(first.rest+raw.slice(27)+'\n'+raw);
  assert.equal(second.values.length,2);assert.equal(second.rest,'');
  assert.deepEqual(second.values[0],JSON.parse(raw));
});

test('old healthy builders, wrong imageIDs and cache restore cannot prove a cold build',()=>{
  const digest='sha256:'+'a'.repeat(64), config='sha256:'+'b'.repeat(64), run='sha256:'+'c'.repeat(64);
  const id='1'.repeat(64),mirror='file://../../../../grdata/cnb/releases/'+id+'/arm64';
  const snapshot={id,runtime_architecture:'arm64',dependency_mirrors:{arm64:mirror},accepted_images:{builder:{reference:'inside/builder@'+digest,digests:[digest,config]},run:{reference:'inside/run@'+run,digests:[run]}}};
  const started=Date.now(), component={service_id:'fixture-service',fixture:'pip'};
  const identity={service_id:component.service_id,event_id:'original',build_version:'100'};
  const pod={uid:'new',name:'fixture-service-100',service:'fixture-service',created:new Date(started).toISOString(),dependency_mirror_annotation:mirror,dependency_mirror_annotation_present:true,containers:[
    {image:'inside/builder@'+digest,imageID:'containerd://'+config,ready:true,skip_restore:true,run_image:'inside/run@'+run,
      platform_dependency_mirror_projection:true,dependency_mounts:[{mount_path:'/grdata/cnb/releases/'+id+'/arm64',host_path:'/opt/rainbond/grdata/cnb/releases/'+id+'/arm64',read_only:true,sub_path:null}]}]};
  assert.equal(verifyBuildObservation([pod],component,snapshot,started,identity).pod_uid,'new');
  for(const changed of [{created:new Date(started-60000).toISOString()},
    {containers:[{...pod.containers[0],imageID:'containerd://sha256:'+'d'.repeat(64)}]},
    {containers:[{...pod.containers[0],skip_restore:false}]},
    {containers:[{...pod.containers[0],run_image:'inside/run@sha256:'+'e'.repeat(64)}]}]){
    assert.throws(()=>verifyBuildObservation([{...pod,...changed}],component,snapshot,started,identity));
  }
});

test('Dockerfile BuildKit uses the independent effective platform configuration',()=>{
  const actual='sha256:'+'a'.repeat(64), cnbOnly='sha256:'+'b'.repeat(64);
  const snapshot={accepted_images:{buildkit:{reference:'inside/cnb-only@'+cnbOnly,digests:[cnbOnly]}},
    buildkit_config:{reference:'inside/platform-buildkit@'+actual,digests:[actual]}};
  const started=Date.now(), component={service_id:'fixture-service',fixture:'dockerfile'};
  const identity={service_id:component.service_id,event_id:'original',build_version:'100'};
  const pod={uid:'actual-buildkit',name:'fixture-service-100',service:'fixture-service',created:new Date(started).toISOString(),
    containers:[{image:'inside/platform-buildkit@'+actual,imageID:'containerd://'+actual,ready:true}]};
  assert.equal(verifyBuildObservation([pod],component,snapshot,started,identity).pod_uid,'actual-buildkit');
  assert.throws(()=>verifyBuildObservation([{...pod,containers:[{...pod.containers[0],image:'inside/cnb-only@'+cnbOnly,imageID:'containerd://'+cnbOnly}]}],component,snapshot,started,identity));
});

test('a legitimate configured plain BuildKit tag is matched to its imported native imageID',()=>{
  const actual='sha256:'+'a'.repeat(64),snapshot={buildkit_config:{configured_reference:'inside/custom:reviewed',reference:'inside/custom:reviewed@'+actual,digests:[actual]}};
  const started=Date.now(),c={service_id:'fixture-service',fixture:'dockerfile'},identity={service_id:c.service_id,event_id:'build',build_version:'100'};
  const pod={uid:'tagged',name:'fixture-service-100',service:c.service_id,created:new Date(started).toISOString(),
    containers:[{image:'inside/custom:reviewed',imageID:'containerd://'+actual,ready:true}]};
  assert.equal(verifyBuildObservation([pod],c,snapshot,started,identity).pod_uid,'tagged');
  assert.throws(()=>verifyBuildObservation([{...pod,containers:[{...pod.containers[0],image:'inside/other:reviewed'}]}],c,snapshot,started,identity));
});

test('the actual readonly SDK namespace identifies a snapshot even when builder and run digests match',()=>{
  const id='1'.repeat(64),other='2'.repeat(64),digest='sha256:'+'a'.repeat(64),run='sha256:'+'b'.repeat(64);
  const mirror='file://../../../../grdata/cnb/releases/'+id+'/arm64';
  const snapshot={id,dependency_mirrors:{arm64:mirror},runtime_architecture:'arm64',accepted_images:{
    builder:{reference:'inside/builder@'+digest,digests:[digest]},run:{reference:'inside/run@'+run,digests:[run]}}};
  const started=Date.now(),c={service_id:'fixture-service',fixture:'pip'},identity={service_id:c.service_id,event_id:'original',build_version:'100'};
  const raw={metadata:{uid:'observed',name:'fixture-service-100',creationTimestamp:new Date(started).toISOString(),labels:{service:c.service_id},
    annotations:{'cnb-bp-dependency-mirror':mirror}},spec:{volumes:[
      {name:'sdk',hostPath:{path:'/opt/rainbond/grdata/cnb/releases/'+id+'/arm64'}},
      {name:'platform',projected:{sources:[{downwardAPI:{items:[{path:'env/BP_DEPENDENCY_MIRROR',fieldRef:{fieldPath:"metadata.annotations['cnb-bp-dependency-mirror']"}}]}}]}}],
      containers:[{name:'creator',image:'inside/builder@'+digest,args:['-run-image=inside/run@'+run,'-skip-restore','-platform=/platform'],
        volumeMounts:[{name:'sdk',mountPath:'/grdata/cnb/releases/'+id+'/arm64',readOnly:true},{name:'platform',mountPath:'/platform'}]}]},
    status:{phase:'Running',containerStatuses:[{name:'creator',imageID:'containerd://'+digest,ready:true}]}};
  const observed=verifyBuildObservation([redactPod(raw)],c,snapshot,started,identity);
  assert.equal(observed.observed_snapshot_id,id);
  assert.equal(observed.observed_dependency_mirror,mirror);
  assert.throws(()=>verifyBuildObservation([redactPod(raw)],c,{...snapshot,id:other,dependency_mirrors:{arm64:mirror.replace(id,other)}},started,identity));
  const writable=structuredClone(raw);writable.spec.containers[0].volumeMounts[0].readOnly=false;
  assert.throws(()=>verifyBuildObservation([redactPod(writable)],c,snapshot,started,identity));
  const missing=structuredClone(raw);delete missing.metadata.annotations;
  assert.throws(()=>verifyBuildObservation([redactPod(missing)],c,snapshot,started,identity));
  const wrongRetry=structuredClone(raw);wrongRetry.metadata.uid='retry-with-wrong-sdk';
  wrongRetry.metadata.annotations['cnb-bp-dependency-mirror']=mirror.replace(id,other);
  wrongRetry.spec.volumes[0].hostPath.path=wrongRetry.spec.volumes[0].hostPath.path.replace(id,other);
  wrongRetry.spec.containers[0].volumeMounts[0].mountPath=wrongRetry.spec.containers[0].volumeMounts[0].mountPath.replace(id,other);
  assert.throws(()=>verifyBuildObservation([redactPod(raw),redactPod(wrongRetry)],c,snapshot,started,identity));
});

test('runtime validation preserves the requested version and Java legacy notation',()=>{
  assert.equal(runtimeMatches('java','8','1.8.0_422'),true);
  assert.equal(runtimeMatches('golang','1.27','go1.27.4'),true);
  assert.equal(runtimeMatches('nodejs','24.13.1','v24.13.2'),false);
  assert.equal(runtimeMatches('python','3.12','3.13.0'),false);
});

test('compiler probes select an actual allowed version without falling to another default',()=>{
  const policy={available_versions:['24','24.11.1','26.0.0'],allowed_versions:['24','24.11.1','26.0.0'],default_version:'26.0.0'};
  assert.equal(selectRuntimeVersion(policy,'nodejs',undefined,'v24.11.1'),'24.11.1');
  assert.equal(selectRuntimeVersion(policy,'nodejs','24',undefined),'24');
  assert.throws(()=>selectRuntimeVersion({...policy,allowed_versions:['26.0.0']},'nodejs','24.11.1','24.11.1'));
  assert.throws(()=>selectRuntimeVersion(policy,'nodejs','26.0.0','24.11.1'));
});

test('.NET SDK probe is distinct from the selected runtime framework',()=>{
  const c={fixture:'nuget',language:'dotnet',version:'10.0',probeExpected:'10.0.104'};
  assert.deepEqual(verifyRuntimeResponse(c,'rainbond-offline-dependency-1.0.0 runtime=10.0.4 compiler=10.0.104'),{runtime:'10.0.4',compiler:'10.0.104'});
  assert.throws(()=>verifyRuntimeResponse(c,'rainbond-offline-dependency-1.0.0 runtime=10.0.4 compiler=10.0.105'));
  assert.throws(()=>verifyRuntimeResponse(c,'rainbond-offline-dependency-1.0.0 runtime=10.0.104'));
});

test('real local bare aliases preserve the same fixture commit and constraints',()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'business-source-'));
  try{
    const fixtures=path.join(root,'fixtures');fs.mkdirSync(path.join(fixtures,'samples/npm'),{recursive:true});
    fs.writeFileSync(path.join(fixtures,'samples/npm/package.json'),' {"dependencies":{"offline-fixture":"@MIRROR@/npm/offline-fixture-1.0.0.tgz"}}');
    fs.writeFileSync(path.join(fixtures,'samples/npm/index.js'),"const marker = require('offline-fixture');\n");
    for(const name of ['sources','output','gates','observations'])fs.mkdirSync(path.join(root,name));
    const context={private_root:root,git_root:path.join(root,'sources'),fixture_root:fixtures,mirror_url:'http://10.0.0.2:8080',
      source_origin:'http://10.0.0.2:9080',output:path.join(root,'output'),sources:{},git_gate_root:path.join(root,'gates'),git_observations_root:path.join(root,'observations')};
    const original=makeFixtureSource(context,'npm','npm-original'),alias=makeAlias(context,original,'npm-alias');
    assert.equal(alias.commit,original.commit);assert.equal(alias.ref,original.ref);
    assert.notEqual(alias.url,original.url);assert.notEqual(alias.gate_file,original.gate_file);
    const product=JSON.parse(fs.readFileSync(path.join(root,'sources/npm-original-work/package.json')));
    assert.equal(product.dependencies['offline-fixture'],'http://10.0.0.2:8080/npm/offline-fixture-1.0.0.tgz');
    assert.throws(()=>makeAlias(context,original,'../../outside'));
  }finally{fs.rmSync(root,{recursive:true,force:true});}
});

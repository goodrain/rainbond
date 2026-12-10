import test from 'node:test';
import assert from 'node:assert/strict';
import {publicCase} from './environment-freeze.mjs';

function sdk(identity) {
  const id = 'a'.repeat(64), architecture='amd64';
  const mirror = 'file://../../../../grdata/cnb/releases/' + id + '/' + architecture;
  const mount = {mount_path:'/grdata/cnb/releases/'+id+'/'+architecture,
    host_path:'/opt/rainbond/grdata/cnb/releases/'+id+'/'+architecture,read_only:true,architecture};
  return {snapshot_id:id,requested_snapshot_id:id,observed_snapshot_id:id,observed_dependency_mirror:mirror,
    observed_dependency_mount:mount,build_pod:{pod_name:identity.service_id+'-'+identity.build_version,
      observed_build_version:identity.build_version,observed_service_id:identity.service_id,
      observed_snapshot_id:id,observed_dependency_mirror:mirror,observed_dependency_mount:mount,
      dependency_mounts:[{...mount,sub_path:null}]}};
}

test('freeze evidence never publishes raw application Pod configuration', () => {
  const identity = {event_id:'event',build_version:'version',service_id:'service'};
  const value = {actual_build_status:'success',builder_run_verified:true,runtime_version_verified:true,
    new_pod_pull_verified:true,...identity,request_identity:identity,...sdk(identity),pod:{spec:{containers:[{env:['private']}]}},
    imageID:'containerd://sha256:'+'b'.repeat(64)};
  const result = publicCase(value, identity);
  assert.equal(result.imageID, value.imageID);
  assert.equal(Object.hasOwn(result, 'pod'), false);
  assert.equal(JSON.stringify(result).includes('private'), false);
});

test('a later successful event cannot replace the accepted original request', () => {
  const identity = {event_id:'original-event',build_version:'original-version',service_id:'service'};
  const value = {actual_build_status:'success',builder_run_verified:true,runtime_version_verified:true,
    new_pod_pull_verified:true,...identity,request_identity:identity,...sdk(identity)};
  assert.doesNotThrow(() => publicCase(value, identity));
  for (const key of ['event_id','build_version','service_id']) {
    assert.throws(() => publicCase({...value,[key]:'different-success'}, identity));
    assert.throws(() => publicCase({...value,request_identity:{...identity,[key]:'different-request'}}, identity));
  }
});

test('snapshot labels cannot replace an actual readonly SDK namespace and mirror', () => {
  const identity = {event_id:'event',build_version:'version',service_id:'service'};
  const valid = {actual_build_status:'success',builder_run_verified:true,runtime_version_verified:true,
    new_pod_pull_verified:true,...identity,request_identity:identity,...sdk(identity)};
  for (const change of [
    value => {value.observed_snapshot_id='b'.repeat(64);},
    value => {value.build_pod.dependency_mounts[0].read_only=false;},
    value => {value.build_pod.dependency_mounts[0].sub_path='other-environment';},
    value => {value.observed_dependency_mirror='file:///old-cache';},
    value => {value.build_pod.observed_dependency_mount.host_path='/opt/rainbond/grdata';},
    value => {value.build_pod.pod_name='another-successful-build';}
  ]) {
    const value=structuredClone(valid); change(value);
    assert.throws(() => publicCase(value,identity));
  }
});

test('message snapshot fields and a successful event cannot replace actual build observations', () => {
  assert.throws(() => publicCase({snapshot_id:'a'.repeat(64),event_id:'event',actual_build_status:'success'}));
  for (const name of ['builder_run_verified','runtime_version_verified','new_pod_pull_verified']) {
    assert.throws(() => publicCase({actual_build_status:'success',builder_run_verified:true,runtime_version_verified:true,
      new_pod_pull_verified:true,event_id:'event',snapshot_id:'a'.repeat(64),[name]:false}));
  }
});

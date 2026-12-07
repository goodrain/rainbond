import test from 'node:test';import assert from 'node:assert/strict';
import {checkSummary,fixtureCoordinate,probeFixture,observeCheckGet}from'./source_check_evidence.mjs';
const commit='a'.repeat(40),source={url:'http://172.17.0.1:9080/java-existing.git',ref:'tag:upgrade-'+commit.slice(0,16),commit};
test('public detector phrases produce precise derived reasons without exporting original text',()=>{
  const phrase='识别为JavaMaven语言，非SpringBoot项目默认只支持War打包';
  const value=checkSummary({check_status:'failure',error_infos:[{error_type:'FatalError',error_info:phrase,solve_advice:'private-marker'}]});
  assert.equal(value.errors[0].actual_error_type,'FatalError');assert.equal(value.errors[0].error_code_present,false);
  assert.equal(value.errors[0].fixed_public_reason,'JAVA_MAVEN_PROCFILE_REQUIRED');
  assert(!JSON.stringify(value).includes(phrase));assert(!JSON.stringify(value).includes('private-marker'));
});
test('detection evidence exposes enums and keys but not raw error or auth',()=>{
  const result=checkSummary({check_status:'failure',error_infos:[{error_type:'git clone error',error_info:'connection refused private-marker',password:'private-marker'}]});
  assert.equal(result.check_status,'failure');assert.equal(result.errors[0].reason,'connection_refused');assert(!JSON.stringify(result).includes('private-marker'));
});
test('Git diagnostics can only address the exact current public fixture/ref',()=>{
  fixtureCoordinate(source,'172.17.0.1');
  for(const change of [{url:'http://customer.example:9080/java-existing.git'},{url:'http://user:password@172.17.0.1:9080/java-existing.git'},{ref:'main'}])
    assert.throws(()=>fixtureCoordinate({...source,...change},'172.17.0.1'));
});
test('host standalone and chaos keep actual command exits and never convert missing tool to pass',()=>{
  let calls=0;const value=probeFixture(source,'172.17.0.1','cnb-upgrade-123-1',()=>{calls++;return calls%2===0?{status:0,stdout:'200',stderr:''}:calls===5?{status:127,stdout:'',stderr:'git not found private-marker'}:{status:0,stdout:commit+'\trefs/tags/'+source.ref.slice(4),stderr:''};});
  assert.equal(calls,6);assert.equal(value.probes[0].tag_and_commit_match,true);assert.equal(value.probes[2].exit_code,127);assert.equal(value.probes[2].tag_and_commit_match,false);assert.equal(value.probes[2].HTTP_status,200);assert(!JSON.stringify(value).includes('private-marker'));
});
test('detection observer preserves actual response identity and errors without changing the API call',async()=>{
  const response={bean:{check_status:'failure',error_infos:[{error_type:'git clone error',error_info:'reference not found'}]}};
  const seen=[];let observed;const api={get:async(...args)=>{seen.push(args);return response;}};
  observeCheckGet(api,v=>{observed=v;});const options={params:{check_uuid:'fixture-check'}};
  assert.equal(await api.get('/console/teams/fixture/apps/component/check',options),response);
  assert.equal(seen[0][1],options);assert.equal(observed.check_status,'failure');assert.equal(observed.errors[0].reason,'git_ref_missing');
  const failure=new Error('fixture transport failure');const broken={get:async()=>{throw failure;}};
  observeCheckGet(broken,()=>assert.fail('a failed HTTP request cannot claim a result'));
  await assert.rejects(broken.get('/console/teams/fixture/apps/component/check'),error=>error===failure);
});
test('empty or missing detector status still writes evidence without changing the original response',async()=>{
  for(const response of [{bean:{check_status:''}},{bean:{}},{code:10402,msg_show:'invalid parameter',private:'not-exported'}]){
    let observed;const api={get:async()=>response};observeCheckGet(api,value=>{observed=value;});
    assert.equal(await api.get('/console/teams/fixture/apps/component/check'),response);
    assert.ok(observed);assert.equal(observed.check_status_known_enum,null);
    assert.equal(observed.check_status_type,response.bean?.check_status===''?'string':'undefined');
    assert.equal(observed.check_status_unknown_label,response.bean?.check_status===''?'empty':'missing');
    if(response.code){assert.equal(observed.response_reason,'parameter_validation');assert(!JSON.stringify(observed).includes('not-exported'));}
  }
});
test('unrecognized states have a fixed label and never export their original text',()=>{
  const short=checkSummary({check_status:'failed'});assert.equal(short.check_status_known_enum,null);
  assert.equal(short.check_status_unknown_label,'unrecognized');assert(!JSON.stringify(short).includes('failed'));
  const secret='opaque-private-test-value-not-an-enum-and-never-exported';
  const value=checkSummary({check_status:secret});assert.equal(value.check_status_known_enum,null);
  assert.equal(value.check_status_unknown_label,'unrecognized');assert(!JSON.stringify(value).includes(secret));
  for(const state of ['checking','success','failure'])assert.equal(checkSummary({check_status:state}).check_status_known_enum,state);
});

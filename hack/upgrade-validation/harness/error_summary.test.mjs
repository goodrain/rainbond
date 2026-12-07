import test from 'node:test';
import assert from 'node:assert/strict';
import {errorSummary,safeScalar} from './error_summary.mjs';
test('API error exposes only status code category and fixed endpoint',()=>{
  const secret='private-value-fixture-do-not-export';
  const error={name:'ApiError',status:400,body:{code:10402,msg_show:'invalid parameter',password:secret},message:secret,
    stack:`ApiError: ${secret}\n at SourceBuildApi.createSourceComponent (/temporary/private/api/source-build.api.ts:82:5)\n private source body ${secret}`};
  const value=errorSummary(error,{phase:'before',operation:'createSourceComponent',endpoint_pattern:'POST /console/teams/{team}/apps/source_code'});
  assert.equal(value.http_status,400);assert.equal(value.business_code,10402);assert.equal(value.category,'parameter_validation');
  assert.deepEqual(value.frames,[{function:'SourceBuildApi.createSourceComponent',file:'source-build.api.ts',line:82,column:5}]);
  const raw=JSON.stringify(value);assert(!raw.includes(secret));assert(!raw.includes('/temporary'));assert(!raw.includes('password'));
});
test('assertion values preserve only approved scalar types and runtime coordinates',()=>{
  assert.equal(safeScalar('3.14'), '3.14');assert.equal(safeScalar(false),false);
  assert.deepEqual(safeScalar('random-account-or-password'),{type:'string',redacted:true});
  const value=errorSummary({name:'AssertionError',matcherResult:{name:'toBe',expected:'verified',actual:'unknown'}});
  assert.deepEqual(value.assertion,{expected:'verified',actual:'unknown',matcher:'toBe'});
});
test('fixed missing methods and phase survive without raw traces',()=>{
  const value=errorSummary({name:'TypeError',message:'sources.createSourceComponent is not a function'},
    {phase:'before',operation:'createSourceComponent',component:'java-existing'});
  assert.equal(value.error_type,'TypeError');assert.equal(value.missing_fixed_method,'createSourceComponent');
  assert.equal(value.operation,'createSourceComponent');assert.equal(value.component,'java-existing');
});

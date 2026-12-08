import test from 'node:test';import assert from 'node:assert/strict';
import {runtimeFailureSummary}from './runtime_failure.mjs';
test('runtime failure keeps exit OOM restart facts and fixed categories without copying the log tail',()=>{
  const marker='private-diagnostic-fixture';
  const value=runtimeFailureSummary([{status:{phase:'Running',containerStatuses:[{ready:false,restartCount:9,state:{waiting:{reason:'CrashLoopBackOff',message:marker}},lastState:{terminated:{exitCode:137,reason:'OOMKilled',message:marker}}}]}}],
    [{stream:'previous',text:'Error: Unable to access jarfile target/accept-1.jar '+marker},{stream:'current',text:'no main manifest attribute '+marker}]);
  assert.equal(JSON.stringify(value).includes(marker),false);
  assert.equal(value.pods[0].containers[0].previous.exitCode,137);assert.equal(value.pods[0].containers[0].previous.reason,'OOMKilled');
  assert.deepEqual(value.log_tails.map(r=>r.error_categories),[['JAR_NOT_FOUND'],['JAR_MAIN_MANIFEST_MISSING']]);
});
test('a missing log or unclassified crash never becomes a launch diagnosis or a pass',()=>{
  const value=runtimeFailureSummary([{status:{phase:'Running',containerStatuses:[{ready:false,restartCount:2,state:{waiting:{reason:'arbitrary-private-label'}}}]}}],[{stream:'previous'},{stream:'current',text:'arbitrary-private-output'}]);
  assert.equal(value.pods[0].containers[0].current.waiting.reason,'other');assert.equal(value.log_tails[0].readable,false);
  assert.deepEqual(value.log_tails[1].error_categories,[]);assert.equal(JSON.stringify(value).includes('arbitrary-private'),false);
});

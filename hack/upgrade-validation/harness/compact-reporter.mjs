import fs from 'node:fs';
import path from 'node:path';
export default class CompactReporter {
  onBegin(config, suite) { console.log(`isolated-upgrade: discovered ${suite.allTests().length} test`); }
  onTestEnd(test, result) {
    // Omit stacks, source frames, browser call logs and generated auth values.
    console.log(`isolated-upgrade: ${result.status}`);
    if (result.errors?.length) {
      const out=path.resolve(import.meta.dirname,'../evidence');fs.mkdirSync(out,{recursive:true});
      fs.writeFileSync(path.join(out,'failure-types.json'),JSON.stringify({status:result.status,error_count:result.errors.length,details:'See bounded phase/settings/build/pod evidence; raw stack and private source frames omitted'},null,2)+'\n');
    }
  }
  onError() { console.log('isolated-upgrade: harness load or infrastructure error; raw private source diagnostics omitted'); }
  onStdOut() {}
  onStdErr() {}
}

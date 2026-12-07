import fs from 'node:fs';
import path from 'node:path';
import {errorSummary} from './error_summary.mjs';
export default class CompactReporter {
  onBegin(config, suite) { console.log(`isolated-upgrade: discovered ${suite.allTests().length} test`); }
  onTestEnd(test, result) {
    // Omit stacks, source frames, browser call logs and generated auth values.
    console.log(`isolated-upgrade: ${result.status}`);
    if (result.errors?.length) {
      const out=path.resolve(import.meta.dirname,'../evidence');fs.mkdirSync(out,{recursive:true});
      let context={};try{context=JSON.parse(fs.readFileSync(path.join(out,'progress.json')));}catch{}
      fs.writeFileSync(path.join(out,'failure-types.json'),JSON.stringify({status:result.status,error_count:result.errors.length,
        errors:result.errors.map(error=>errorSummary(error,context)),details:'Only fixed stage/type/frame metadata and approved assertion scalars; no response body or private source'},null,2)+'\n');
    }
  }
  onError(error) {
    console.log('isolated-upgrade: harness load or infrastructure error; raw private source diagnostics omitted');
    const out=path.resolve(import.meta.dirname,'../evidence');fs.mkdirSync(out,{recursive:true});
    fs.writeFileSync(path.join(out,'harness-load-error.json'),JSON.stringify(errorSummary(error,{phase:'harness-load'}),null,2)+'\n');
  }
  onStdOut() {}
  onStdErr() {}
}

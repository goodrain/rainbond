"""Persist actual reusable outputs for exact, read-only intent tracking."""
import json
import os
from pathlib import Path
import sys

from dev_build_proof import canonical,require,sha


def collect(environment,request,resolver,wire):
    require(environment.get('RELEASE_MODE')in('test','production'),'explicit release mode required for trace')
    if request is not None:
        require(request['caller']['repository']==environment['GITHUB_REPOSITORY']
            and request['caller']['run_id']==int(environment['GITHUB_RUN_ID'])
            and request['caller']['source_sha']==(environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA']),
            'request belongs to another current workflow caller')
    value={'schema_version':1,'kind':'rainbond-release-trace','mode':environment.get('RELEASE_MODE'),
        'intent_id':environment.get('RELEASE_INTENT_ID'),'handoff_id':environment.get('HANDOFF_ID'),
        'caller':{'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
            'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA']},
        'continuation_job_result':environment.get('CONTINUATION_JOB_RESULT'),'ready':False,'state':'pending',
        'request_sha256':sha(canonical(request))if request is not None else None,'plan_ref':None,'result_ref':None,
        'formal_release':False,'customer_deployed':False}
    import continuation_contract as c
    for field in('plan_ref','result_ref'):
        text=environment.get(field.upper(),'')
        if text:
            ref=wire.decode_ref(text);c.validate_ref(ref);value[field]=ref
    if value['continuation_job_result']!='success':value['state']='failed';return value
    if environment.get('OFFLINE_READY')=='true':
        require(request is not None and value['result_ref']is not None,'actual complete offline result ref missing')
        raw=resolver.read(value['result_ref']);result=json.loads(raw)
        require(result.get('kind')=='rainbond-offline-continuation-result'and result.get('ready')is True
            and result.get('request_sha256')==value['request_sha256']
            and result.get('original_online_manifest')==request['online_manifest']and result.get('original_lock')==request['lock']
            and result.get('original_platform_producer')==request['platform']['producer']
            and result.get('formal_release')is False and result.get('customer_deployed')is False,
            'actual continuation result belongs to another request or publication scope')
        value.update(ready=True,state='offline_verified',offline_descriptor=result['offline_descriptor'])
    else:
        require(value['plan_ref']is not None,'successful continuation must expose its original plan')
        resolver.read(value['plan_ref']);value['state']='planned'
    return value


def main():
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import offline_inputs,offline_wire
    root=Path(os.environ['RUNNER_TEMP'])/'release-trace';root.mkdir(mode=0o700,exist_ok=True)
    request=Path('offline-request/request.json');body=json.loads(request.read_bytes())if request.is_file()else None
    resolver=offline_inputs.Resolver(root/'resolved',os.environ)
    value=collect(os.environ,body,resolver,offline_wire)
    (root/'trace.json').write_bytes(canonical(value))


if __name__=='__main__':main()

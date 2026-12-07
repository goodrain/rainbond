"""Record the exact independently dispatched publication run without waiting."""
import json
import os
from pathlib import Path
import subprocess
import sys

from dev_build_proof import canonical,require,sha
from release_build_proof import decode
import workflow_receipts


def dispatch(encoded,tag,environment,api):
    reference=decode(encoded);repo=environment['GITHUB_REPOSITORY']
    require(repo==workflow_receipts.REPOSITORY and reference.get('repository')==repo
        and reference.get('version')==tag and reference.get('offline_inputs',{}).get('mode')=='production'
        and reference.get('run_id')==environment['GITHUB_RUN_ID']
        and reference.get('run_attempt')==int(environment['GITHUB_RUN_ATTEMPT'])
        and reference.get('workflow_source')==(environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA']),
        'handoff must originate from the current complete production producer')
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import release_intent
    intent=release_intent.create(tag,repo,environment['GITHUB_RUN_ID'])['id']
    correlation=sha(canonical([intent,reference['run_id'],reference['run_attempt'],reference['file_sha256']]))
    inputs={'tag':tag,'mode':'production','dry_run':'false','producer_ref_ap':encoded,
        'release_intent_id':intent,'handoff_id':correlation}
    receipt=workflow_receipts.dispatch('release-publish.yml',inputs,api,
        environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA'])
    return {'schema_version':1,'kind':'rainbond-release-handoff','intent_id':intent,'handoff_id':correlation,
        'mode':'production','parent':{'run_id':int(reference['run_id']),'attempt':reference['run_attempt'],
            'source_sha':reference['workflow_source']},'publication':receipt,'ready':False,'formal_publication_claimed':False}


def main():
    def api(method,path,body):
        argv=['gh','api','-X',method,'-H','X-GitHub-Api-Version: 2026-03-10',path]
        if body is not None:argv+=['--input','-']
        done=subprocess.run(argv,input=canonical(body)if body is not None else None,capture_output=True,timeout=60)
        require(done.returncode==0,'handoff dispatch failed; do not infer or blindly redispatch a run')
        return json.loads(done.stdout)
    value=dispatch(os.environ['PRODUCER_REF_AP'],os.environ['TAG'],os.environ,api)
    root=Path(os.environ['RUNNER_TEMP'])/'release-handoff';root.mkdir(mode=0o700,exist_ok=True)
    (root/'handoff.json').write_bytes(canonical(value))


if __name__=='__main__':main()

#!/usr/bin/env python3
"""Assemble C v2 only from verified producer and upstream asset machine outputs."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess

from dev_build_proof import canonical,require,sha
from release_build_proof import load

MAX_INPUT=60*1024


def caller(env):
    reference=env.get('GITHUB_WORKFLOW_REF','')
    match=re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml)@.+',reference)
    require(match is not None,'actual caller workflow identity unavailable')
    require(re.fullmatch('[1-9][0-9]*',env.get('GITHUB_RUN_ID',''))and re.fullmatch('[1-9][0-9]*',env.get('GITHUB_RUN_ATTEMPT','')),'actual caller run/attempt unavailable')
    return {'repository':env['GITHUB_REPOSITORY'],'run_id':int(env['GITHUB_RUN_ID']),
        'attempt':int(env['GITHUB_RUN_ATTEMPT']),'source_sha':env.get('GITHUB_WORKFLOW_SHA')or env['GITHUB_SHA'],
        'workflow_path':match[1]}


def assemble(producer,assets,identity,validate_request,execution='plan'):
    # These are the actual names in C REQUEST.schema.json. No empty refs,
    # invented baseline rows or normalized copies of original producer bytes.
    require(set(producer)=={'mode','intent','platform','online_manifest','lock','online_gates'},'normal producer typed outputs incomplete')
    require(set(assets)=={'roi_assets','runtime_kit','tools','cnb_parts'},'upstream typed ROI/runtime/tool outputs incomplete')
    require(execution=='plan'or(execution=='execute_test'and producer['mode']=='test'),'this hook cannot execute production publication')
    value={'schema_version':2,'kind':'rainbond-offline-continuation-request','mode':producer['mode'],
        'execution':execution,'intent':producer['intent'],'caller':identity,
        'online_manifest':producer['online_manifest'],'lock':producer['lock'],'online_gates':producer['online_gates'],
        'platform':producer['platform'],**assets}
    validate_request(value)
    raw=canonical(value);require(len(raw)<=MAX_INPUT,'C request exceeds60KiB; metadata bodies must stay behind immutable refs')
    inputs={'request_json':raw.decode(),'request_sha256':sha(raw),'execute':execution=='execute_test'}
    require(len(canonical(inputs))<=MAX_INPUT,'GHA decoded/wire input budget exceeds60KiB')
    return value,raw,inputs


def contract(path,expected):
    path=Path(path);require(path.is_file()and not path.is_symlink()and sha(path.read_bytes())==expected,'C validator source differs from its reviewed SHA')
    spec=importlib.util.spec_from_file_location('fixed_offline_contract',path);module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module);return module.validate_request


def dispatch(inputs,api,repository='goodrain/rainbond'):
    workflow='cnb-offline-continuation.yml'
    registered=api('GET','repos/'+repository+'/actions/workflows/'+workflow,None)
    require(registered.get('path')=='.github/workflows/'+workflow and registered.get('state')=='active','actual C workflow is not installed/active')
    return api('POST','repos/'+repository+'/actions/workflows/'+workflow+'/dispatches',
        {'ref':'main','inputs':inputs,'return_run_details':True})


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('assemble','dispatch'))
    for name in ('producer','assets','contract','contract-sha256','output'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--execute-test',action='store_true');args=parser.parse_args()
    validate=contract(args.contract,args.contract_sha256)
    value,raw,inputs=assemble(load(args.producer),load(args.assets),caller(os.environ),validate,'execute_test'if args.execute_test else'plan')
    destination=Path(args.output);destination.mkdir(parents=True,exist_ok=True)
    (destination/'request.json').write_bytes(raw);(destination/'request.sha256').write_text(sha(raw)+'\n')
    if args.command=='dispatch':
        def api(method,path,body):
            command=['gh','api','-X',method,'-H','X-GitHub-Api-Version: 2026-03-10',path]
            if body is not None:command+=['--input','-']
            result=subprocess.run(command,input=canonical(body)if body is not None else None,capture_output=True,timeout=60)
            require(result.returncode==0,'C workflow request failed; no token or raw response is exposed')
            return json.loads(result.stdout)
        receipt=dispatch(inputs,api);require(type(receipt.get('workflow_run_id'))is int and receipt['workflow_run_id']>0,'C actual run receipt unavailable; do not blind redispatch')
        (destination/'dispatch-receipt.json').write_bytes(canonical(receipt))


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('offline request rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

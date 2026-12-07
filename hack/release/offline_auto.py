"""Call C's real source preparation and assemble its versioned request outputs."""
import argparse
import copy
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

from dev_build_proof import canonical,require,sha
from release_build_proof import load,write
from offline_request import caller
import workflow_receipts

PREPARE_WORKFLOW='cnb-offline-prepare-inputs.yml'
PREPARE_ARTIFACT='cnb-offline-preparation-{run_id}.{attempt}'


def source_request(producer,fixed,assets,resolver):
    """Fill original release identities into C's fixed source schema, then validate."""
    source=copy.deepcopy(fixed)
    require(source.get('mode')==producer['mode']and all(source['base_inputs'].get(name)==producer[name]
        for name in('intent','online_manifest','lock','online_gates','platform')),
        'automatically generated source inputs do not match the current producer and native/security gate')
    raw=canonical(source);assets.validate_source(raw,sha(raw),resolver)
    # Every per-release base reference came from the current immutable producer.
    base=source['base_inputs'];gates=json.loads(resolver.read(base['online_gates']))
    c=assets.c
    c.exact(gates,('schema_version','kind','online_manifest_sha256','lock_sha256','producer','successful_jobs','producer_records'))
    c.require(gates['schema_version']==1 and gates['kind']=='rainbond-online-acceptance-gates'
        and gates['online_manifest_sha256']==base['online_manifest']['sha256']and gates['lock_sha256']==base['lock']['sha256'],
        'fixed native/security gate must bind the original online manifest and lock')
    c.validate_jobs(json.loads(resolver.read(gates['producer_records'])),gates['producer'],gates['successful_jobs'])
    return source,raw


def prepare(producer,fixed,identity,source_sha,assets,wire,api,resolver,*,execution='plan',wait_seconds=9000,record=None):
    require(execution in('plan','execute_test'),'only C append-only test execution is supported')
    source,raw=source_request(producer,fixed,assets,resolver)
    record=record or(lambda name,value:None);record('source',source)
    inputs={'source_json':wire.encode_bytes(raw),'source_sha256':wire.encode_sha(sha(raw))}
    require(len(raw)<=60*1024 and len(canonical(inputs))<=60*1024,'preparation request exceeds60KiB')
    receipt=workflow_receipts.dispatch(PREPARE_WORKFLOW,inputs,api,source_sha)
    record('dispatch',receipt)
    require((receipt['repository'],receipt['run_id'])!=(identity['repository'],identity['run_id']),
        'source preparation must not wait for the current caller')
    prepared,reference=workflow_receipts.result(receipt,PREPARE_WORKFLOW,source_sha,PREPARE_ARTIFACT,
                                               'preparation.json',resolver,wait_seconds=wait_seconds)
    require(prepared.get('source_sha256')==sha(raw)and prepared.get('mode')==source['mode']
            and prepared.get('base_inputs')==source['base_inputs']and prepared.get('ready')is False
            and prepared.get('formal_release')is False and prepared.get('production_roi_urls_changed')is False,
            'original preparation source/refs or publication scope differs')
    for name in('runtime_kit_ref','tools_ref'):
        ref=prepared[name]
        require(ref.get('kind')=='github_artifact'and ref.get('repository')==receipt['repository']
                and ref.get('run_id')==receipt['run_id']and ref.get('attempt')==receipt['attempt'],
                'prepared code/tool metadata must name the exact original preparation run')
        resolver.read(ref)
    record('prepared',prepared);record('preparation-ref',reference)
    request=assets.assemble(prepared,identity,execution=execution)
    record('request',request)
    request_raw=canonical(request)
    output={'request_json':wire.encode_bytes(request_raw),'request_sha256':wire.encode_sha(sha(request_raw)),
            'execute':execution=='execute_test'}
    require(len(request_raw)<=60*1024 and len(canonical(output))<=60*1024,'continuation request exceeds60KiB')
    return {'source':source,'source_sha256':sha(raw),'dispatch':receipt,'preparation_ref':reference,
            'prepared':prepared,'request':request,'inputs':output,'ready':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in('producer','sources','code-root','output'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--execute-test',action='store_true');args=parser.parse_args()
    code_root=Path(args.code_root).resolve();require(code_root.is_dir(),'C source directory unavailable')
    sys.path.insert(0,str(code_root))
    assets=importlib.import_module('offline_asset_prepare');wire=importlib.import_module('offline_wire')
    reader=importlib.import_module('offline_inputs')
    identity=caller(os.environ)
    def api(method,path,body):
        if method=='GET':
            require(body is None,'read-only preparation API body rejected')
            return resolver.api('/'+path)
        command=['gh','api','-X',method,'-H','X-GitHub-Api-Version: 2026-03-10',path]
        if body is not None:command+=['--input','-']
        result=subprocess.run(command,input=canonical(body)if body is not None else None,capture_output=True,timeout=60)
        require(result.returncode==0,'exact preparation API request failed; no raw response is exposed')
        return json.loads(result.stdout)
    output=Path(args.output);output.mkdir(parents=True,exist_ok=True)
    resolver=reader.Resolver(output/'resolved',os.environ)
    value=prepare(load(args.producer),load(args.sources),identity,identity['source_sha'],assets,wire,api,resolver,
                  execution='execute_test'if args.execute_test else'plan',record=lambda name,value:write(output/(name+'.json'),value))
    for name in('source','dispatch','prepared','request'):write(output/(name+'.json'),value[name])
    write(output/'preparation-ref.json',value['preparation_ref'])
    with open(os.environ['GITHUB_OUTPUT'],'a')as stream:
        for name,value in value['inputs'].items():
            text=str(value).lower()if isinstance(value,bool)else value
            stream.write(name+'='+text+'\n')


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('automatic offline preparation rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

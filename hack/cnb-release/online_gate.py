"""Export C gates from the original accepted native/security jobs and raw bytes."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re

import continuation_contract as c
import offline_wire

ARCHES=('amd64','arm64')
REQUIRED_STEPS=('Verify the native BuildKit engine and Kubernetes compatibility',
                'Scan environment images and build/run/scan the native applications')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def sha(raw):return hashlib.sha256(raw).hexdigest()


def accepted_online(manifest,lock=None,lock_sha256=None):
    import online,inventory,buildkit_proof
    if manifest.get('online_readiness',{}).get('schema_version')==2:
        if lock is None or lock_sha256 is None:
            raise ValueError('release candidate acceptance requires its original dependency lock and checksum')
        return online.verify_candidate(manifest,inventory,buildkit_proof,lock,lock_sha256)
    return online.verify(manifest,inventory,buildkit_proof)


def capture(state,files,api,verify=None):
    raw,lock=files['manifest.json'],files['lock.json'];manifest=json.loads(raw)
    c.require(sha(raw)==state['candidate']['manifest_sha256']and sha(lock)==state['lock']['sha256']
        and manifest.get('release')==state['version']and manifest.get('lock_sha256')==sha(lock)
        and manifest.get('smoke_architectures')==list(ARCHES)
        and set(manifest.get('buildkit_smoke',{}))==set(ARCHES),'original accepted native manifest/lock differs')
    accepted=verify(manifest)if verify is not None else accepted_online(manifest,json.loads(lock),sha(lock))
    c.require(accepted is True,'original native/security acceptance rejected')
    original=state['candidate']['producer'];repository=state.get('repository','goodrain/rainbond')
    base='repos/'+repository+'/actions/runs/'+original['id']+'/attempts/'+str(original['attempt'])
    run=api('GET',base)
    c.require(run.get('head_sha')==original['source']and run.get('head_branch')=='main'
        and run.get('event')=='workflow_dispatch'and run.get('path')in(
            '.github/workflows/release.yml','.github/workflows/prepare-cnb-release.yml'),
        'original native/security workflow source differs')
    identity={'repository':repository,'run_id':int(original['id']),'attempt':original['attempt'],
        'source_sha':original['source'],'workflow_path':run['path']}
    jobs=[]
    for page in range(1,11):
        rows=api('GET',base+'/jobs?per_page=100&page='+str(page)).get('jobs')
        c.require(isinstance(rows,list)and len(jobs)+len(rows)<=500,'original native job API exceeds bound');jobs+=rows
        if len(rows)<100:break
    required={}
    for arch in ARCHES:
        matches=[j for j in jobs if j.get('name','').endswith('smoke-'+arch+' / smoke')
                 or j.get('name','').endswith('cnb-online-native-'+arch)]
        c.require(len(matches)==1,'one original native/security job per architecture required')
        job=matches[0]
        for name in REQUIRED_STEPS:
            steps=[s for s in job.get('steps',[])if s.get('name')==name]
            c.require(len(steps)==1 and steps[0].get('status')=='completed'and steps[0].get('conclusion')=='success',
                'original native engine or application/image security step did not succeed')
        required['native-security/'+arch]=job['id']
    records={'run':copy.deepcopy(run),'jobs':copy.deepcopy(jobs)}
    c.validate_jobs(records,identity,required)
    build={'schema_version':1,'kind':'rainbond-online-gate-capture','intent_id':state['id'],
        'online_manifest_sha256':sha(raw),'lock_sha256':sha(lock),'producer':identity,'successful_jobs':required,
        'records_sha256':sha(canonical(records))}
    return build,records


def make_gate(build,reference):
    c.validate_ref(reference);c.require(reference['sha256']==build['records_sha256'],'original API record bytes differ')
    return {'schema_version':1,'kind':'rainbond-online-acceptance-gates',
        'online_manifest_sha256':build['online_manifest_sha256'],'lock_sha256':build['lock_sha256'],
        'producer':build['producer'],'successful_jobs':build['successful_jobs'],'producer_records':reference}


def validate_reference(reference,manifest_sha,lock_sha,resolver,fresh=True):
    c.validate_ref(reference);raw=resolver.read(reference);value=json.loads(raw)
    c.exact(value,('schema_version','kind','online_manifest_sha256','lock_sha256','producer','successful_jobs','producer_records'))
    c.require(value['schema_version']==1 and value['kind']=='rainbond-online-acceptance-gates'
        and value['online_manifest_sha256']==manifest_sha and value['lock_sha256']==lock_sha,
        'native/security gate belongs to another online manifest or lock')
    records=json.loads(resolver.read(value['producer_records']));c.validate_jobs(records,value['producer'],value['successful_jobs'])
    if fresh:c.validate_jobs(resolver.records(value['producer']),value['producer'],value['successful_jobs'])
    return raw


def artifact_reference(file,environment,api):
    id=int(environment['GATE_ARTIFACT_ID']);name=environment['GATE_ARTIFACT_NAME'];c.require(id>0)
    item=api('GET','repos/'+environment['GITHUB_REPOSITORY']+'/actions/artifacts/'+str(id))
    c.require(item.get('id')==id and item.get('name')==name and item.get('expired')is False
        and item.get('workflow_run',{}).get('id')==int(environment['GITHUB_RUN_ID'])
        and item['workflow_run'].get('head_sha')==(environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA']),
        'actual online-gate Artifact identity differs')
    raw=Path(file).read_bytes()
    return {'kind':'github_artifact','repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'artifact_id':id,'name':name,'file':Path(file).name,
        'sha256':sha(raw),'size':len(raw)}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('prepare','bind','store'))
    parser.add_argument('--version',required=True);parser.add_argument('--output',required=True);args=parser.parse_args()
    import release_entry,release_intent,offline_inputs
    api=release_entry.API(os.environ.get('GH_TOKEN'))
    identity=release_intent.create(args.version,os.environ['GITHUB_REPOSITORY'],os.environ['GITHUB_RUN_ID'])['id']
    store=release_entry.Journal(api,os.environ['GITHUB_REPOSITORY'],identity);previous=store.load()
    c.require(previous is not None,'original accepted release request missing');state=previous['state']
    c.require(os.environ.get('CONTINUATION_ID')==state['id']and state['mode']=='production'and state.get('e2e')is not None,
        'gate capture must resume the accepted production intent')
    root=Path(args.output);root.mkdir(parents=True,exist_ok=True)
    if args.command=='prepare':
        reused=state.get('online_gate_ref')
        if reused:
            reader=offline_inputs.Resolver(root/'reused',os.environ)
            validate_reference(reused,state['candidate']['manifest_sha256'],state['lock']['sha256'],reader)
        else:
            build,records=capture(state,previous['files'],api)
            (root/'gate-build.json').write_bytes(canonical(build));(root/'records.json').write_bytes(canonical(records))
            (root/'native-manifest.json').write_bytes(previous['files']['manifest.json'])
        with open(os.environ['GITHUB_OUTPUT'],'a')as out:out.write('reused='+str(bool(reused)).lower()+'\n')
    elif args.command=='bind':
        build=json.loads((root/'gate-build.json').read_bytes())
        reference=artifact_reference(root/'records.json',os.environ,api)
        (root/'online-gates.json').write_bytes(canonical(make_gate(build,reference)))
    else:
        reference=artifact_reference(root/'online-gates.json',os.environ,api)
        reader=offline_inputs.Resolver(root/'stored',os.environ)
        validate_reference(reference,state['candidate']['manifest_sha256'],state['lock']['sha256'],reader)
        c.require(state.get('online_gate_ref')in(None,reference),'original online gate ref is immutable')
        state['online_gate_ref']=reference;store.save(state,previous['files'],expected=previous['revision'])


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,KeyError)as error:
        raise SystemExit('online gate rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

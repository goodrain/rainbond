"""Publish only after original producer and complete C acceptance have succeeded."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from dev_build_proof import canonical,require,sha
from release_build_proof import command,load


def authorize(mode,proof,producer,request,result_ref,resolver,api,image_digest=None):
    require(mode=='production'and producer['mode']=='production'and proof.get('test_only')is False,
        'explicit test mode or test producer cannot publish Release/tags/latest')
    import continuation_contract as c
    c.validate_request(request);c.validate_ref(result_ref)
    result=json.loads(resolver.read(result_ref))
    require(result.get('schema_version')==2 and result.get('kind')=='rainbond-offline-continuation-result'
        and result.get('ready')is True and result.get('formal_release')is False and result.get('customer_deployed')is False
        and result.get('request_sha256')==sha(canonical(request))
        and result.get('original_online_manifest')==producer['online_manifest']
        and result.get('original_lock')==producer['lock']and result.get('online_gates')==producer['online_gates']
        and result.get('original_platform_producer')==producer['platform']['producer']
        and result.get('original_platform_provenance')==producer['platform']['provenance'],
        'complete offline result is missing or belongs to another original release')
    c.validate_final_parent(request,resolver.records(request['platform']['producer']))
    require(set(result.get('native_consumers',{}))=={'amd64','arm64'},'both actual native consumer receipts required')
    for arch,row in result['native_consumers'].items():
        require(all(row['producer'].get(k)==request['caller'][k]for k in('repository','run_id','source_sha','workflow_path')),
            'native consumer belongs to another continuation caller')
        actual=resolver.records(row['producer']);c.validate_jobs(actual,row['producer'],{arch:row['job_id']})
        native=[j for j in actual['jobs']if j['id']==row['job_id']]
        require(len(native)==1 and native[0].get('name','').endswith('offline-consume ('+arch+')'),
            'actual native consumer job architecture differs')
        body=json.loads(resolver.read(row['receipt']))
        require(body.get('original_roi_binary_help_executed')is True and body.get('platform19_graph_verified')is True
            and body.get('fixture_only')is not True,'actual native consumption has not succeeded')
    for key in('offline_descriptor','offline_cnb','offline_set','publications','final_parent_records'):
        c.validate_ref(result[key]);resolver.read(result[key])
    for owner in('rainbond','rainbond-console','rainbond-ui','rainbond-operator'):
        expected=proof['source_origins'][owner]
        require(expected['kind']=='git'and expected['repository']=='https://github.com/goodrain/'+owner
            and api('GET','repos/goodrain/'+owner+'/commits/main')['sha']==expected['commit'],
            'source main moved after the accepted producer; rerun source/E2E acceptance')
    refs=proof.get('registry_refs',[])
    require(len(refs)==15 and len({r['role']for r in refs})==8,'complete original8role/15ref production receipt required')
    image_digest=image_digest or(lambda image:command(['crane','digest',image]).decode().strip())
    for row in refs:
        image,expected=row['reference'].rsplit('@',1)
        require(image_digest(image)==expected,'published image tag changed after offline consumption')
    existing=api('GET','repos/goodrain/rainbond/git/ref/tags/'+proof['tag'],missing=True)
    if existing is not None:
        tag=existing['object']
        for _ in range(4):
            if tag.get('type')=='commit':break
            require(tag.get('type')=='tag','existing formal tag has an unsupported target')
            tag=api('GET','repos/goodrain/rainbond/git/tags/'+tag['sha'])['object']
        require(tag.get('type')=='commit'and tag.get('sha')==proof['source_origins']['rainbond']['commit'],
            'existing formal tag differs from the offline-accepted source')
    return result


def publish(mode,tag,proof,binding,manifest,runner=subprocess.run,api=None):
    require(mode=='production'and proof.get('test_only')is False and
        re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',tag)and proof['tag']==tag
        and binding['mode']=='production'and binding['intent']['release']==tag,'test mode or formal release identity differs')
    def run(argv):
        done=runner(argv,capture_output=True,timeout=180)
        require(done.returncode==0,'formal publication request failed; inspect the original run before retry')
        return done.stdout
    # No mutation is reachable from authorize(mode=test). The environment-gated
    # workflow calls this function only after that complete check returns.
    target=proof['source_origins']['rainbond']['commit'];notes=binding.get('release_notes','')
    manifest=Path(manifest);require(manifest.name=='cnb-release.json'and manifest.is_file(),'original online snapshot required')
    checksum=manifest.with_suffix('.json.sha256');checksum.write_text(sha(manifest.read_bytes())+'  cnb-release.json\n')
    if api is None:
        import release_entry
        api=release_entry.API(os.environ.get('GH_TOKEN'))
    existing=api('GET','repos/goodrain/rainbond/releases/tags/'+tag,missing=True)
    if existing is None:
        argv=['gh','release','create',tag,str(manifest),str(checksum),'--repo','goodrain/rainbond','--target',target,'--title',tag]
        if notes:
            path=Path(os.environ['RUNNER_TEMP'])/'accepted-release-notes.md';path.write_text(notes);argv+=['--notes-file',str(path)]
        else:argv+=['--generate-notes']
        run(argv)
    else:
        require(existing.get('tag_name')==tag and existing.get('name')==tag and existing.get('draft')is False and existing.get('prerelease')is False
            and(not notes or existing.get('body')==notes),'existing Release metadata differs from the approved publication')
        reference=api('GET','repos/goodrain/rainbond/git/ref/tags/'+tag,missing=True)
        require(reference is not None,'existing Release is missing its source tag')
        resolved=reference['object']
        for _ in range(4):
            if resolved.get('type')=='commit':break
            require(resolved.get('type')=='tag','existing Release tag has an unsupported target')
            resolved=api('GET','repos/goodrain/rainbond/git/tags/'+resolved['sha'])['object']
        require(resolved.get('type')=='commit'and resolved.get('sha')==target,'existing Release tag source differs')
        for path in(manifest,checksum):
            expected=path.read_bytes();assets=[a for a in existing.get('assets',[])if a.get('name')==path.name]
            require(len(assets)==1,'existing Release is missing a unique original CNB asset')
            asset=assets[0]
            require(type(asset.get('id'))is int and asset['id']>0 and asset.get('state')=='uploaded'
                and type(asset.get('size'))is int and asset['size']==len(expected),'existing Release CNB asset is incomplete')
            actual=run(['gh','api','repos/goodrain/rainbond/releases/assets/'+str(asset['id']),
                '--header','Accept: application/octet-stream'])
            require(actual==expected,'existing Release CNB asset bytes differ from the approved snapshot')
    run(['gh','workflow','run','trigger-downstream-releases.yml','--repo','goodrain/rainbond','--ref','main',
        '-f','tag='+tag,'-f','rainbond_release_url=https://github.com/goodrain/rainbond/releases/tag/'+tag,
        '-f','console_target='+proof['source_origins']['rainbond-console']['commit'],
        '-f','ui_target='+proof['source_origins']['rainbond-ui']['commit'],
        '-f','operator_target='+proof['source_origins']['rainbond-operator']['commit']])


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in('mode','tag','proof','producer','bindings','request','code-root','work'):p.add_argument('--'+name,required=True)
    a=p.parse_args();sys.path.insert(0,str(Path(a.code_root).resolve()))
    import offline_inputs,offline_wire,release_entry
    proof,producer,binding,request=load(a.proof),load(a.producer),load(a.bindings),load(a.request)
    api=release_entry.API(os.environ.get('GH_TOKEN'));reader=offline_inputs.Resolver(a.work,os.environ)
    if a.mode=='production':
        import platform_runtime_security,release_build_proof
        if platform_runtime_security.required(a.tag):
            original=load(Path(a.proof).with_name('producer-reference.json'))
            fresh=release_build_proof.fetch_reference(release_build_proof.encode(original),a.tag,Path(a.work)/'final-producer',producer_only=True,resolver=reader)
            require(canonical(fresh)==canonical(proof),'final original producer bytes differ from preparation')
            require(Path(a.proof).read_bytes()==Path(a.work,'final-producer/release-provenance.json').read_bytes(),
                    'original raw producer bytes changed after preparation')
    require(os.environ.get('OFFLINE_READY')=='true','C did not report complete offline acceptance')
    reference=offline_wire.decode_ref(os.environ.get('OFFLINE_RESULT_REF',''))
    result=authorize(a.mode,proof,producer,request,reference,reader,api)
    manifest=Path(a.work)/'cnb-release.json';manifest.write_bytes(reader.read(producer['online_manifest']))
    publish(a.mode,a.tag,proof,binding,manifest,api=api)
    Path(a.work,'accepted-offline-result.json').write_bytes(canonical(result))


if __name__=='__main__':
    try:main()
    except(ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('offline publication gate rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

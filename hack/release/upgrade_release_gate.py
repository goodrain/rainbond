"""Bind a real isolated 6.12 upgrade to the exact normal 6.13 producer."""
import json
import importlib.util
from datetime import datetime
import os
from pathlib import Path
import re
import sys

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import continuation_contract as c
import offline_inputs
import workflow_receipts
from dev_build_proof import canonical,require,sha
from release_build_proof import decode,ROLES,ARCHES,REPOSITORIES

VERSION='v6.13.0-release'
WORKFLOW='cnb-upgrade-612-613.yml'
BASELINE='docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433'
LANGUAGES={'java','nodejs','python','golang','php','dotnet'}
_policy_spec=importlib.util.spec_from_file_location('_rainbond_upgrade_target_policy',Path(__file__).with_name('release.py'))
require(_policy_spec is not None and _policy_spec.loader is not None,'canonical upgrade target policy is missing')
_policy=importlib.util.module_from_spec(_policy_spec);_policy_spec.loader.exec_module(_policy)
UPGRADE_ROLES=dict(_policy.UPGRADE_COMPONENTS)
require(set(UPGRADE_ROLES)=={'rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'},'normal upgrade must retain MQ and update exactly four targets')


def source_commits(proof,expected=None):
    origins=proof.get('source_origins',{});result={}
    for name in REPOSITORIES:
        row=origins.get(name,{})
        require(row.get('kind')=='git' and row.get('repository')=='https://github.com/goodrain/'+name
                and c.commit(row.get('commit')),'upgrade candidate source origin differs')
        result[name]=row['commit']
    require(expected is None or result==expected,'upgrade candidate differs from reviewed source commits')
    return result


def candidate_images(proof):
    require(proof.get('schema_version')==2 and proof.get('kind')=='rainbond-normal-release-platform-producer'
            and proof.get('test_only')is False and proof.get('tag')==VERSION,'real production 6.13 producer required')
    images=proof.get('images',{});refs=proof.get('registry_refs',[]);roles=set(ROLES.values())
    require(isinstance(images,dict) and set(images)==roles and isinstance(refs,list) and len(refs)==15
            and all(isinstance(row,dict)for row in refs) and {row.get('role')for row in refs}==roles,
            'complete eight-role fifteen-reference producer required, including the new-install MQ')
    for role in roles:
        row=images[role];require(isinstance(row,dict),'original producer image record required')
        image=row.get('image','');pattern=re.escape(role)+':'+re.escape(VERSION)+'@sha256:[a-f0-9]{64}'
        require(isinstance(image,str) and re.fullmatch('docker.io/rainbond/'+pattern,image),
                'actual primary producer image digest required')
        aliases=[ref for ref in refs if ref['role']==role]
        primary=[ref for ref in aliases if ref.get('reference')==image and ref.get('alias_of')is None]
        require(len(primary)==1 and len(aliases)==(1 if role=='rainbond-ui'else 2),
                'one actual primary producer image and complete alias coverage required')
        if role!='rainbond-ui':
            mirrors=[ref for ref in aliases if ref.get('alias_of')==image]
            require(len(mirrors)==1 and isinstance(mirrors[0].get('reference'),str)
                    and re.fullmatch('registry.cn-hangzhou.aliyuncs.com/goodrain/'+pattern,mirrors[0]['reference']),
                    'actual bound mirror image digest required')
    return {target:images[role]['image']for target,role in UPGRADE_ROLES.items()}


def candidate_native(proof,architecture):
    """Use the original producer's child/config digests, never a tag lookup."""
    require(architecture in ARCHES,'unsupported native upgrade architecture')
    candidate=candidate_images(proof);result={}
    for target,role in UPGRADE_ROLES.items():
        image=candidate[target];row=proof['images'][role];base=image.rsplit('@',1)[0]
        native=row.get('children',{}).get(architecture,'');config=row.get('configs',{}).get(architecture,'')
        require(isinstance(native,str) and re.fullmatch(re.escape(base)+'@sha256:[a-f0-9]{64}',native)
                and isinstance(config,str) and re.fullmatch('sha256:[a-f0-9]{64}',config),
                'original producer native child/config digests required')
        digest=native.rsplit('@',1)[1]
        result[target]={'native_digest':digest,'accepted_image_ids':{digest,config,image.rsplit('@',1)[1]}}
    return result


def artifact_files(ref,identity,reader):
    """Read a single actual artifact ZIP; return only bounded JSON members."""
    c.validate_ref(ref);base='/repos/'+ref['repository']+'/actions/artifacts/'+str(ref['artifact_id'])
    require(ref['repository']==identity['repository'] and ref['run_id']==identity['run_id'] and ref['attempt']==identity['attempt'],
            'upgrade evidence artifact producer differs')
    item=reader.api(base);checksum=item.get('digest','')
    require(item.get('id')==ref['artifact_id'] and item.get('name')==ref['name'] and item.get('expired')is False
            and item.get('workflow_run',{}).get('id')==identity['run_id']
            and item['workflow_run'].get('head_sha')==identity['source_sha']
            and type(item.get('size_in_bytes'))is int and 0<item['size_in_bytes']<=workflow_receipts.MAX_ZIP
            and re.fullmatch('sha256:[a-f0-9]{64}',checksum),'upgrade evidence artifact identity differs')
    url=offline_inputs.storage_redirect(reader.api(base+'/zip')['redirect'])
    raw=reader.public(url,item['size_in_bytes'])
    require(len(raw)==item['size_in_bytes'] and 'sha256:'+sha(raw)==checksum,'upgrade evidence ZIP bytes differ')
    def read(name):
        value,body=workflow_receipts.metadata(raw,name)
        if name==ref['file']:require(len(body)==ref['size'] and sha(body)==ref['sha256'],'original upgrade evidence file differs')
        return value
    read(ref['file']);return read


def _mq_uid(value):
    return isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',value)is not None


def _mq_image(value):
    component=r'[a-z0-9]+(?:[._-]+[a-z0-9]+)*'
    pattern=component+r'(?::[0-9]+)?(?:/'+component+r')*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[a-f0-9]{64})?'
    return isinstance(value,str) and 0<len(value)<=2048 and re.fullmatch(pattern,value)is not None


def _mq_started_at(value):
    if not isinstance(value,str) or re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})',value)is None:
        return False
    try:
        return datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is not None
    except ValueError:
        return False


def _mq_snapshot(value):
    c.exact(value,('schema_version','kind','scope','namespace','component','deployment','pods'))
    require(type(value['schema_version'])is int and value['schema_version']==1
            and value['kind']=='rainbond-mq-retention-snapshot','original retained MQ snapshot schema required')
    scope=value['scope'];c.exact(scope,('operation','updated_components','retained_component','policy'))
    require(scope['operation']=='online-upgrade' and scope['updated_components']==sorted(UPGRADE_ROLES)
            and scope['retained_component']=='rbd-mq' and scope['policy']=='retain-original-process',
            'retained MQ snapshot must cover only the four-role online upgrade')
    namespace=value['namespace'];c.exact(namespace,('name','uid'))
    require(namespace['name']=='rbd-system' and _mq_uid(namespace['uid']),'original retained MQ namespace required')
    component=value['component'];deployment=value['deployment'];pods=value['pods']
    c.exact(component,('name','uid','generation','image','spec_sha256'))
    require(component['name']=='rbd-mq' and _mq_uid(component['uid'])
            and type(component['generation'])is int and component['generation']>0
            and _mq_image(component['image']) and c.digest(component['spec_sha256']),
            'original retained MQ component identity required')
    c.exact(deployment,('name','uid','generation','template_sha256'))
    require(deployment['name']=='rbd-mq' and _mq_uid(deployment['uid'])
            and type(deployment['generation'])is int and deployment['generation']>0
            and c.digest(deployment['template_sha256']),'original retained MQ Deployment identity required')
    require(isinstance(pods,list) and 0<len(pods)<=500,'nonempty original retained MQ Pod identities required')
    uids=set();processes=set();names=set()
    for pod in pods:
        c.exact(pod,('uid','name','node_name','container'));container=pod['container']
        c.exact(container,('name','container_id','image_id','running_started_at','restart_count','ready'))
        require(_mq_uid(pod['uid']) and pod['uid']not in uids
                and isinstance(pod['name'],str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]',pod['name'])
                and pod['name']not in names and isinstance(pod['node_name'],str)
                and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]',pod['node_name']),
                'unique original retained MQ Pod and node identities required')
        require(isinstance(container['name'],str)
                and re.fullmatch(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?',container['name'])
                and container['ready']is True
                and isinstance(container['container_id'],str)
                and re.fullmatch(r'(?:containerd|docker|cri-o)://[A-Za-z0-9_.:-]{1,256}',container['container_id'])
                and isinstance(container['image_id'],str) and 0<len(container['image_id'])<=2048
                and re.fullmatch(r'[^\s]*sha256:[a-f0-9]{64}',container['image_id'])
                and _mq_started_at(container['running_started_at'])
                and type(container['restart_count'])is int and container['restart_count']>=0
                and container['container_id']not in processes,'original retained MQ process identity required')
        uids.add(pod['uid']);processes.add(container['container_id']);names.add(pod['name'])
    return {**value,'pods':sorted(pods,key=lambda pod:pod['uid'])}


def validate_retained_mq(retained):
    """Image equality alone cannot prove that the volatile broker survived."""
    c.exact(retained,('rbd-mq',));record=retained['rbd-mq'];c.exact(record,('before','after'))
    before=_mq_snapshot(record['before']);after=_mq_snapshot(record['after'])
    require(canonical(before)==canonical(after),
            'retained MQ component, workload, Pod and process identities must remain completely unchanged')
    return record


def validate_upgrade(read,candidate,architecture,native):
    result=read('result.json');status=read('run-status.json');pods=read('candidate-pods.json')
    require(isinstance(candidate,dict) and set(candidate)==set(UPGRADE_ROLES),
            'exactly four updated roles are required; MQ must be retained separately')
    require(result.get('actual_upgrade_executed')is True and result.get('complete')is True
            and result.get('architecture')==architecture and architecture in ARCHES and result.get('baseline')==BASELINE
            and result.get('candidate')==candidate
            and result.get('test_only',False)is False and result.get('execution_test_only',False)is False
            and result.get('platform_deployed',True)is True
            and result.get('coverage_gaps')==([{'language':'php','architecture':'arm64','kind':'unsupported'}]if architecture=='arm64'else []),
            'real complete same-candidate native upgrade required')
    validate_retained_mq(result.get('retained_components'))
    require(status.get('status')=='passed' and status.get('expected_status')=='passed'
            and all(status.get(k)is True for k in ('actual_test_body_executed','upgrade_request_acknowledged','candidate_pods_verified')),
            'upgrade test body and actual image verification did not pass')
    require(isinstance(pods,dict) and set(pods)==set(candidate)==set(native),'all four upgraded workload roles required')
    require(result.get('updated_components')==pods,'four updated component observations must match their original Pod evidence')
    for role,image in candidate.items():
        row=pods[role];require(row.get('native_digest')==native[role]['native_digest'] and row.get('pods'),
            'actual upgraded native workload proof missing')
        require(all(p.get('uid') and isinstance(p.get('imageID'),str)
                    and p['imageID'].rsplit('@',1)[-1].removeprefix('containerd://')in native[role]['accepted_image_ids']
                    and p.get('image')==image for p in row['pods']),
            'upgraded pods belong to another candidate')
    covered=set();rows=result.get('results');require(isinstance(rows,list),'actual language results missing')
    for row in rows:
        language=row.get('language');require(language in LANGUAGES,'unknown upgraded language result')
        if row.get('expected',{}).get('kind')not in ('retained','fallback'):continue
        name=row.get('name','');require(re.fullmatch('[a-z0-9-]+',name),'invalid actual upgraded component')
        before=read(name+'-before-build.json');after=read(name+'-after-build.json')
        require(before.get('service_id') and after.get('service_id')==before['service_id']
                and c.commit(row.get('commit')),'upgrade recreated the original application or source identity differs')
        for build in (before,after):
            require(build.get('git_commit')==row['commit'] and build.get('pod_uid')
                    and isinstance(build.get('actual_response'),str) and build['actual_response'].startswith('cnb-upgrade-accept ')
                    and build.get('images') and all(p.get('ready')is True for p in build['images']),
                    'actual before/after build, Ready pod and HTTP response required')
        covered.add(language)
    require(covered==LANGUAGES-({'php'}if architecture=='arm64'else set()),
            'all supported languages require actual before/after build and run success')
    return result


def current_producer(encoded,environment,reader):
    ref=decode(encoded);identity={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA'],
        'workflow_path':'.github/workflows/release.yml'}
    c.validate_identity(identity)
    require(ref.get('repository')==identity['repository']=='goodrain/rainbond' and ref.get('run_id')==str(identity['run_id'])
            and ref.get('run_attempt')==identity['attempt'] and ref.get('workflow_source')==identity['source_sha']
            and ref.get('version')==VERSION,'upgrade must follow this exact normal producer attempt')
    file=ref.get('offline_inputs',{}).get('platform',{}).get('provenance',{});c.validate_ref(file)
    require(file['repository']==identity['repository'] and file['run_id']==identity['run_id'] and file['attempt']==identity['attempt']
            and file['sha256']==ref.get('file_sha256') and file['artifact_id']==ref.get('artifact_id')
            and file['name']==ref.get('artifact_name') and file['file']==ref.get('file_name')=='release-provenance.json'
            and file['size']==ref.get('size'),'original producer file binding differs')
    proof=json.loads(reader.read(file));require(proof.get('producer')==identity,'actual producer evidence identity differs')
    candidate=candidate_images(proof);expected=json.loads(environment['EXPECTED_SOURCES']);sources=source_commits(proof,expected)
    platform=ref.get('offline_inputs',{}).get('platform',{});jobs=platform.get('native_jobs',{})
    require(platform.get('producer')==identity and set(jobs)=={role+'/'+arch for role in ROLES.values()for arch in ARCHES},
            'all original16 native job identities required')
    records=reader.records(identity)
    require(records['run'].get('head_branch')=='main' and records['run'].get('event')=='workflow_dispatch',
            'upgrade producer must be the actual normal main dispatch')
    aggregate=[j for j in records['jobs']if j.get('name')=='producer-receipt'or j.get('name','').endswith(' / producer-receipt')]
    require(len(aggregate)==1,'one actual aggregate native producer job required')
    c.validate_jobs(records,identity,{**jobs,'aggregate':aggregate[0]['id']})
    return ref,proof,candidate,sources,identity


def verify_child(ref,source_sha,proof,reader,architecture):
    require(architecture in ARCHES and ref.get('name')=='isolated-upgrade-'+architecture+'-'+str(ref.get('attempt'))
            and ref.get('file')=='result.json','original native upgrade result artifact required')
    identity={'repository':'goodrain/rainbond','run_id':ref['run_id'],'attempt':ref['attempt'],
              'source_sha':source_sha,'workflow_path':'.github/workflows/'+WORKFLOW}
    records=reader.records(identity);jobs={}
    for arch in ARCHES:
        matches=[j for j in records['jobs']if j.get('name')=='upgrade ('+arch+')']
        require(len(matches)==1,'both original native upgrade jobs required')
        jobs[arch]=matches[0]['id']
    require(records['run'].get('event')=='workflow_dispatch' and records['run'].get('head_branch')=='main',
            'actual isolated dual-architecture upgrade run required')
    c.validate_jobs(records,identity,jobs,final_parent=True)
    return validate_upgrade(artifact_files(ref,identity,reader),candidate_images(proof),architecture,candidate_native(proof,architecture))


def verify_children(refs,source_sha,proof,reader):
    require(isinstance(refs,dict) and set(refs)==set(ARCHES),'both native upgrade result refs required')
    for ref in refs.values():c.validate_ref(ref)
    require(len({(ref['repository'],ref['run_id'],ref['attempt'])for ref in refs.values()})==1,
            'both native upgrades must use the same exact dispatched run and attempt')
    return {arch:verify_child(refs[arch],source_sha,proof,reader,arch)for arch in ARCHES}


def verify_publication(reference,proof,reader):
    """Recheck the immutable gate and actual child before formal publication."""
    identity=proof['producer'];records=reader.records(identity)
    jobs=[j for j in records['jobs']if j.get('name')=='upgrade-acceptance']
    require(len(jobs)==1,'formal 6.13 release requires its real upgrade gate')
    c.validate_jobs(records,identity,{'upgrade-gate':jobs[0]['id']},final_parent=True)
    matches=[]
    for page in range(1,11):
        rows=reader.api('/repos/goodrain/rainbond/actions/runs/'+str(identity['run_id'])+'/artifacts?per_page=100&page='+str(page))['artifacts']
        matches.extend(row for row in rows if row.get('name')=='release-upgrade-gate-'+str(identity['run_id'])+'.'+str(identity['attempt']))
        if len(rows)<100:break
    require(len(matches)==1,'one original upgrade gate artifact required');item=matches[0]
    require(type(item.get('id'))is int and item['id']>0 and item.get('expired')is False
            and type(item.get('size_in_bytes'))is int and 0<item['size_in_bytes']<=workflow_receipts.MAX_ZIP
            and item.get('workflow_run',{}).get('id')==identity['run_id']
            and item['workflow_run'].get('head_sha')==identity['source_sha'],'actual upgrade gate artifact identity differs')
    # Determine the bounded file size/hash from the actual ZIP, then retain its ref.
    base='/repos/goodrain/rainbond/actions/artifacts/'+str(item['id'])
    url=offline_inputs.storage_redirect(reader.api(base+'/zip')['redirect']);raw=reader.public(url,item['size_in_bytes'])
    require(len(raw)==item['size_in_bytes'] and 'sha256:'+sha(raw)==item.get('digest'),'upgrade gate ZIP differs')
    _,body=workflow_receipts.metadata(raw,'upgrade-gate.json')
    ref={'kind':'github_artifact','repository':identity['repository'],'run_id':identity['run_id'],'attempt':identity['attempt'],
         'artifact_id':item['id'],'name':item['name'],'file':'upgrade-gate.json','sha256':sha(body),'size':len(body)}
    original=artifact_files(ref,identity,reader)('upgrade-gate.json')
    candidate=candidate_images(proof);sources=source_commits(proof)
    require(original.get('schema_version')==2 and original.get('kind')=='real-612-613-upgrade-gate' and original.get('ready')is True
            and original.get('producer_file_sha256')==reference['file_sha256'] and original.get('candidate')==candidate
            and original.get('source_commits')==sources and original.get('producer')==identity,'upgrade gate belongs to another candidate or source')
    verify_children(original.get('upgrade_result_refs'),identity['source_sha'],proof,reader)
    return ref


def main():
    environment=os.environ;root=Path(environment['RUNNER_TEMP'])/'release-upgrade-gate';root.mkdir(mode=0o700,exist_ok=True)
    reader=offline_inputs.Resolver(root/'resolved',environment)
    reference,proof,candidate,sources,identity=current_producer(environment['PRODUCER_REF_AP'],environment,reader)
    def api(method,path,body):
        require(method in ('GET','POST'),'upgrade dispatch API method rejected')
        if method=='GET':return reader.api('/'+path)
        import release_entry
        return release_entry.API(environment.get('GH_TOKEN'))(method,path,body)
    receipt=workflow_receipts.dispatch(WORKFLOW,{'candidate_images':canonical(candidate).decode(),'include_arm':True},api,identity['source_sha'])
    (root/'dispatch.json').write_bytes(canonical(receipt))
    refs={}
    for arch in ARCHES:
        _,refs[arch]=workflow_receipts.result(receipt,WORKFLOW,identity['source_sha'],'isolated-upgrade-'+arch+'-{attempt}','result.json',reader,wait_seconds=19800)
    verify_children(refs,identity['source_sha'],proof,reader)
    value={'schema_version':2,'kind':'real-612-613-upgrade-gate','producer':identity,'producer_file_sha256':reference['file_sha256'],
           'candidate':candidate,'source_commits':sources,'upgrade_dispatch':receipt,'upgrade_result_refs':refs,'ready':True}
    (root/'upgrade-gate.json').write_bytes(canonical(value))


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError)as error:raise SystemExit('real upgrade gate rejected: '+type(error).__name__)from None

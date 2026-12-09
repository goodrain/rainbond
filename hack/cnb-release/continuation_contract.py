"""Versioned, bounded offline request contract. Validation never normalizes facts."""
import json
import re
from urllib.parse import urlsplit

MAX_META=8*1024**2
MAX_REQUEST=1024**2
ARCHES=('amd64','arm64')
ROLES=frozenset(('rbd-api','rbd-chaos','rbd-worker','rbd-init-probe','rbd-mq',
                 'rainbond-operator','rainbond-ui','rainbond'))
PARTS=frozenset(('dependencies-amd64','dependencies-arm64','images-all'))
KINDS=frozenset(('rainbond-normal-release-platform-producer/v2',
                 'rainbond-test-platform-producer/v1'))
HEX=re.compile(r'[0-9a-f]{64}\Z')
COMMIT=re.compile(r'[0-9a-f]{40}\Z')
REPOSITORY=re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
STATUSES=('queued','in_progress','completed','waiting','requested','pending')
CONCLUSIONS=('success','failure','neutral','cancelled','skipped','timed_out',
             'action_required','stale','startup_failure')

class ProducerAttemptMismatch(ValueError):
    def __init__(self):super().__init__('mixed producer attempts rejected; rerun all producer jobs')
    def record(self):return {'stage':'offline_producer_attempt_mismatch','ready':False,'action':'rerun_all_producer_jobs','exit_code':2}


def require(value,reason='offline continuation contract rejected'):
    if not value:raise ValueError(reason)


def exact(value,keys):
    require(isinstance(value,dict)and set(value)==set(keys),'unknown or missing contract fields')


def positive(value):return type(value)is int and value>0
def digest(value):return isinstance(value,str)and HEX.fullmatch(value)is not None
def commit(value):return isinstance(value,str)and COMMIT.fullmatch(value)is not None


def https(value):
    require(isinstance(value,str)and len(value)<=2048)
    u=urlsplit(value)
    require(u.scheme=='https'and u.hostname and u.username is None and u.password is None
            and u.port in(None,443)and not u.fragment and not any(ord(x)<33 for x in value),'unsafe HTTPS origin')
    return u


def relative(value):
    require(isinstance(value,str)and 0<len(value)<=200 and not value.startswith('/')
            and '\\'not in value and all(p not in('','..','.')for p in value.split('/')))


def validate_ref(ref,max_bytes=MAX_META):
    require(isinstance(ref,dict))
    common={'kind','sha256','size'}
    require(digest(ref.get('sha256'))and positive(ref.get('size'))and ref['size']<=max_bytes,'immutable ref exceeds bounded format')
    if ref.get('kind')=='https':
        exact(ref,common|{'url'});u=https(ref['url'])
        require(u.hostname=='buildpack.rainbond.com'and not u.query,'metadata must use the fixed public mirror')
    else:
        require(ref.get('kind')=='github_artifact')
        exact(ref,common|{'repository','run_id','attempt','artifact_id','name','file'})
        require(isinstance(ref['repository'],str)and REPOSITORY.fullmatch(ref['repository']))
        require(all(positive(ref[k])for k in('run_id','attempt','artifact_id')))
        require(isinstance(ref['name'],str)and re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',ref['name']))
        relative(ref['file'])
    return True


def validate_identity(value):
    exact(value,('repository','run_id','attempt','source_sha','workflow_path'))
    require(isinstance(value['repository'],str)and REPOSITORY.fullmatch(value['repository']))
    require(positive(value['run_id'])and positive(value['attempt'])and commit(value['source_sha']))
    relative(value['workflow_path']);require(re.fullmatch(r'\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml',value['workflow_path']))
    return True


def run_key(identity):return(identity['repository'],identity['run_id'])


def validate_job_map(jobs,keys=None,*,unique=True):
    require(isinstance(jobs,dict)and jobs and len(jobs)<=32
            and all(isinstance(k,str)and 0<len(k)<=100 and positive(v)for k,v in jobs.items())
            and(not unique or len(set(jobs.values()))==len(jobs)),'invalid actual job identities')
    if keys is not None:require(set(jobs)==set(keys),'all required actual native jobs must be named')


def validate_jobs(records,identity,jobs,*,final_parent=False,require_job_success=True,allow_shared_job=False):
    """PREPARE/PACK checks successful jobs; FINAL also checks original parent."""
    validate_identity(identity);validate_job_map(jobs,unique=not allow_shared_job)
    exact(records,('run','jobs'));run=records['run']
    require(isinstance(run,dict)and run.get('status')in STATUSES)
    conclusion=run.get('conclusion')
    require((run['status']=='completed'and conclusion in CONCLUSIONS)
            or(run['status']!='completed'and conclusion is None),'invalid original run state')
    require(run.get('id')==identity['run_id']and run.get('run_attempt')==identity['attempt']
            and run.get('head_sha')==identity['source_sha']and run.get('path')==identity['workflow_path']
            and run.get('repository',{}).get('full_name')==identity['repository'],'producer identity or attempt differs')
    if final_parent:require(run['status']=='completed'and conclusion=='success','original platform parent has not succeeded')
    rows=records['jobs'];require(isinstance(rows,list)and 0<len(rows)<=500)
    require(all(isinstance(j,dict)and positive(j.get('id'))for j in rows))
    by_id={j['id']:j for j in rows};require(len(by_id)==len(rows),'duplicate original job records')
    for job_id in jobs.values():
        row=by_id.get(job_id,{})
        if row and row.get('run_attempt')!=identity['attempt']:raise ProducerAttemptMismatch()
        require(row.get('status')=='completed'and(row.get('conclusion')=='success'if require_job_success else row.get('conclusion')in CONCLUSIONS)
                and row.get('run_id')==identity['run_id']and row.get('run_attempt')==identity['attempt'],
                'required native/binary job did not actually succeed in this attempt')
    return True


def validate_origin(origin):
    require(isinstance(origin,dict))
    if origin.get('kind')=='git':
        exact(origin,('kind','repository','commit'));https(origin['repository']);require(commit(origin['commit']))
    else:
        exact(origin,('kind','provider','url','archive_sha256','size','origin_commit','capture'))
        require(origin['kind']=='archive'and origin['provider']in('gitee','github'))
        host=https(origin['url']).hostname
        require(host in({'gitee.com'}if origin['provider']=='gitee'else{'github.com','codeload.github.com'}),
                'actual archive provider must remain unchanged')
        require(digest(origin['archive_sha256'])and positive(origin['size'])and origin['size']<=256*1024**2
                and(origin['origin_commit']is None or commit(origin['origin_commit'])))
        validate_ref(origin['capture'])
    return True


def validate_request(value):
    exact(value,('schema_version','kind','mode','execution','intent','caller','online_manifest','lock',
                'online_gates','platform','roi_assets','cnb_parts','runtime_kit','tools'))
    require(value['schema_version']==2 and value['kind']=='rainbond-offline-continuation-request')
    require(value['mode']in('test','production')and value['execution']in('plan','execute_test'))
    require(len(json.dumps(value,separators=(',',':')).encode())<=MAX_REQUEST,'request exceeds one MiB')
    intent=value['intent'];exact(intent,('release','snapshot','platform_tag'))
    require(isinstance(intent['release'],str)and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',intent['release']))
    require(isinstance(intent['snapshot'],str)and re.fullmatch(r'[0-9a-f]{16}',intent['snapshot']))
    tag=intent['platform_tag']
    require(isinstance(tag,str)and(tag==intent['release']if value['mode']=='production'else
            re.fullmatch(r'dev-cnb-'+intent['snapshot']+r'-[1-9][0-9]*\.[1-9][0-9]*',tag)))
    validate_identity(value['caller'])
    for key in('online_manifest','lock','online_gates','runtime_kit','tools'):validate_ref(value[key])
    platform=value['platform'];exact(platform,('kind','producer','native_jobs','provenance','producer_records'))
    require(platform['kind']in KINDS);validate_identity(platform['producer'])
    if platform['kind']=='rainbond-normal-release-platform-producer/v2':
        require(platform['producer']['workflow_path']=='.github/workflows/release.yml',
                'final parent must name original eight-image release.yml producer')
    require(run_key(platform['producer'])!=run_key(value['caller']),'continuation cannot wait on its own caller')
    validate_job_map(platform['native_jobs'],(r+'/'+a for r in ROLES for a in ARCHES))
    for key in('provenance','producer_records'):validate_ref(platform[key])
    roi=value['roi_assets'];exact(roi,('kind','scope','producer','binary_jobs','producer_records','manifest',
                                   'roi_source_commit','chart','cluster_config','legacy_offline_job_in_scope'))
    require(roi['kind']=='rainbond-roi-source-assets/v1'and roi['scope']in('binary_only','independent_test')
            and roi['legacy_offline_job_in_scope']is False,'legacy ROI offline cannot be an upstream dependency of C')
    # Source-assets scope is independent of the platform input's factual mode.
    # A production receipt can be checked using content-addressed test binaries
    # without changing that receipt or touching production ROI URLs.
    # Binary assets can be earlier jobs in this same run. Their jobs, not their
    # whole parent workflow, are required; this introduces no completion cycle.
    validate_identity(roi['producer'])
    validate_job_map(roi['binary_jobs'],('binary/'+a for a in ARCHES),unique=False);require(commit(roi['roi_source_commit']))
    for key in('producer_records','manifest','chart','cluster_config'):validate_ref(roi[key])
    parts=value['cnb_parts'];require(isinstance(parts,dict)and set(parts)<=PARTS)
    for key,entry in parts.items():
        keys={'kind','source_manifest','part','producer_records','producer','successful_jobs','association'}
        if 'registry_steps'in entry:keys.add('registry_steps')
        if 'resource_proof'in entry:keys.add('resource_proof')
        exact(entry,keys)
        require(entry['kind']==('sdk_original'if key.startswith('dependencies-')else'image_graph'))
        validate_identity(entry['producer'])
        if 'registry_steps'in entry:
            require(key=='images-all'and entry['successful_jobs']=={}and isinstance(entry['registry_steps'],dict)and entry['registry_steps'])
            validate_job_map({k:v['job_id']for k,v in entry['registry_steps'].items()})
            for row in entry['registry_steps'].values():
                exact(row,('job_id','successful_steps'))
                require(isinstance(row['successful_steps'],list)and row['successful_steps']and len(row['successful_steps'])<=16
                    and all(isinstance(name,str)and 0<len(name)<=300 for name in row['successful_steps']))
        else:validate_job_map(entry['successful_jobs'])
        for field in('source_manifest','part','producer_records'):validate_ref(entry[field])
        if 'resource_proof'in entry:
            require(key.startswith('dependencies-'));validate_ref(entry['resource_proof'])
        if key=='images-all':validate_ref(entry['association'])
        else:require(entry['association']is None)
    return True


def validate_registry_candidate(records,entry):
    jobs={k:v['job_id']for k,v in entry['registry_steps'].items()}
    validate_jobs(records,entry['producer'],jobs,require_job_success=False)
    by_id={j['id']:j for j in records['jobs']}
    for scope in entry['registry_steps'].values():
        row=by_id[scope['job_id']];steps=row.get('steps',[])
        for name in scope['successful_steps']:
            matches=[s for s in steps if s.get('name')==name]
            require(len(matches)==1 and matches[0].get('status')=='completed'and matches[0].get('conclusion')=='success',
                'original registry/assembly step did not succeed')
    return True


def validate_roi_assets(request,records):
    validate_request(request);roi=request['roi_assets']
    return validate_jobs(records,roi['producer'],roi['binary_jobs'],allow_shared_job=True)


def validate_roi_asset_manifest(request,manifest):
    validate_request(request);roi=request['roi_assets']
    keys={'schema_version','kind','scope','test_only','producer','roi_source_commit','architectures','legacy_offline_job_in_scope'}
    if 'original_source'in manifest:keys.add('original_source')
    exact(manifest,keys)
    require(manifest['schema_version']==1 and manifest['kind']=='rainbond-roi-source-assets'
            and manifest['scope']==roi['scope']and type(manifest['test_only'])is bool
            and manifest['producer']==roi['producer']and manifest['roi_source_commit']==roi['roi_source_commit']
            and manifest['legacy_offline_job_in_scope']is False)
    if roi['scope']=='independent_test':require(manifest['test_only']is True)
    exact(manifest['architectures'],ARCHES)
    for arch,row in manifest['architectures'].items():
        exact(row,('job_id','roi'));require(row['job_id']==roi['binary_jobs']['binary/'+arch])
        asset=row['roi']
        if asset.get('kind')=='github_artifact':validate_ref(asset,256*1024**2)
        else:exact(asset,('url','sha256','size'));https(asset['url'])
        require(digest(asset['sha256'])and positive(asset['size'])and asset['size']<=256*1024**2)
    require(len({row['roi']['sha256']for row in manifest['architectures'].values()})==len(ARCHES),
            'one binary byte stream cannot represent both native ELF architectures')
    return True


def validate_final_parent(request,records):
    validate_request(request);platform=request['platform']
    return validate_jobs(records,platform['producer'],platform['native_jobs'],final_parent=True)


def assemble(typed_inputs,caller,*,mode,execution='plan'):
    """F passes typed outputs; add the actual caller context without hand JSON."""
    exact(typed_inputs,('intent','online_manifest','lock','online_gates','platform','roi_assets','cnb_parts','runtime_kit','tools'))
    value=dict(typed_inputs,schema_version=2,kind='rainbond-offline-continuation-request',
               mode=mode,execution=execution,caller=caller)
    validate_request(value);return value

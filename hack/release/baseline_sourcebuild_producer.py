#!/usr/bin/env python3
"""Capture reviewed official-6.12 Dockerfile inputs, then bind two real uploads.

The configured old tag is context, not a historical digest claim. All downloaded
bytes use policy-pinned roots. Profiles describe material closure; consumers must
separately require final main-run/job success. No signing material is used.
"""
import argparse
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from reviewed_policy import load_reviewed_json,read_git_blob
from platform_package_producer import current_job,regular,file_sha

SOURCE=Path(__file__).resolve().parents[2]
sys.path.append(str(SOURCE/'hack/cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire as wire
import oci_archive as oci
import registry_metadata

REPO='goodrain/rainbond'
BASELINE='b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
BUILDKIT='registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0'
SOURCE_PATH='config/configs/rbdcomponent/chaos_config.go'
TEMPLATE_PATH='hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in'
TEMPLATE_SHA='aed3dbceb1a3397aadc13e18aad66b358d9655df3cf49071ca9d2eb08ce6a9af'
PROFILE_FIELDS={'schema_version','kind','complete','core_commit','architecture','strategy','producer','job_id',
                'folder_inventory_sha256','sdk_inventory_sha256','images','archives','recipe'}
ARCHES=('amd64','arm64')
INDEX='application/vnd.oci.image.index.v1+json'
IMAGE='application/vnd.oci.image.manifest.v1+json'
MAX_META=4*1024**2
MAX_ARCHIVE=40*1024**3


def require(value,message):
    if not value:raise ValueError(message)


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def sha(raw):return hashlib.sha256(raw).hexdigest()
def read_json(path):return json.loads(regular(path,MAX_META).read_bytes())


def write_new(path,value):
    raw=canonical(value);require(len(raw)<=MAX_META,'bounded public sourcebuild metadata required')
    with Path(path).open('xb')as output:output.write(raw)


def authority(environment):
    source=environment.get('GITHUB_SHA')
    require(environment.get('GITHUB_REPOSITORY')==REPO and environment.get('GITHUB_REF')=='refs/heads/main'
            and environment.get('GITHUB_EVENT_NAME')=='workflow_dispatch'and c.commit(source)
            and environment.get('GITHUB_WORKFLOW_SHA')==source,'official current-candidate main sourcebuild dispatch required')
    require(all(re.fullmatch('[1-9][0-9]*',environment.get(key,''))for key in('GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT')),
            'actual sourcebuild run and attempt required')
    reference=environment.get('GITHUB_WORKFLOW_REF','');prefix=REPO+'/';suffix='@refs/heads/main'
    require(reference.startswith(prefix)and reference.endswith(suffix),'actual sourcebuild workflow reference required')
    caller=reference[len(prefix):-len(suffix)]
    allowed=re.split(r'[\s,]+',environment.get('OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS','').strip())
    require(0<len(allowed)<=16 and all(re.fullmatch(r'[.]github/workflows/[A-Za-z0-9_.-]+[.]ya?ml',name)for name in allowed)
            and caller in allowed,'explicit sourcebuild workflow allowlist required')
    return source,caller


def images_for(policy,architecture):
    require(isinstance(policy,dict)and set(policy)=={'schema_version','kind','core_commit','architectures'}
            and type(policy['schema_version'])is int and policy['schema_version']==1
            and policy['kind']=='rainbond-official612-sourcebuild-policy'and policy['core_commit']==BASELINE,
            'exact reviewed official612 sourcebuild policy required')
    choices=policy['architectures']
    require(isinstance(choices,dict)and choices and set(choices)<=set(ARCHES)and architecture in choices,'requested policy architecture absent')
    for rows in choices.values():
        require(isinstance(rows,dict)and set(rows)=={'buildkit','app-base'},'exact independent BuildKit and app-base roles required')
        for role,row in rows.items():
            fields={'reference','native_manifest_digest','config_digest'}|({'configured_reference'}if role=='buildkit'else set())
            require(isinstance(row,dict)and set(row)==fields,'sourcebuild image policy fields differ')
            require(isinstance(row['reference'],str)and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}',row['reference'])
                    and all(isinstance(row[k],str)and re.fullmatch('sha256:[a-f0-9]{64}',row[k])for k in('native_manifest_digest','config_digest')),
                    'full immutable sourcebuild image identity required')
        require(rows['buildkit']['configured_reference']==BUILDKIT and rows['buildkit']['reference'].split('@')[0]==BUILDKIT
                and rows['app-base']['reference'].split('@')[0]!=BUILDKIT
                and rows['buildkit']['reference'].split('@')[1]!=rows['app-base']['reference'].split('@')[1],
                'official configured BuildKit and independent application base required')
    return copy.deepcopy(choices[architecture])


def official_source(source_root):return read_git_blob(source_root,SOURCE_PATH,BASELINE)[0]


def recipe(source_root,source_sha,app_base):
    raw,_=read_git_blob(source_root,TEMPLATE_PATH,source_sha)
    require(regular(Path(source_root)/TEMPLATE_PATH,MAX_META).read_bytes()==raw and sha(raw)==TEMPLATE_SHA,
            'original fixed candidate recipe differs')
    token=b'@@APP_BASE@@'
    require(raw.count(token)==1 and raw.splitlines()[0]==b'FROM @@APP_BASE@@'
            and re.findall(rb'(?im)^[ \t]*FROM[ \t]+([^\r\n]+)',raw)==[token],'one exact recipe FROM placeholder required')
    rendered=raw.replace(token,app_base.encode('ascii'));require(b'@@'not in rendered,'unresolved recipe placeholder rejected')
    return {'template_path':TEMPLATE_PATH,'template_sha256':TEMPLATE_SHA,'app_base_reference':app_base,
            'original_dockerfile_sha256':sha(rendered)}


def observe(fetch,image,architecture):
    reference,digest=image['reference'].split('@');last=reference.rsplit('/',1)[-1]
    repository=reference.rsplit(':',1)[0]if':'in last else reference
    documents={};visiting=set();cache={};total=0
    def document(checksum,kind,size=None):
        nonlocal total
        require(isinstance(checksum,str)and re.fullmatch('sha256:[a-f0-9]{64}',checksum),'original OCI digest required')
        if checksum not in documents:
            limit=MAX_META if size is None else size
            require(type(limit)is int and 0<limit<=MAX_META,'bounded original OCI metadata required')
            raw=fetch(kind,repository+'@'+checksum,limit);total+=len(raw)
            require(isinstance(raw,bytes)and len(raw)<=limit and(size is None or len(raw)==size)
                    and sha(raw)==checksum[7:]and total<=64*1024**2,'original OCI metadata bytes/hash/size differ')
            value=json.loads(raw);require(isinstance(value,dict),'original OCI metadata object required');documents[checksum]=value
        return documents[checksum]
    def descriptor(row):
        require(isinstance(row,dict)and isinstance(row.get('digest'),str)and re.fullmatch('sha256:[a-f0-9]{64}',row['digest'])
                and type(row.get('size'))is int and 0<=row['size']<=registry_metadata.MAX_BLOB and not row.get('urls'),
                'complete local original OCI descriptor required')
    def walk(checksum,kind,size=None,depth=0,platform=None):
        require(depth<=32 and checksum not in visiting and len(documents)<50000,'cyclic or excessive original image graph')
        if checksum in cache:return cache[checksum]
        visiting.add(checksum);value=document(checksum,'manifest',size)
        require(type(value.get('schemaVersion'))is int and value['schemaVersion']==2,'original OCI schema required')
        actual=value.get('mediaType',kind);require(actual==kind,'OCI original media type differs');leaves=[]
        if kind in oci.INDEX_TYPES:
            rows=value.get('manifests');require(isinstance(rows,list)and 0<len(rows)<=64,'bounded original image index required')
            for row in rows:
                descriptor(row);leaves+=walk(row['digest'],row.get('mediaType'),row['size'],depth+1,row.get('platform'))
        elif kind in oci.IMAGE_TYPES:
            config=value.get('config');descriptor(config)
            require(config.get('mediaType')in('application/vnd.oci.image.config.v1+json','application/vnd.docker.container.image.v1+json'),
                    'original native config descriptor required')
            body=document(config['digest'],'blob',config['size'])
            require(platform is None or isinstance(platform,dict)and(platform.get('os'),platform.get('architecture'))==
                    (body.get('os'),body.get('architecture')),'native OCI platform claim differs from actual config')
            rows=value.get('layers');require(isinstance(rows,list),'original layer closure required')
            for row in rows:descriptor(row)
            leaves=[(checksum,config['digest'],body.get('os'),body.get('architecture'))]
        else:raise ValueError('unsupported sourcebuild OCI media type')
        visiting.remove(checksum);cache[checksum]=leaves;return leaves
    root=document(digest,'manifest');leaves=walk(digest,root.get('mediaType'))
    selected=[row for row in leaves if row[0]==image['native_manifest_digest']]
    require(len(selected)==1 and selected[0][1:]==(image['config_digest'],'linux',architecture),
            'policy native manifest/config/architecture differs from public bytes')
    scopes=sorted({row[3]for row in leaves if row[2]=='linux'and row[3]in ARCHES})
    require(architecture in scopes,'requested native sourcebuild architecture absent')
    return scopes


ARCHIVE_SCRIPT="""import json,sys
sys.path.insert(0,sys.argv[1])
import oci_archive
value=json.load(sys.stdin)
print(json.dumps(oci_archive.archive(value['images'],value['image_architectures'],sys.argv[2]),sort_keys=True))
"""


def archive_originals(images,architectures,output,crane):
    safe={key:os.environ[key]for key in('PATH','LANG','LC_ALL','SSL_CERT_FILE','SSL_CERT_DIR')if key in os.environ}
    safe['PATH']=str(Path(crane).parent)+os.pathsep+safe.get('PATH','');safe['PYTHONDONTWRITEBYTECODE']='1'
    done=subprocess.run([sys.executable,'-c',ARCHIVE_SCRIPT,str(SOURCE/'hack/cnb-release'),str(output)],
        input=canonical({'images':images,'image_architectures':architectures}),env=safe,capture_output=True,timeout=10800)
    require(done.returncode==0 and len(done.stdout)<=MAX_META,'existing anonymous OCI archive capture failed; raw output withheld')
    return json.loads(done.stdout)


def capture(policy_path,policy_sha256,architecture,crane,work,*,environment=None,source_root=SOURCE,fetch_factory=None,archive_runner=None):
    env=dict(os.environ)if environment is None else environment;source_sha,caller=authority(env)
    require(architecture in ARCHES,'native sourcebuild profile architecture required')
    policy,_,origin=load_reviewed_json(source_root,policy_path,policy_sha256,source_sha)
    images=images_for(policy,architecture);rendering=recipe(source_root,source_sha,images['app-base']['reference'])
    old=official_source(source_root)
    require(re.findall(rb'BuildKitImage,\s*"buildkit-image",\s*"([^"\r\n]+)"',old)==[BUILDKIT.encode()],
            'fixed official 6.12 default source differs')
    crane=regular(crane);require(crane.name=='crane'and os.access(crane,os.X_OK),'pinned actual crane executable required')
    work=Path(work).absolute();require(not work.exists()and not any(p.is_symlink()for p in(work,*work.parents)),'fresh independent capture directory required')
    work.mkdir(mode=0o700,parents=True)
    try:
        fetch=(fetch_factory or registry_metadata.AnonymousCrane)(crane,work/'anonymous-auth')
        scopes={role:observe(fetch,image,architecture)for role,image in images.items()}
        roots={role:image['reference']for role,image in images.items()};compressed=work/'original-oci.tar.gz'
        result=(archive_runner or archive_originals)(roots,scopes,compressed,crane)
        require(isinstance(result,dict)and result.get('complete')is True and result.get('images')==roots
                and result.get('image_architectures')==scopes and result.get('sha256')==file_sha(compressed)
                and result.get('bytes')==compressed.stat().st_size,'actual original OCI archive result differs')
        filename='official612-sourcebuild-'+architecture+'.tar';plain=work/filename;total=0
        with gzip.open(compressed,'rb')as source,plain.open('xb')as output:
            for part in iter(lambda:source.read(1024**2),b''):
                total+=len(part);require(total<=MAX_ARCHIVE and shutil.disk_usage(work).free>=len(part)+1024**3,
                                       'sourcebuild plain archive exceeds bounded workspace')
                output.write(part)
        require(total>0,'empty sourcebuild OCI archive rejected')
        state={'schema_version':1,'source_sha':source_sha,'caller_workflow_path':caller,'policy_origin':origin,
               'architecture':architecture,'images':images,'observed_image_architectures':scopes,'recipe':rendering,
               'official_core_source_sha256':sha(old),'crane_sha256':file_sha(crane),
               'archives':[{'file':filename,'sha256':file_sha(plain),'size':plain.stat().st_size}]}
        write_new(work/'capture.json',state);compressed.unlink();return state
    except BaseException:
        shutil.rmtree(work);raise


def checked_capture(work,environment,source_root):
    work=Path(work).absolute();state=read_json(work/'capture.json');source_sha,caller=authority(environment)
    origin=state['policy_origin'];policy,_,current=load_reviewed_json(source_root,origin['path'],origin['sha256'],source_sha)
    images=images_for(policy,state['architecture'])
    require(state.get('schema_version')==1 and state.get('source_sha')==source_sha and state.get('caller_workflow_path')==caller
            and current==origin and state['images']==images
            and state['recipe']==recipe(source_root,source_sha,images['app-base']['reference']),'reviewed capture source/policy/recipe changed')
    require(isinstance(state.get('archives'),list)and len(state['archives'])==1,'one complete original OCI archive required')
    for row in state['archives']:
        c.relative(row['file']);path=regular(work/row['file'],MAX_ARCHIVE)
        require(path.parent==work and path.name.endswith('.tar')and path.stat().st_size==row['size']and file_sha(path)==row['sha256'],
                'captured original plain archive bytes differ')
    return work,state


def uploaded(reader,artifact_id,artifact_name,identity):
    artifact_id=int(artifact_id);require(artifact_id>0 and isinstance(artifact_name,str)and re.fullmatch('[A-Za-z0-9_.-]{1,256}',artifact_name),
            'actual sourcebuild artifact ID/name required')
    item=reader.api('/repos/'+REPO+'/actions/artifacts/'+str(artifact_id))
    require(item.get('id')==artifact_id and item.get('name')==artifact_name and item.get('expired')is False
            and item.get('workflow_run',{}).get('id')==identity['run_id']and item['workflow_run'].get('head_sha')==identity['source_sha']
            and re.fullmatch('sha256:[a-f0-9]{64}',item.get('digest','')),'actual original sourcebuild upload differs')
    return artifact_id


def file_reference(path,artifact_id,artifact_name,identity,limit):
    path=regular(path,limit);value={'kind':'github_artifact',**{key:identity[key]for key in('repository','run_id','attempt')},
        'artifact_id':artifact_id,'name':artifact_name,'file':path.name,'sha256':file_sha(path),'size':path.stat().st_size}
    c.validate_ref(value,max_bytes=limit);return value


def profile_value(state,identity,job_id,archives):
    inventory={row['archive_ref']['file']:{'sha256':row['sha256'],'size':row['size']}for row in archives}
    require(len(inventory)==len(archives),'duplicate sourcebuild archive import name')
    return {'schema_version':1,'kind':'rainbond-official612-sourcebuild-materials','complete':True,'core_commit':BASELINE,
            'architecture':state['architecture'],'strategy':'dockerfile','producer':identity,'job_id':job_id,
            'folder_inventory_sha256':sha(canonical(inventory)),'sdk_inventory_sha256':None,
            'images':state['images'],'archives':archives,'recipe':state['recipe']}


def bind_profile(work,job_name,artifact_id,artifact_name,output,*,environment=None,reader=None,source_root=SOURCE):
    env=dict(os.environ)if environment is None else environment;work,state=checked_capture(work,env,source_root)
    reader=reader or offline_inputs.Resolver(work/'profile-api',env)
    identity,job_id=current_job(env,state['caller_workflow_path'],job_name,reader)
    artifact_id=uploaded(reader,artifact_id,artifact_name,identity);archives=[]
    for row in state['archives']:
        reference=file_reference(work/row['file'],artifact_id,artifact_name,identity,MAX_ARCHIVE)
        archives.append({'archive_ref':reference,'sha256':reference['sha256'],'size':reference['size']})
    value=profile_value(state,identity,job_id,archives);require(set(value)==PROFILE_FIELDS,'consumer profile shape differs')
    output=Path(output).absolute();require(output.parent==work and output.name.endswith('.json'),'profile must stay in its owned capture directory')
    write_new(output,value);write_new(work/'profile-upload-state.json',{'profile':output.name,'sha256':file_sha(output),
        'producer':identity,'job_id':job_id,'job_name':job_name,'archive_artifact_id':artifact_id,'archive_artifact_name':artifact_name})
    return value


def bind_ref(work,artifact_id,artifact_name,output_ref,*,environment=None,reader=None,source_root=SOURCE):
    env=dict(os.environ)if environment is None else environment;work,state=checked_capture(work,env,source_root)
    bound=read_json(work/'profile-upload-state.json');reader=reader or offline_inputs.Resolver(work/'reference-api',env)
    identity,job_id=current_job(env,state['caller_workflow_path'],bound['job_name'],reader)
    require(identity==bound['producer']and job_id==bound['job_id'],'sourcebuild profile belongs to another actual job')
    uploaded(reader,bound['archive_artifact_id'],bound['archive_artifact_name'],identity)
    artifact_id=uploaded(reader,artifact_id,artifact_name,identity)
    require(artifact_id!=bound['archive_artifact_id'],'profile metadata needs an independent uploaded artifact')
    path=regular(work/bound['profile'],MAX_META);require(path.parent==work and file_sha(path)==bound['sha256'],'original profile bytes changed')
    value=read_json(path)
    archives=[]
    for row in state['archives']:
        reference=file_reference(work/row['file'],bound['archive_artifact_id'],bound['archive_artifact_name'],identity,MAX_ARCHIVE)
        archives.append({'archive_ref':reference,'sha256':reference['sha256'],'size':reference['size']})
    require(value==profile_value(state,identity,job_id,archives),'profile differs from captured source and actual original upload')
    reference=file_reference(path,artifact_id,artifact_name,identity,MAX_META)
    output_ref=Path(output_ref).absolute();require(output_ref.parent==work,'typed ref must stay in owned capture directory')
    write_new(output_ref,reference);return reference


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);commands=parser.add_subparsers(dest='command',required=True)
    item=commands.add_parser('capture')
    for key in('policy-path','policy-sha256','architecture','crane','work-dir'):item.add_argument('--'+key,required=True)
    item=commands.add_parser('bind-profile')
    for key in('work-dir','job-name','artifact-id','artifact-name','output'):item.add_argument('--'+key,required=True)
    item=commands.add_parser('bind-ref')
    for key in('work-dir','artifact-id','artifact-name','output-ref'):item.add_argument('--'+key,required=True)
    args=parser.parse_args(argv)
    if args.command=='capture':
        capture(args.policy_path,args.policy_sha256,args.architecture,args.crane,args.work_dir)
        print(json.dumps({'stage':'old612_materials_captured','platform_deployed':False}))
    elif args.command=='bind-profile':
        bind_profile(args.work_dir,args.job_name,args.artifact_id,args.artifact_name,args.output)
        print(json.dumps({'stage':'old612_profile_bound','producer_final_success_claimed':False}))
    else:
        reference=bind_ref(args.work_dir,args.artifact_id,args.artifact_name,args.output_ref);encoded=wire.encode_ref(reference)
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'],'a')as output:output.write('baseline_sourcebuild_ref_ap='+encoded+'\n')
        print(encoded)


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError,subprocess.SubprocessError)as error:
        raise SystemExit('official612 sourcebuild producer rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

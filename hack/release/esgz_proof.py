"""Bind eStargz conversion to original producer images and unchanged OCI config."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import continuation_contract as contract
import offline_inputs
from dev_build_proof import canonical, require, sha
from release_build_proof import ARCHES, ROLES, decode

ROLE_SET=set(ROLES.values())-{'rainbond-ui'}
DIGEST=r'sha256:[a-f0-9]{64}'
LIMIT=4*1024**2
ANONYMOUS_CONFIG=str(Path(tempfile.gettempdir())/'rainbond-esgz-public-registry')


def current_producer(encoded, version, environment, reader):
    reference=decode(encoded)
    identity={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),
        'source_sha':environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA'],
        'workflow_path':'.github/workflows/release.yml'}
    contract.validate_identity(identity)
    require(identity['repository']=='goodrain/rainbond'and reference.get('repository')==identity['repository']
        and reference.get('run_id')==str(identity['run_id'])and reference.get('run_attempt')==identity['attempt']
        and reference.get('workflow_source')==identity['source_sha']and reference.get('version')==version,
        'eStargz must consume this exact original formal producer attempt')
    platform=reference.get('offline_inputs',{}).get('platform',{})
    original=platform.get('provenance',{});contract.validate_ref(original)
    require(original['repository']==identity['repository']and original['run_id']==identity['run_id']
        and original['attempt']==identity['attempt']and original['sha256']==reference.get('file_sha256')
        and original['artifact_id']==reference.get('artifact_id')and original['name']==reference.get('artifact_name')
        and original['file']==reference.get('file_name')=='release-provenance.json'and original['size']==reference.get('size'),
        'original eStargz producer provenance reference differs')
    provenance=json.loads(reader.read(original))
    require(provenance.get('schema_version')==2 and provenance.get('kind')=='rainbond-normal-release-platform-producer'
        and provenance.get('test_only')is False and provenance.get('tag')==version and provenance.get('producer')==identity,
        'eStargz requires the actual normal production provenance')
    jobs=platform.get('native_jobs',{})
    require(platform.get('producer')==identity and set(jobs)=={role+'/'+arch for role in ROLES.values()for arch in ARCHES},
        'eStargz requires all16 original native jobs')
    records=reader.records(identity)
    aggregate=[row for row in records['jobs']if row.get('name')=='producer-receipt'or row.get('name','').endswith(' / producer-receipt')]
    require(records['run'].get('head_branch')=='main'and records['run'].get('event')=='workflow_dispatch'and len(aggregate)==1,
        'eStargz requires the actual normal main producer')
    contract.validate_jobs(records,identity,{**jobs,'aggregate':aggregate[0]['id']})
    return reference,provenance,identity


def source_image(provenance, role, version):
    require(role in ROLE_SET and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',version),'unsupported formal eStargz role/version')
    value=provenance.get('images',{}).get(role,{})
    image=value.get('image','')
    require(re.fullmatch('docker.io/rainbond/'+role+':'+re.escape(version)+'@'+DIGEST,image)
        and sum(row.get('role')==role and row.get('reference')==image and row.get('alias_of')is None
                for row in provenance.get('registry_refs',[]))==1,'eStargz source must be the primary original producer digest')
    return image


def anonymous_registry(argv):
    require(len(argv)==3 and argv[0]=='crane'and argv[1]in('digest','manifest','config'),'unsupported public OCI metadata request')
    root=Path(ANONYMOUS_CONFIG);root.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(not root.is_symlink(),'unsafe public registry profile')
    auth=root/'config.json';require(not auth.is_symlink(),'unsafe public registry auth file')
    auth.write_bytes(b'{"auths":{}}\n')
    environment={key:value for key,value in os.environ.items()if key not in
        {'GH_TOKEN','GITHUB_TOKEN','CROSS_REPO_RELEASE_TOKEN','E2E_READ_TOKEN','REGISTRY_AUTH_FILE'}
        and not key.startswith(('DOCKER_AUTH','GIT_CONFIG_','GIT_TRACE'))}
    environment['DOCKER_CONFIG']=ANONYMOUS_CONFIG
    environment['REGISTRY_AUTH_FILE']=str(auth)
    result=subprocess.run(argv,env=environment,capture_output=True,timeout=120)
    require(result.returncode==0 and len(result.stdout)<=LIMIT,'public OCI metadata read failed')
    return result.stdout


def registry_graph(reference, registry, expected_index=None):
    repository=reference.split('@')[0].rsplit(':',1)[0]
    checksum=reference.rsplit('@',1)[1]if '@'in reference else registry(['crane','digest',reference]).decode().strip()
    require(re.fullmatch(DIGEST,checksum)and(expected_index is None or checksum==expected_index),'actual eStargz index differs')
    def document(digest, size=None, config=False):
        require(re.fullmatch(DIGEST,digest),'invalid OCI metadata digest')
        raw=registry(['crane','config'if config else'manifest',repository+'@'+digest])
        require(isinstance(raw,bytes)and 0<len(raw)<=LIMIT and(size is None or len(raw)==size),'OCI metadata size differs')
        # The config command addresses the native manifest and returns config bytes.
        if not config:require('sha256:'+sha(raw)==digest,'actual OCI manifest bytes differ')
        return json.loads(raw),raw
    index,_=document(checksum)
    require(index.get('schemaVersion')==2 and index.get('mediaType')in
        ('application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'),
        'actual multi-arch OCI index required')
    rows=index.get('manifests',[]);require(len(rows)==2,'exactly two native eStargz architectures required')
    native={}
    for row in rows:
        platform=row.get('platform',{});arch=platform.get('architecture')
        require(platform.get('os')=='linux'and arch in ARCHES and arch not in native and type(row.get('size'))is int and row['size']>0,
            'invalid native OCI descriptor')
        manifest,_=document(row['digest'],row['size'])
        require(manifest.get('schemaVersion')==2 and manifest.get('mediaType')in
            ('application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json')
            and isinstance(manifest.get('layers'),list),'actual native OCI manifest required')
        descriptor=manifest.get('config',{});config_digest=descriptor.get('digest','')
        require(re.fullmatch(DIGEST,config_digest)and type(descriptor.get('size'))is int,'actual native config descriptor required')
        config,raw=document(row['digest'],descriptor['size'],config=True)
        require('sha256:'+sha(raw)==config_digest and config.get('os')=='linux'and config.get('architecture')==arch,
            'actual native config digest or architecture differs')
        native[arch]={'manifest_digest':row['digest'],'config_digest':config_digest}
    require(set(native)==set(ARCHES),'both actual native architectures required')
    return {'index_digest':checksum,'native':native}


def verify_conversion(provenance, reference, identity, role, version, metadata, registry):
    image=source_image(provenance,role,version)
    source=registry_graph(image,registry)
    fixed=provenance['images'][role]
    for arch in ARCHES:
        require(fixed.get('children',{}).get(arch)==image.split('@')[0]+'@'+source['native'][arch]['manifest_digest']
            and fixed.get('configs',{}).get(arch)==source['native'][arch]['config_digest'],
            'actual source native/config differs from original producer')
    output_digest=metadata.get('containerimage.digest','')
    require(re.fullmatch(DIGEST,output_digest),'actual Buildx eStargz output digest required')
    outputs={};references={}
    for name,prefix in [('hub','docker.io/rainbond/'),('aliyun','registry.cn-hangzhou.aliyuncs.com/goodrain/')]:
        target=prefix+role+':'+version+'-esgz'
        outputs[name]=registry_graph(target,registry,output_digest);references[name]=target+'@'+output_digest
        require(all(outputs[name]['native'][arch]['config_digest']==source['native'][arch]['config_digest']for arch in ARCHES),
            'converted actual native config differs from original producer')
    require(outputs['hub']==outputs['aliyun'],'public registries expose different eStargz metadata')
    return {'schema_version':1,'kind':'rainbond-esgz-conversion','ready':True,'test_only':False,'role':role,'version':version,
        'producer':identity,'producer_file_sha256':reference['file_sha256'],'source_image':image,
        'source_native':{arch:source['native'][arch]['manifest_digest']for arch in ARCHES},
        'source_config_digest':{arch:source['native'][arch]['config_digest']for arch in ARCHES},
        'output':{**outputs['hub'],'references':references}}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('command',choices=['source','verify']);parser.add_argument('--directory',type=Path,required=True)
    args=parser.parse_args();root=args.directory;root.mkdir(mode=0o700,parents=True,exist_ok=True)
    environment=os.environ
    resolver=offline_inputs.Resolver(root/'original-producer',environment)
    reference,provenance,identity=current_producer(environment['PRODUCER_REF_AP'],environment['VERSION'],environment,resolver)
    role=environment['IMAGE']
    if args.command=='source':
        image=source_image(provenance,role,environment['VERSION']);(root/'Dockerfile.esgz').write_text('FROM '+image+'\n')
        (root/'source.json').write_bytes(canonical({'producer':identity,'source_image':image,'producer_file_sha256':reference['file_sha256']}))
    else:
        metadata=json.loads((root/'buildx-metadata.json').read_bytes())
        value=verify_conversion(provenance,reference,identity,role,environment['VERSION'],metadata,anonymous_registry)
        (root/'esgz.json').write_bytes(canonical(value))


if __name__=='__main__':
    try:main()
    except (KeyError,OSError,ValueError,subprocess.SubprocessError)as error:
        # Validation messages are authored constants; transport diagnostics and
        # malformed input text are never copied into the failure artifact.
        message=str(error)if type(error)is ValueError else type(error).__name__
        if os.environ.get('ESGZ_FAILURE_DIRECTORY'):
            root=Path(os.environ['ESGZ_FAILURE_DIRECTORY']);root.mkdir(mode=0o700,parents=True,exist_ok=True)
            (root/'failure.json').write_bytes(canonical({'ready':False,'kind':'rainbond-esgz-conversion-failure','reason':message}))
        raise SystemExit('eStargz producer binding rejected: '+message)from None

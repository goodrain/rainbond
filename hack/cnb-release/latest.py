#!/usr/bin/env python3
"""Publish daily Aliyun Builder/Run pairs from this run's verified inventory."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import buildkit_proof
import capabilities
import inventory
import online
import registry_auth
import selectable_smoke

REPOSITORIES={'builder':'ubuntu-noble-builder','run':'ubuntu-noble-run',
              'php_builder':'builder-jammy-full','php_run':'run-jammy-full','buildkit':'buildkit'}
ROLES=('builder','php_builder')
DIGEST=re.compile(r'sha256:[a-f0-9]{64}\Z')
MAX_METADATA=16*1024**2
CREDENTIAL_NAMES={'CNB_REGISTRY_USERNAME','CNB_REGISTRY_PASSWORD','DOCKER_USERNAME','DOCKER_PASSWORD',
                  'DOMESTIC_DOCKER_USERNAME','DOMESTIC_DOCKER_PASSWORD'}


class MissingImage(ValueError):
    """Only explicit missing-manifest responses allow immutable creation."""


def require(condition,message):
    if not condition:raise ValueError(message)


def sha(raw):return hashlib.sha256(raw).hexdigest()
def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def command(args):
    environment={key:value for key,value in os.environ.items()if key not in CREDENTIAL_NAMES}
    try:result=subprocess.run([str(item)for item in args],env=environment,capture_output=True,timeout=3600 if args[1]=='copy'else 900)
    except (OSError,subprocess.TimeoutExpired):raise ValueError('latest registry command failed or timed out')from None
    if result.returncode and args[1]=='digest'and any(marker in result.stderr for marker in(b'MANIFEST_UNKNOWN',b'NAME_UNKNOWN',b'404 Not Found')):
        raise MissingImage('daily immutable image does not exist')
    require(result.returncode==0,'latest registry '+args[1]+' failed; raw diagnostics withheld')
    require(len(result.stdout)<=MAX_METADATA,'latest registry metadata exceeds its bound')
    return result.stdout


def _digest(reference,query):
    value=query(['crane','digest',reference]).decode().strip()
    require(DIGEST.fullmatch(value),'invalid latest image digest')
    return value


def _document(raw,expected,size=None):
    require(isinstance(raw,bytes)and 0<len(raw)<=MAX_METADATA and 'sha256:'+sha(raw)==expected
            and(size is None or len(raw)==size),'fixed image metadata digest or size differs')
    value=json.loads(raw);require(isinstance(value,dict),'image metadata must be an object')
    return value


def _inspect(reference,architectures,query,*,allow_extra=False):
    """Read only a root, child manifests and image config blobs."""
    name,expected=reference.split('@');repository=name.rsplit(':',1)[0]
    root=_document(query(['crane','manifest',reference]),expected)
    require(root.get('schemaVersion')==2,'image manifest schema differs')
    rows=root.get('manifests');children={}
    if rows is None:
        require(len(architectures)==1,'single image architecture scope differs')
        children[architectures[0]]=(expected,root)
    else:
        require(isinstance(rows,list)and(len(rows)>=len(architectures)if allow_extra else len(rows)==len(architectures)),
                'image index architecture scope differs')
        for row in rows:
            require(isinstance(row,dict)and isinstance(row.get('platform',{}),dict)
                    and type(row.get('size'))is int and row['size']>0,'invalid child descriptor')
            platform=row.get('platform',{});arch=platform.get('architecture');digest=row.get('digest')
            require(isinstance(digest,str)and DIGEST.fullmatch(digest),'invalid image child digest')
            # The pristine Run index can carry other platforms/attestations. Its
            # complete original root digest stays fixed; only declared Linux
            # amd64/arm64 images participate in the Builder pairing check.
            if allow_extra and(platform.get('os')!='linux'or arch not in architectures):continue
            require(platform.get('os')=='linux'and arch in architectures and arch not in children
                    and isinstance(digest,str)and DIGEST.fullmatch(digest),'image native child platform differs')
            children[arch]=(digest,_document(query(['crane','manifest',repository+'@'+digest]),digest,row['size']))
    require(set(children)==set(architectures),'complete actual image architectures are required')
    result={}
    for arch,(digest,child)in children.items():
        config=child.get('config',{})
        require(isinstance(config,dict),'native image config descriptor must be an object')
        config_digest=config.get('digest')
        require(child.get('schemaVersion')==2 and isinstance(child.get('layers'),list)
                and isinstance(config_digest,str)and DIGEST.fullmatch(config_digest)
                and type(config.get('size'))is int and config['size']>0,'native image config descriptor is invalid')
        value=_document(query(['crane','blob',repository+'@'+config_digest]),config_digest,config['size'])
        require(value.get('os')=='linux'and value.get('architecture')==arch,'actual image config architecture differs')
        result[arch]={'digest':digest,'config_digest':config_digest,'config':value}
    return result


def _ready(manifest_raw,lock_raw,expected_sha256,build_id):
    require(isinstance(manifest_raw,bytes)and isinstance(lock_raw,bytes)
            and 0<len(manifest_raw)<=MAX_METADATA and 0<len(lock_raw)<=MAX_METADATA,'original finalized input bytes are required')
    require(re.fullmatch('[a-f0-9]{64}',expected_sha256)and sha(manifest_raw)==expected_sha256,
            'manifest differs from this run finalized SHA256')
    manifest=json.loads(manifest_raw);lock=json.loads(lock_raw)
    binding=online.candidate_inputs(manifest,lock,sha(lock_raw))
    require(binding['build_id']==build_id and re.fullmatch('[1-9][0-9]*[.][1-9][0-9]*',build_id),
            'latest publication requires this exact producer run and attempt')
    inventory.validate_manifest(manifest,require_complete=True)
    buildkit_proof.verify_ready(manifest)
    require(set(manifest.get('all_version_smoke',{}))=={'amd64','arm64'},'both all-version native receipts are required')
    if manifest.get('online_readiness'):
        online.verify_candidate(manifest,inventory,buildkit_proof,lock,sha(lock_raw))
    else:
        accepted=copy.deepcopy(manifest)
        accepted.pop('generated_files',None);accepted.pop('console_generated_files',None)
        for arch in ('amd64','arm64'):
            selectable_smoke.validate_receipt(accepted,arch,manifest['all_version_smoke'][arch])
    return manifest,lock,binding


def _destination(role,source,children):
    repository=capabilities.DAILY_REGISTRY+'/'+capabilities.DAILY_REPOSITORIES[role]
    name,checksum=source.split('@');tag=name.rsplit(':',1)[1]
    return {'source':source,'published':repository+':'+tag+'@'+checksum,
            'latest':repository+':latest@'+checksum,'children':children}


def plan(manifest_raw,lock_raw,*,expected_sha256,build_id,query=None):
    query=query or command
    manifest,lock,binding=_ready(manifest_raw,lock_raw,expected_sha256,build_id)
    builders={};runs={}
    shared=lock.get('php')=={'mode':'shared-noble'}
    for role in ROLES:
        if shared and role=='php_builder':
            builders[role]=copy.deepcopy(builders['builder'])
            runs['php_run']=copy.deepcopy(runs['run'])
            continue
        source=manifest['images'][role];run_role='run'if role=='builder'else'php_run';pair=manifest['images'][run_role]
        original=lock['base']['run']if role=='builder'else lock['php']['run']
        require(pair.rsplit('@',1)[1]==original.rsplit('@',1)[1],'paired Run must retain its pristine upstream digest')
        arches=manifest['image_architectures'][role];run_arches=manifest['image_architectures'][run_role]
        require(set(arches)<=set(run_arches),'paired Run lacks an actual Builder architecture')
        for reference in (source,pair):
            tag,digest=reference.split('@')
            require(_digest(tag,query)==digest and _digest(reference,query)==digest,'immutable candidate source tag changed')
        # Extra Run platforms/attestations stay in its original index identity.
        run_children=_inspect(pair,run_arches,query,allow_extra=True)
        runs[run_role]=_destination(run_role,pair,{arch:{'digest':row['digest'],'config_digest':row['config_digest']}
                                                  for arch,row in run_children.items()})
        children=_inspect(source,arches,query);paired=capabilities.paired_run_identity(role,pair)
        verified={}
        for arch,row in children.items():
            value=capabilities.read_config(row['config'],identity=lock,architecture=arch)
            require(value['schema_version']==2 and value.get('image_role')==role
                    and value.get('upstream')==capabilities.image_provenance(lock,role)
                    and value.get('paired_run')==paired,'Builder lacks its locked immutable Run pairing and provenance')
            verified[arch]={'digest':row['digest'],'config_digest':row['config_digest'],
                            'capabilities_sha256':sha(capabilities.canonical(value))}
        target=_destination(role,source,verified);repository=target['latest'].split(':latest@')[0]
        builders[role]={**target,'architectures':{arch:repository+':latest-'+arch+'@'+row['digest']for arch,row in verified.items()},
                        'paired_run':paired}
        require(paired['latest']==runs[run_role]['latest'],'paired Run latest pin differs from the actual publication plan')
    return {'schema_version':1,'kind':'rainbond-cnb-daily-latest','ready':False,
            'producer':{'release':binding['release'],'snapshot':binding['snapshot'],'build_id':build_id,
                        'manifest_sha256':sha(manifest_raw),'lock_sha256':sha(lock_raw)},'builders':builders,'runs':runs}


def _existing(reference,query):
    try:return _digest(reference.split('@')[0],query)
    except MissingImage:return None


def _check(row,reference,query,*,allow_extra=False):
    require(_digest(reference.split('@')[0],query)==reference.split('@')[1],'published daily image tag digest differs')
    actual=_inspect(reference,list(row['children']),query,allow_extra=allow_extra)
    require(all(actual[arch]['digest']==child['digest']and actual[arch]['config_digest']==child['config_digest']
                for arch,child in row['children'].items()),'published daily native configs differ')


def publish(manifest_raw,lock_raw,*,expected_sha256,build_id,query=None,authenticate=None):
    """Check all source evidence, then stage pristine Runs before their Builders."""
    query=query or command
    value=plan(manifest_raw,lock_raw,expected_sha256=expected_sha256,build_id=build_id,query=query)
    require(authenticate is not None,'latest publication requires configured domestic registry authentication')
    authenticate()
    # Private destination reads may need authentication. Every immutable conflict
    # is checked before the first write; mutable latest tags may change digest.
    runs=list({row['published']:row for row in value['runs'].values()}.values())
    builders=list({row['published']:row for row in value['builders'].values()}.values())
    all_rows=[*runs,*builders]
    for row in all_rows:
        observed=_existing(row['published'],query)
        require(observed in(None,row['published'].split('@')[1]),'daily immutable candidate already contains different bytes')
    for group,allow_extra in ((runs,True),(builders,False)):
        for row in group:
            observed=_existing(row['published'],query)
            require(observed in(None,row['published'].split('@')[1]),'daily immutable candidate changed before copy')
            if observed is None:query(['crane','copy',row['source'],row['published'].split('@')[0]])
            _check(row,row['published'],query,allow_extra=allow_extra)
        # Both pristine Run candidates are now retained by immutable tags. A
        # Builder keeps its own Run pin; two mutable aliases never define a pair.
        if allow_extra:
            for row in group:
                query(['crane','copy',row['published'],row['latest'].split('@')[0]])
                _check(row,row['latest'],query,allow_extra=True)
    for row in builders:
        repository=row['published'].split('@')[0].rsplit(':',1)[0]
        for arch,target in row['architectures'].items():
            child=row['children'][arch]
            query(['crane','copy',repository+'@'+child['digest'],target.split('@')[0]])
            _check({'children':{arch:child}},target,query)
    for row in builders:
        query(['crane','copy',row['published'],row['latest'].split('@')[0]])
        _check(row,row['latest'],query)
    return {**value,'ready':True}


def authenticate(environment):
    # Only the existing domestic pair is routed to the fixed daily destination.
    # Docker Hub credentials are neither inherited as fallback nor sent there.
    selected={key:value for key,value in environment.items()if key not in CREDENTIAL_NAMES}
    selected.update(CNB_REGISTRY_USERNAME=environment.get('DOMESTIC_DOCKER_USERNAME',''),
                    CNB_REGISTRY_PASSWORD=environment.get('DOMESTIC_DOCKER_PASSWORD',''))
    return registry_auth.login(capabilities.DAILY_REGISTRY,selected)


def _read(path):
    path=Path(path)
    require(not any(part.is_symlink()for part in(path,*path.parents))and path.is_file()
            and path.stat().st_size<=MAX_METADATA,'bounded original regular input file is required')
    return path.read_bytes()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('manifest','lock','expected-sha256-ap','build-id','output'):parser.add_argument('--'+name,required=True)
    args=parser.parse_args(argv)
    require(re.fullmatch('[A-P]{64}',args.expected_sha256_ap),'finalize SHA256 must use the original A-P encoding')
    expected=args.expected_sha256_ap.translate(str.maketrans('ABCDEFGHIJKLMNOP','0123456789abcdef'))
    output=Path(args.output)
    require(not output.exists()and not any(part.is_symlink()for part in(output,*output.parents))
            and output.parent.is_dir(),'latest receipt output must be fresh and unlinked')
    raw,lock_raw=_read(args.manifest),_read(args.lock)
    value=publish(raw,lock_raw,expected_sha256=expected,build_id=args.build_id,
                  authenticate=lambda:authenticate(dict(os.environ)))
    with output.open('xb')as stream:stream.write(canonical(value)+b'\n')
    return value


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError):raise SystemExit('daily latest publication failed; no success receipt was produced')from None

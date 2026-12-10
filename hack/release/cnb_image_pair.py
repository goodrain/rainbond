"""Freeze daily Builder/Run pairs, then publish content-preserving version aliases.

All I/O is supplied by the caller. This module reads OCI metadata only, never
layers, and never creates a capability document, Run image or runtime resolver.
The default capability reader is the canonical CI producer's validator. Schema
1 has no pairing evidence and therefore cannot authorize this new operation.
"""
import copy
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import capabilities
from online import CANDIDATE_REPOSITORIES

ROLES=('builder','run','php_builder','php_run')
PAIRS={'builder':'run','php_builder':'php_run'}
REPOSITORIES={role:CANDIDATE_REPOSITORIES[role]for role in ROLES}
LABEL=capabilities.LABEL
PLATFORM_NAMESPACE='registry.cn-hangzhou.aliyuncs.com/goodrain'
INDEX_TYPES={'application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE_TYPES={'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'}
UNSUPPORTED_ARTIFACT_TYPE='application/vnd.oci.artifact.manifest.v1+json'
CONFIG_TYPES={'application/vnd.oci.image.config.v1+json','application/vnd.docker.container.image.v1+json'}
DIGEST=re.compile(r'sha256:[a-f0-9]{64}\Z')
REPOSITORY=re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+\Z')
TAG=re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z')
METADATA_LIMIT=16*1024**2
SELECTION_LIMIT=4*1024**2
TOTAL_METADATA_LIMIT=64*1024**2


def require(condition,message):
    if not condition:raise ValueError(message)


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def sha(raw):return hashlib.sha256(raw).hexdigest()


def tag_reference(reference):
    require(isinstance(reference,str)and '@'not in reference and not re.search(r'\s',reference), 'bounded image tag reference required')
    last=reference.rsplit('/',1)[-1];tag=None
    if ':'in last:repository,tag=reference.rsplit(':',1)
    else:repository=reference
    require(REPOSITORY.fullmatch(repository)and '..'not in repository and '//'not in repository
            and(tag is None or TAG.fullmatch(tag)), 'image repository or tag is invalid')
    return repository,tag,None


def image_reference(reference):
    require(isinstance(reference,str)and reference.count('@')==1,'immutable image reference required')
    name,digest=reference.split('@');repository,tag,_=tag_reference(name)
    require(DIGEST.fullmatch(digest),'complete image SHA256 required')
    return repository,tag,digest


def _json(raw):
    require(isinstance(raw,bytes)and 0<len(raw)<=METADATA_LIMIT,'bounded original image metadata required')
    def pairs(rows):
        value={}
        for key,item in rows:
            require(key not in value,'duplicate image metadata fields rejected');value[key]=item
        return value
    try:value=json.loads(raw,object_pairs_hook=pairs,parse_constant=lambda _value:(_ for _ in()).throw(ValueError()))
    except (ValueError,UnicodeError):raise ValueError('original image metadata JSON rejected')from None
    require(isinstance(value,dict),'original image metadata object required');return value


def _descriptor(value,*,metadata=True):
    require(isinstance(value,dict)and DIGEST.fullmatch(str(value.get('digest','')))
            and type(value.get('size'))is int and 0<=value['size']<=(METADATA_LIMIT if metadata else 64*1024**3)
            and isinstance(value.get('mediaType'),str)and value['mediaType']
            and not value.get('urls')and 'data'not in value,'complete bounded local OCI descriptor required')


def _graph(reference,reader,root_raw=None):
    repository,_,digest=image_reference(reference);pinned=repository+'@'+digest
    documents={};configs={};native={};active=set();visited=set();total=0
    def document(checksum,kind,size=None):
        nonlocal total
        require(DIGEST.fullmatch(str(checksum)),'complete original OCI digest required')
        if checksum not in documents:
            raw=(root_raw if checksum==digest and root_raw is not None else
                 reader.get_blob(repository+'@'+checksum)if kind=='blob'else reader.get_manifest(repository+'@'+checksum))
            require(isinstance(raw,bytes)and 0<len(raw)<=METADATA_LIMIT
                    and(size is None or len(raw)==size)and 'sha256:'+sha(raw)==checksum,
                    'original OCI metadata digest or size differs')
            total+=len(raw);require(total<=TOTAL_METADATA_LIMIT and len(documents)<4096,'OCI metadata graph exceeds bound')
            documents[checksum]=_json(raw)
        return documents[checksum]
    def walk(checksum,kind=None,size=None,platform=None,depth=0):
        require(depth<=32 and checksum not in active,'cyclic or excessive OCI metadata graph')
        value=document(checksum,'manifest',size);actual=value.get('mediaType',kind)
        require(actual!=UNSUPPORTED_ARTIFACT_TYPE, 'OCI artifact manifest format is unsupported by accepted release verification')
        require(value.get('schemaVersion')==2 and actual in INDEX_TYPES|IMAGE_TYPES
                and(kind is None or actual==kind),'original OCI manifest schema/media type differs')
        if checksum in visited:
            if actual in IMAGE_TYPES and platform is not None:
                config_descriptor=value.get('config');_descriptor(config_descriptor)
                config=document(config_descriptor['digest'],'blob',config_descriptor['size'])
                require(isinstance(platform,dict)and platform.get('os')==config.get('os')
                        and platform.get('architecture')==config.get('architecture'),
                        'OCI descriptor platform differs from actual config')
            return
        active.add(checksum)
        if actual in INDEX_TYPES:
            rows=value.get('manifests');require(isinstance(rows,list)and 0<len(rows)<=256,'bounded complete OCI index required')
            children=set()
            for row in rows:
                _descriptor(row);require(row['digest']not in children,'duplicate OCI index child rejected');children.add(row['digest'])
                walk(row['digest'],row['mediaType'],row['size'],row.get('platform'),depth+1)
        elif actual in IMAGE_TYPES:
            descriptor=value.get('config');_descriptor(descriptor)
            require(descriptor['mediaType']in CONFIG_TYPES,'supported original image config required')
            config=document(descriptor['digest'],'blob',descriptor['size'])
            os_name,arch=config.get('os'),config.get('architecture')
            require(isinstance(os_name,str)and isinstance(arch,str),'actual image config platform required')
            if platform is not None:
                require(isinstance(platform,dict)and platform.get('os')==os_name
                        and platform.get('architecture')==arch,'OCI descriptor platform differs from actual config')
            if os_name=='linux'and arch in('amd64','arm64'):
                require(arch not in native,'duplicate native OCI image architecture')
                native[arch]={'manifest_digest':checksum,'config_digest':descriptor['digest']};configs[arch]=config
            layers=value.get('layers');require(isinstance(layers,list),'original OCI layers required')
            for layer in layers:_descriptor(layer,metadata=False)
        if 'subject'in value:
            subject=value['subject'];_descriptor(subject);walk(subject['digest'],subject['mediaType'],subject['size'],None,depth+1)
        active.remove(checksum);visited.add(checksum)
    walk(digest)
    require(native,'original image must contain a supported Linux platform')
    return {'reference':pinned,'digest':digest,'architectures':sorted(native),
            'native':dict(sorted(native.items())),'metadata_digests':sorted(documents)},configs


def _accepted(version,manifest,manifest_sha256,lock_sha256):
    require(isinstance(version,str)and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',version), 'complete platform release version required')
    require(all(isinstance(value,str)and re.fullmatch('[a-f0-9]{64}',value)for value in(manifest_sha256,lock_sha256)), 'original manifest and lock SHA256 required')
    require(isinstance(manifest,dict)and manifest.get('release')==version and manifest.get('lock_sha256')==lock_sha256
            and manifest.get('test_only',False)is False,'accepted manifest version/lock must match the platform release')
    images=manifest.get('images');arches=manifest.get('image_architectures')
    require(isinstance(images,dict)and set(images)==set(CANDIDATE_REPOSITORIES)
            and isinstance(arches,dict)and set(arches)==set(images),'complete accepted five-role image inventory required')
    for role in ROLES:
        repository,tag,_=image_reference(images[role])
        require(repository.rsplit('/',1)[-1]==REPOSITORIES[role]and tag is not None,'accepted image role repository/tag differs')
        actual=arches[role]
        require(isinstance(actual,list)and actual and all(isinstance(a,str)for a in actual)
                and len(set(actual))==len(actual)and set(actual)<= {'amd64','arm64'},'accepted actual image architectures required')


def _pair(document,role,arch):
    require(isinstance(document,dict)and type(document.get('schema_version'))is int and document['schema_version']==2
            and document.get('image_role')==role and document.get('architecture')==arch,
            'daily Builder schema2 with its actual role/architecture and paired Run is required')
    identity={name:document.get(name)for name in('release','snapshot')}
    require(isinstance(identity['release'],str)and 0<len(identity['release'])<=128
            and re.fullmatch('[a-f0-9]{16}',str(identity['snapshot'])),'actual daily producer identity required')
    run=document.get('paired_run');require(isinstance(run,dict)and set(run)=={'kind','reference','tag','digest','latest'}
            and run.get('kind')=='image','complete immutable paired Run required')
    repository,tag,digest=image_reference(run['reference'])
    require(tag==run['tag']and digest==run['digest']and repository.rsplit('/',1)[-1]==REPOSITORIES[PAIRS[role]], 'paired Run reference/tag/digest or role differs')
    require(run.get('latest')==PLATFORM_NAMESPACE+'/'+REPOSITORIES[PAIRS[role]]+':latest@'+digest,
            'paired Run latest binding must name its canonical Aliyun tag and original digest')
    prefix=identity['release'].removeprefix('v').removesuffix('-release')+'-cnb.'+identity['snapshot']+'.'
    require(tag.startswith(prefix)and re.fullmatch('[A-Za-z0-9_.-]{1,40}',tag[len(prefix):]),'paired Run producer build identity differs')
    upstream=document.get('upstream');require(isinstance(upstream,dict)and isinstance(upstream.get('run'),dict)
            and upstream['run'].get('digest')==digest,'paired Run must retain the original upstream digest')
    return run,{**identity,'build_id':tag[len(prefix):]}


def _collect(version,manifest,manifest_sha256,lock_sha256,reader,builder_sources=None,read_capabilities=None):
    _accepted(version,manifest,manifest_sha256,lock_sha256)
    read_capabilities=read_capabilities or capabilities.read_config
    roles={};pairs={};daily=None
    for builder,run_role in PAIRS.items():
        _accepted_repo,_,expected_digest=image_reference(manifest['images'][builder])
        source_repo=PLATFORM_NAMESPACE+'/'+REPOSITORIES[builder]
        latest=source_repo+':latest'
        if builder_sources is None:
            raw=reader.get_manifest(latest)
            require(isinstance(raw,bytes)and 0<len(raw)<=METADATA_LIMIT,'bounded latest Builder metadata required')
            reference=source_repo+'@sha256:'+sha(raw)
        else:
            reference=builder_sources[builder];repo,_,_=image_reference(reference)
            require(repo==source_repo,'selected Builder repository differs from canonical platform source');raw=None
        require(image_reference(reference)[2]==expected_digest,
                'daily Builder differs from accepted candidate; prepare, scan and accept the selected pair again')
        graph,configs=_graph(reference,reader,raw)
        require(set(graph['architectures'])==set(manifest['image_architectures'][builder]),'Builder actual architecture inventory differs from acceptance')
        labels={};paired=None
        for arch,config in sorted(configs.items()):
            document=read_capabilities(config,architecture=arch);run,identity=_pair(document,builder,arch)
            if daily is None:daily=identity
            require(identity==daily,'Builder pairs mix different daily producer builds')
            require(paired is None or canonical(paired)==canonical(run),'Builder native configs specify different Run roots')
            paired=copy.deepcopy(run)
            label=config.get('config',{}).get('Labels',{}).get(LABEL)
            require(isinstance(label,str)and len(label.encode())<=capabilities.MAX_LABEL_BYTES,'original bounded capability label required')
            require(canonical(document)==canonical(_json(label.encode())),'canonical capabilities differ from original label bytes')
            labels[arch]={'raw':label,'sha256':sha(label.encode())}
        graph['capability_labels']=labels;roles[builder]=graph
        approved_repo,_,approved_digest=image_reference(manifest['images'][run_role])
        paired_repo,_,paired_digest=image_reference(paired['reference'])
        # Bind the namespace before touching any metadata chosen by the label.
        canonical_run_repo=PLATFORM_NAMESPACE+'/'+REPOSITORIES[run_role]
        require(paired_repo in(approved_repo,canonical_run_repo)and paired_digest==approved_digest,
                'paired Run differs from accepted source repository or digest; prepare and accept again')
        run_graph,_=_graph(canonical_run_repo+'@'+paired_digest,reader)
        require(set(run_graph['architectures'])==set(manifest['image_architectures'][run_role])
                and set(graph['architectures'])<=set(run_graph['architectures']), 'paired Run must cover Builder platforms and match its accepted full index')
        roles[run_role]=run_graph;pairs[builder]={'captured_from':latest,'paired_run':paired}
    result={'schema_version':1,'kind':'rainbond-cnb-release-image-selection','platform_version':version,
            'manifest_sha256':manifest_sha256,'lock_sha256':lock_sha256,'daily_identity':daily,
            'pairs':pairs,'roles':{role:roles[role]for role in ROLES},'platform_deployed':False}
    require(len(canonical(result))<=SELECTION_LIMIT,'bounded image selection required');return result


def capture(platform_version,accepted_manifest,manifest_sha256,lock_sha256,reader,*,read_capabilities=None):
    return _collect(platform_version,accepted_manifest,manifest_sha256,lock_sha256,reader,read_capabilities=read_capabilities)


def validate(selection,accepted_manifest,manifest_sha256,lock_sha256,reader,*,read_capabilities=None):
    require(isinstance(selection,dict)and type(selection.get('schema_version'))is int and selection['schema_version']==1
            and selection.get('kind')=='rainbond-cnb-release-image-selection','original platform image selection required')
    roles=selection.get('roles');pairs=selection.get('pairs')
    require(isinstance(roles,dict)and set(roles)==set(ROLES)
            and all(isinstance(row,dict)for row in roles.values())
            and isinstance(pairs,dict)and set(pairs)==set(PAIRS), 'complete original pair/role selection required')
    sources={role:roles[role].get('reference')for role in PAIRS}
    actual=_collect(selection.get('platform_version'),accepted_manifest,manifest_sha256,lock_sha256,reader,
                    builder_sources=sources,read_capabilities=read_capabilities)
    require(canonical(selection)==canonical(actual),'image selection differs from original accepted images or label bytes')
    return selection


def _targets(selection):
    return [(role,namespace+'/'+REPOSITORIES[role]+':'+selection['platform_version'])
            for role in('run','php_run','builder','php_builder')
            for namespace in(PLATFORM_NAMESPACE,)]


def _destination(target,source,reader):
    raw=reader.get_manifest(target,missing=True)
    if raw is None:return False
    require(isinstance(raw,bytes)and 'sha256:'+sha(raw)==source['digest'], 'platform image target already contains a different digest')
    repo,_,_=tag_reference(target);graph,_=_graph(repo+'@'+source['digest'],reader,raw)
    expected={key:value for key,value in source.items()if key not in('reference','capability_labels')}
    require({key:value for key,value in graph.items()if key!='reference'}==expected,'platform target metadata/config identity differs')
    return True


def verify_targets(selection,reader):
    """Read back every published alias; never authenticate, copy or read latest.

    Callers first validate the accepted selection. These local shape checks keep
    this public read-only boundary restricted to canonical platform targets.
    """
    require(isinstance(selection,dict)and isinstance(selection.get('platform_version'),str)
            and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',selection['platform_version']),
            'complete selected platform version required for target verification')
    roles=selection.get('roles')
    require(isinstance(roles,dict)and set(roles)==set(ROLES)
            and all(isinstance(row,dict)and DIGEST.fullmatch(str(row.get('digest','')))for row in roles.values()),
            'complete selected image roots required for target verification')
    for role,target in _targets(selection):
        require(_destination(target,roles[role],reader), 'published platform image target is missing')
    return True


def publish(selection,accepted_manifest,manifest_sha256,lock_sha256,reader,copier,authenticate,*,read_capabilities=None):
    validate(selection,accepted_manifest,manifest_sha256,lock_sha256,reader,read_capabilities=read_capabilities)
    targets=_targets(selection);missing=[]
    for role,target in targets:
        if not _destination(target,selection['roles'][role],reader):missing.append((role,target))
    if missing:authenticate()
    copied=[]
    for role,target in missing:
        source=selection['roles'][role]
        if _destination(target,source,reader):continue
        copier(source['reference'],target)
        require(_destination(target,source,reader),'platform image copy did not preserve its source content')
        copied.append(target)
    # Pre-existing aliases can change while another role is being copied. Read
    # every destination again before emitting a successful publication receipt.
    verify_targets(selection,reader)
    return {'schema_version':1,'kind':'rainbond-cnb-release-image-publication','platform_version':selection['platform_version'],
            'selection_sha256':sha(canonical(selection)),'manifest_sha256':manifest_sha256,'lock_sha256':lock_sha256,
            'images':{role:{'source':selection['roles'][role]['reference'],'targets':[target+'@'+selection['roles'][role]['digest']
                       for candidate,target in targets if candidate==role]}for role in ROLES},
            'copied_targets':copied,'verified':True,'platform_deployed':False}

"""Validate F's normal producer and expose a separate immutable fresh8 view.

No source re-selection, Buildx run, registry mutation, or producer rewriting.
Registry metadata and original native parts must be provided by exact refs.
"""
import copy
import hashlib
import json
import re

import continuation_contract as c

INDEX='application/vnd.oci.image.index.v1+json'
MANIFEST='application/vnd.oci.image.manifest.v1+json'
CONFIG='application/vnd.oci.image.config.v1+json'
INDEXES={INDEX,'application/vnd.docker.distribution.manifest.list.v2+json'}
MANIFESTS={MANIFEST,'application/vnd.docker.distribution.manifest.v2+json'}
DIGEST=re.compile(r'sha256:[0-9a-f]{64}\Z')
IMAGE=re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[a-f0-9]{64}\Z')
OWNERS={r:('rainbond-console'if r=='rainbond'else r if r in('rainbond-ui','rainbond-operator')else'rainbond')for r in c.ROLES}


def pairs(rows):
    value={}
    for key,item in rows:
        c.require(key not in value,'duplicate JSON evidence fields');value[key]=item
    return value


def parse(raw):
    c.require(isinstance(raw,bytes)and 0<len(raw)<=c.MAX_META)
    return json.loads(raw,object_pairs_hook=pairs)


def read_exact(ref,read):
    c.validate_ref(ref);raw=read(ref)
    c.require(isinstance(raw,bytes)and len(raw)==ref['size']and hashlib.sha256(raw).hexdigest()==ref['sha256'],
            'original metadata ref bytes or size changed')
    return parse(raw)


def normal_release_v2(raw,request,read):
    c.validate_request(request);p=request['platform']
    c.require(p['kind']=='rainbond-normal-release-platform-producer/v2')
    c.require(len(raw)==p['provenance']['size']and hashlib.sha256(raw).hexdigest()==p['provenance']['sha256'])
    pub=parse(raw)
    c.exact(pub,('schema_version','kind','test_only','tag','cnb_snapshot','cnb_manifest_sha256','lock_sha256',
                 'producer','source_origins','images','registry_refs','native_parts','metadata'))
    c.require(pub['schema_version']==2 and pub['kind']=='rainbond-normal-release-platform-producer'
            and pub['test_only']is(request['mode']=='test')and pub['tag']==request['intent']['platform_tag']
            and pub['cnb_snapshot']==request['intent']['snapshot']and pub['cnb_manifest_sha256']==request['online_manifest']['sha256']
            and pub['lock_sha256']==request['lock']['sha256']and pub['producer']==p['producer'])
    records=read_exact(p['producer_records'],read)
    c.validate_jobs(records,p['producer'],p['native_jobs'])
    sources=pub['source_origins']
    c.exact(sources,('rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart','console-sdk'))
    for name,origin in sources.items():
        c.validate_origin(origin)
        if name!='console-sdk':c.require(origin['kind']=='git')
    c.require(sources['console-sdk']['kind']=='archive'and sources['console-sdk']['provider']=='gitee',
            'normal Console adapter preserves its actual Gitee archive origin')
    origin=sources['console-sdk'];capture=read_exact(origin['capture'],read)
    c.exact(capture,('schema_version','kind','producer','job_id','origin'))
    c.require(capture['schema_version']==1 and capture['kind']=='source-archive-capture'
            and capture['producer']==p['producer']and capture['job_id']in(p['native_jobs']['rainbond/amd64'],p['native_jobs']['rainbond/arm64'])
            and capture['origin']=={k:v for k,v in origin.items()if k not in('kind','capture')},
            'actual Console origin capture differs from its native producer evidence')
    metadata=pub['metadata'];c.require(isinstance(metadata,dict)and 0<len(metadata)<=4096)
    c.require(all(c.digest(k)and isinstance(v,dict)and v.get('sha256')==k for k,v in metadata.items()))
    for value in metadata.values():c.validate_ref(value)
    c.require(sum(v['size']for v in metadata.values())<=64*1024**2,'metadata graph exceeds bounded adapter')
    documents={};active=set();walk_cache={}
    def doc(digest):
        c.require(isinstance(digest,str)and DIGEST.fullmatch(digest))
        if digest not in documents:
            c.require(digest[7:]in metadata,'original index/child/config evidence missing')
            documents[digest]=read_exact(metadata[digest[7:]],read)
        return documents[digest]
    def descriptor(row):
        c.require(isinstance(row,dict)and isinstance(row.get('digest'),str)and DIGEST.fullmatch(row['digest'])
                and type(row.get('size'))is int and 0<=row['size']<=128*1024**3)
        return row['digest']
    def child(row):
        digest=descriptor(row);body=doc(digest)
        c.require(metadata[digest[7:]]['size']==row['size'])
        return body
    def walk(digest,depth=0):
        c.require(depth<=64 and digest not in active,'cyclic or deep OCI graph')
        if digest in walk_cache:return walk_cache[digest]
        body=doc(digest);c.require(isinstance(body,dict)and body.get('schemaVersion')==2)
        active.add(digest);found={digest}
        try:
            if body.get('mediaType')in INDEXES:
                rows=body.get('manifests');c.require(isinstance(rows,list)and 0<len(rows)<=256)
                for row in rows:child(row);found.update(walk(row['digest'],depth+1))
            else:
                c.require(body.get('mediaType')in MANIFESTS and isinstance(body.get('layers'),list))
                child(body['config'])
                for layer in body['layers']:descriptor(layer)
            walk_cache[digest]=found;return found
        finally:active.remove(digest)
    images=pub['images'];c.require(isinstance(images,dict)and set(images)==c.ROLES)
    native_parts=pub['native_parts'];c.require(isinstance(native_parts,dict)and set(native_parts)==set(p['native_jobs']))
    parts_sha={}
    for role,row in images.items():
        c.exact(row,('image','children','configs','source_commit'))
        c.require(isinstance(row['image'],str)and IMAGE.fullmatch(row['image']))
        reference,digest=row['image'].split('@');c.require(reference.rsplit(':',1)[-1]==pub['tag'])
        c.require(reference.rsplit('/',1)[-1].split(':',1)[0]==role)
        c.exact(row['children'],c.ARCHES);c.exact(row['configs'],c.ARCHES)
        c.require(row['source_commit']==sources[OWNERS[role]]['commit'])
        root=doc(digest);c.require(root.get('mediaType')in INDEXES);walk(digest)
        for arch in c.ARCHES:
            ref=row['children'][arch];c.require(isinstance(ref,str)and IMAGE.fullmatch(ref)and ref.split('@')[0]==reference)
            selected=ref.split('@')[1]
            matches=[r for r in root['manifests']if r.get('platform',{}).get('os')=='linux'and r.get('platform',{}).get('architecture')==arch]
            c.require(len(matches)==1 and matches[0].get('digest')==selected,'actual native child differs')
            manifest=child(matches[0]);c.require(manifest.get('mediaType')in MANIFESTS)
            config=child(manifest['config'])
            c.require(manifest['config']['digest']==row['configs'][arch]and config.get('os')=='linux'and config.get('architecture')==arch,
                    'native config digest or actual architecture differs')
            key=role+'/'+arch;part_ref=native_parts[key];part=read_exact(part_ref,read)
            if part.get('producer',{}).get('attempt')!=p['producer']['attempt']:raise c.ProducerAttemptMismatch()
            c.exact(part,('schema_version','kind','role','architecture','producer','job_id','checkout',
                         'original_dockerfile_sha256','actual_dockerfile_sha256','buildx_digest',
                         'cnb_manifest_sha256','lock_sha256','console_inputs'))
            c.require(part['schema_version']==1 and part['kind']=='rainbond-platform-native-part'
                    and part['role']==role and part['architecture']==arch and part['producer']==p['producer']
                    and part['job_id']==p['native_jobs'][key]and part['checkout']==sources[OWNERS[role]]
                    and part['cnb_manifest_sha256']==pub['cnb_manifest_sha256']and part['lock_sha256']==pub['lock_sha256']
                    and c.digest(part['original_dockerfile_sha256'])and c.digest(part['actual_dockerfile_sha256']))
            c.require(selected in walk(part['buildx_digest']),'published native child is absent from original Buildx output')
            if role=='rainbond':
                expected=dict(ui_image=images['rainbond-ui']['children'][arch],chart_origin=sources['rainbond-chart'],sdk_origin=sources['console-sdk'])
                c.require(part['console_inputs']==expected,'Console actual UI/chart/SDK sources differ')
            else:c.require(part['console_inputs']is None)
            parts_sha[key]=part_ref['sha256']
    refs=pub['registry_refs'];c.require(isinstance(refs,list)and len(refs)==15)
    seen=set();primary=set();aliases=set()
    for row in refs:
        c.exact(row,('role','reference','alias_of'));role=row['role'];reference=row['reference']
        c.require(role in c.ROLES and isinstance(reference,str)and IMAGE.fullmatch(reference)and reference not in seen)
        seen.add(reference)
        c.require(reference.split('@')[1]==images[role]['image'].split('@')[1]
                and reference.split('@')[0].rsplit(':',1)[1]==pub['tag'],'alias changed actual image identity')
        if row['alias_of']is None:
            c.require(role not in primary and reference==images[role]['image']);primary.add(role)
        else:
            c.require(role not in aliases and row['alias_of']==images[role]['image']and reference!=row['alias_of']);aliases.add(role)
    c.require(primary==c.ROLES and len(aliases)==7)
    return dict(schema_version=1,kind='rainbond-normal-release-fresh-view',adapter='normal_release_v2',
        original_producer_sha256=hashlib.sha256(raw).hexdigest(),original_producer=copy.deepcopy(p['producer']),
        original_parent_status=records['run']['status'],original_parent_conclusion=records['run']['conclusion'],
        producer_records_sha256=p['producer_records']['sha256'],cnb_manifest_sha256=pub['cnb_manifest_sha256'],
        lock_sha256=pub['lock_sha256'],cnb_snapshot=pub['cnb_snapshot'],tag=pub['tag'],test_only=pub['test_only'],
        source_origins=copy.deepcopy(sources),images=copy.deepcopy(images),registry_refs=copy.deepcopy(refs),
        registry_ref_count=15,native_part_count=16,native_parts_sha256=parts_sha,
        whole_run_promoted_to_success=False,ready=False)

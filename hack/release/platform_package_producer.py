#!/usr/bin/env python3
"""Prepare, pack and bind a signed platform update from the original producer.

No keys are created or registered. prepare reads the completed delivery; pack
alone calls the existing Go publisher with an already provisioned key file.
finalize records its actual running job; artifact-ref follows the actual upload.
"""
import argparse
import base64
import contextlib
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

from dev_build_proof import canonical, require, sha
import release_build_proof as producer

_spec=importlib.util.spec_from_file_location('_rainbond_platform_package_release',Path(__file__).with_name('release.py'))
require(_spec is not None and _spec.loader is not None,'canonical public release source missing')
release=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(release)
COMPONENTS=dict(release.UPGRADE_COMPONENTS)
require(set(COMPONENTS)=={'rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'},'reviewed four-component update scope required')
sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire as wire
import oci_archive as oci

SOURCE_ROOT=Path(__file__).resolve().parents[2]
REPO='goodrain/rainbond'
ARCHES=('amd64','arm64')
MAX_META=8*1024**2
MAX_ARCHIVE=40*1024**3
MAX_PAYLOAD=64*1024**3


def regular(path,limit=None):
    path=Path(path).absolute()
    require(not any(p.is_symlink()for p in(path,*path.parents))and path.is_file()
            and path.stat().st_nlink==1 and(limit is None or path.stat().st_size<=limit),'bounded independent regular file required')
    return path


def file_sha(path):return oci.sha(regular(path))


def read_json(path):return json.loads(regular(path,MAX_META).read_bytes())


def write_new(path,value):
    path=Path(path);raw=canonical(value);require(len(raw)<=MAX_META,'public metadata exceeds bound')
    with path.open('xb')as output:output.write(raw)


def bundle_module():
    try:
        import offline_bundle
    except ModuleNotFoundError as error:
        raise ValueError('required committed hack/cnb-release/offline_bundle.py and its complete dependencies are missing')from error
    return offline_bundle


def metadata_module(source_root):
    """Load the one canonical metadata reader from this candidate checkout."""
    path=Path(source_root).absolute()/'hack/offline-acceptance-assets/artifact_metadata.py'
    require(path.is_file(),'required committed canonical artifact metadata reader is missing')
    path=regular(path,MAX_META)
    spec=importlib.util.spec_from_file_location('_rainbond_platform_artifact_metadata',path)
    require(spec is not None and spec.loader is not None,'canonical artifact metadata source unavailable')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    require(callable(getattr(module,'read',None)),'canonical artifact metadata read API missing')
    return module


class MetadataReader:
    """Route metadata reads through the owner; retain the original API/cache.

    The current callers use read(ref). Transport-limit overrides deliberately
    raise TypeError instead of being silently dropped by this bounded adapter.
    The canonical reader receives the underlying reader, never this proxy.
    """
    def __init__(self,reader,source_root):
        self._reader=reader;self._metadata=metadata_module(source_root)

    def read(self,reference):
        return self._metadata.read(self._reader,reference)

    def __getattr__(self,name):
        return getattr(self._reader,name)


def metadata(reader,reference):
    c.validate_ref(reference);raw=reader.read(reference)
    require(isinstance(raw,bytes)and len(raw)==reference['size']and sha(raw)==reference['sha256'],'original immutable metadata bytes differ')
    value=json.loads(raw);require(isinstance(value,dict),'original JSON object required')
    return value,raw


def authority(environment,caller,key_id,trust_raw,trust_ref):
    require(environment.get('GITHUB_REPOSITORY')==REPO and environment.get('GITHUB_REF')=='refs/heads/main'
            and environment.get('GITHUB_EVENT_NAME')=='workflow_dispatch','official main signing dispatch required')
    require(c.commit(environment.get('GITHUB_SHA'))and environment.get('GITHUB_WORKFLOW_SHA',environment['GITHUB_SHA'])==environment['GITHUB_SHA'],
            'exact signing workflow source required')
    allowed={s.strip()for s in environment.get('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS','').split(',')if s.strip()}
    require(caller in allowed and re.fullmatch(r'[.]github/workflows/[A-Za-z0-9_.-]+[.]ya?ml',caller or''),'signing caller is not independently approved')
    require(environment.get('GITHUB_WORKFLOW_REF')==REPO+'/'+caller+'@refs/heads/main',
            'declared signing caller differs from the actual workflow reference')
    expected=environment.get('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256','')
    require(c.digest(expected)and trust_ref.get('sha256')==expected and sha(trust_raw)==expected,'independently provisioned public trust SHA256 required')
    trust=json.loads(trust_raw)
    require(isinstance(trust,dict)and re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,127}',key_id or'')
            and key_id in trust and all(isinstance(k,str)and isinstance(v,str)and len(base64.b64decode(v,validate=True))==32 for k,v in trust.items()),
            'publisher key_id must already exist in the independent public trust')


def component_inputs(proof):
    require(proof.get('schema_version')==2 and proof.get('kind')=='rainbond-normal-release-platform-producer'
            and proof.get('test_only')is False,'real normal production producer required')
    require(isinstance(proof.get('tag'),str)and release.TAG_RE.fullmatch(proof['tag']),'formal candidate release version required')
    require(isinstance(proof.get('images'),dict),'original platform images required')
    images={};architectures={};components={}
    for component,role in sorted(COMPONENTS.items()):
        row=proof.get('images',{}).get(role,{})
        require(isinstance(row,dict),'original platform role metadata required')
        image=row.get('image','')
        require(isinstance(image,str)and re.fullmatch(re.escape('docker.io/rainbond/'+role+':'+proof['tag'])+'@sha256:[a-f0-9]{64}',image),
                'platform role must use its exact original primary digest')
        require(isinstance(row.get('children'),dict)and isinstance(row.get('configs'),dict)
                and set(row['children'])==set(ARCHES)and set(row['configs'])==set(ARCHES),'both original native children and configs required')
        for arch in ARCHES:
            require(isinstance(row['children'][arch],str)and isinstance(row['configs'][arch],str)
                    and re.fullmatch(re.escape(image.split('@')[0])+'@sha256:[a-f0-9]{64}',row['children'][arch])
                    and re.fullmatch('sha256:[a-f0-9]{64}',row['configs'][arch]),'original native image identity missing')
        images[role]=image;architectures[role]=list(ARCHES)
        components[component]={'reference':image,'architectures':list(ARCHES)}
    return images,architectures,components


def selected_architectures(value):
    require(isinstance(value,str)and value in('amd64,arm64','amd64','arm64'),'exact supported bundle architecture selection required')
    return value.split(',')


def declared_components(components,architectures):
    return {name:{'reference':row['reference'],'architectures':list(architectures)}for name,row in components.items()}


@contextlib.contextmanager
def decompressed(path):
    environment={k:os.environ[k]for k in('PATH','LANG','LC_ALL')if k in os.environ}
    process=subprocess.Popen(['zstd','-dc','--',str(path)],env=environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        yield process.stdout
        process.stdout.close();error=process.stderr.read(8193)
        require(process.wait(timeout=60)==0 and len(error)<=8192,'original OCI decompression failed')
    except BaseException:
        if process.poll()is None:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        raise
    finally:
        process.stdout.close();process.stderr.close()


def extract_oci(archive,destination):
    destination=Path(destination);destination.mkdir(mode=0o700);seen=set();total=0
    with decompressed(archive)as stream,tarfile.open(fileobj=stream,mode='r|')as source:
        for member in source:
            name=member.name[2:]if member.name.startswith('./')else member.name
            c.relative(name.rstrip('/'))
            require(name not in seen and len(seen)<100000,'duplicate or excessive OCI source members');seen.add(name)
            require(member.sparse is None and(member.isdir()or member.isfile()),'OCI links or special files rejected')
            if member.isdir():
                require(name.rstrip('/')in('blobs','blobs/sha256'),'unexpected OCI directory');continue
            require(name in('index.json','oci-layout')or re.fullmatch('blobs/sha256/[a-f0-9]{64}',name),'unexpected OCI source path')
            total+=member.size;require(0<=member.size<=MAX_PAYLOAD and total<=MAX_PAYLOAD,'OCI payload exceeds bound')
            path=destination/name;path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            h=__import__('hashlib').sha256();count=0;body=source.extractfile(member)
            with path.open('xb')as output:
                for part in iter(lambda:body.read(1024**2),b''):
                    count+=len(part);require(count<=member.size,'OCI member exceeds declared size');h.update(part);output.write(part)
            require(count==member.size and(not name.startswith('blobs/')or h.hexdigest()==Path(name).name),'original OCI blob hash or size differs')
    return destination


def project_oci(original,destination,images,architectures):
    original=Path(original);destination=Path(destination);destination.mkdir(mode=0o700)
    require(oci.metadata(original/'oci-layout')=={'imageLayoutVersion':'1.0.0'},'original OCI layout missing')
    root=oci.metadata(original/'index.json');rows=root.get('manifests');require(isinstance(rows,list),'original OCI roots missing')
    used={};visited=set();active=set()
    def blob(desc):
        require(isinstance(desc,dict)and isinstance(desc.get('digest'),str)and oci.DIGEST.fullmatch(desc['digest'])
                and type(desc.get('size'))is int and 0<=desc['size']<=MAX_PAYLOAD,'invalid original OCI descriptor')
        path=regular(original/'blobs/sha256'/desc['digest'][7:])
        require(path.stat().st_size==desc['size']and file_sha(path)==desc['digest'][7:],'original OCI closure bytes differ')
        used[desc['digest']]=path;return path
    def walk(desc,depth=0):
        path=blob(desc);digest=desc['digest']
        require(depth<=64 and len(used)<=50000 and digest not in active,'cyclic or excessive OCI closure')
        if digest in visited:return
        active.add(digest);value=oci.metadata(path);kind=desc.get('mediaType')
        require(value.get('schemaVersion')==2,'invalid original OCI manifest')
        if kind in oci.INDEX_TYPES:
            children=value.get('manifests');require(isinstance(children,list)and children,'complete original index required')
            for row in children:walk(row,depth+1)
        elif kind in oci.IMAGE_TYPES:
            blob(value.get('config'));layers=value.get('layers');require(isinstance(layers,list),'original image layers required')
            for layer in layers:blob(layer)
        elif kind==oci.ARTIFACT_TYPE:
            for item in value.get('blobs',[]):blob(item)
        else:raise ValueError('unsupported original OCI media type')
        if 'subject'in value:walk(value['subject'],depth+1)
        active.remove(digest);visited.add(digest)
    selected=[]
    for role,image in sorted(images.items()):
        reference,digest=image.rsplit('@',1)
        matches=[row for row in rows if row.get('digest')==digest and
            (row.get('annotations',{}).get('io.containerd.image.name')or row.get('annotations',{}).get('org.opencontainers.image.ref.name','')).split('@')[0]==reference]
        require(len(matches)==1,'exact original primary OCI root missing or ambiguous')
        selected.append(copy.deepcopy(matches[0]));walk(matches[0])
    (destination/'blobs/sha256').mkdir(parents=True)
    for digest,path in used.items():shutil.copyfile(path,destination/'blobs/sha256'/digest[7:])
    root['manifests']=selected;(destination/'index.json').write_bytes(canonical(root))
    (destination/'oci-layout').write_bytes(canonical({'imageLayoutVersion':'1.0.0'}))
    oci.verify_layout(destination,images,architectures)


def inventory(directory):
    result={};total=0
    for path in sorted(Path(directory).rglob('*')):
        require(not path.is_symlink(),'payload links rejected')
        if path.is_dir():continue
        path=regular(path);size=path.stat().st_size;total+=size
        require(total<=MAX_PAYLOAD and len(result)<100000,'publisher payload exceeds bounds')
        name=path.relative_to(directory).as_posix()
        require(name in('images/index.json','images/oci-layout')or re.fullmatch('images/blobs/sha256/[a-f0-9]{64}',name),
                'platform payload may contain only the original OCI closure')
        result[name]={'sha256':file_sha(path),'size':size}
    require(result,'empty platform payload rejected');return result


def prepare(encoded,result_ap,trust_ap,key_id,platform_range,work,caller,*,architectures='amd64,arm64',environment=None,reader=None,fetch_producer=None,source_root=SOURCE_ROOT):
    env=dict(os.environ)if environment is None else environment
    bundle_arches=selected_architectures(architectures)
    trust_ref=wire.decode_ref(trust_ap);work=Path(work).absolute()
    require(not work.exists()and not any(p.is_symlink()for p in(work,*work.parents)),'new independent preparation directory required')
    require(isinstance(platform_range,str)and platform_range.strip()==platform_range and 0<len(platform_range)<=256
            and all(ord(x)>=32 for x in platform_range),'explicit platform compatibility range required')
    # Missing trust/caller configuration fails before creating a work directory.
    require(c.digest(env.get('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'))and env.get('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS'),
            'independent public trust and signing workflow configuration required')
    work.mkdir(mode=0o700,parents=True)
    try:
        reader=MetadataReader(reader or offline_inputs.Resolver(work/'metadata',env),source_root)
        _,trust_raw=metadata(reader,trust_ref);authority(env,caller,key_id,trust_raw,trust_ref)
        reference=producer.decode(encoded);proof=(fetch_producer or producer.fetch_reference)(encoded,reference.get('version'),work/'original-producer',producer_only=True,resolver=reader)
        require(sha((work/'original-producer/release-provenance.json').read_bytes())==reference.get('file_sha256'),'original producer raw file differs')
        images,arches,components=component_inputs(proof)
        components=declared_components(components,bundle_arches)
        require(proof['source_origins']['rainbond']['commit']==env['GITHUB_SHA'],'signing source differs from the reviewed candidate')
        result_ref=wire.decode_ref(result_ap);bundle=bundle_module()
        import online,inventory as cnb_inventory,buildkit_proof
        validator=lambda value:online.verify(value,cnb_inventory,buildkit_proof)
        bundle.accepted(result_ref,proof['tag'],proof['cnb_manifest_sha256'],proof['lock_sha256'],reader,validator)
        result,_=metadata(reader,result_ref);descriptor,_=metadata(reader,result['offline_descriptor'])
        expected=proof['producer'];identity=lambda row:{k:v for k,v in row.items()if k!='jobs'}
        require(result.get('original_platform_provenance')==reference['offline_inputs']['platform']['provenance']
                and identity(result.get('original_platform_producer',{}))==expected
                and identity(descriptor.get('original_platform_producer',{}))==expected
                and descriptor.get('platform_provenance_sha256')==reference['file_sha256']
                and descriptor.get('release')==descriptor.get('platform_tag')==proof['tag']
                and descriptor.get('original_online_manifest_sha256')==proof['cnb_manifest_sha256']
                and descriptor.get('original_lock_sha256')==proof['lock_sha256'],'completed delivery differs from the original platform producer')
        rows=descriptor.get('platform_artifacts');require(isinstance(rows,list)and len(rows)==2
            and{r.get('architecture')for r in rows}==set(ARCHES),'both original platform archive associations required')
        selected=rows[0];size=selected.get('bytes',selected.get('size'))
        require(type(size)is int and 0<size<=MAX_ARCHIVE and c.digest(selected.get('sha256'))
                and all(r.get('url')==selected.get('url')and r.get('sha256')==selected['sha256']
                        and r.get('bytes',r.get('size'))==size for r in rows),'both architectures must use one original complete archive')
        c.https(selected['url']);require(shutil.disk_usage(work).free>=2*size+1024**3,'insufficient original OCI and publisher workspace')
        row={'url':selected['url'],'sha256':selected['sha256'],'size':size};archive=work/'original-platform.tar.zst'
        bundle.download_package(row,archive);bundle.verified_package(archive,row)
        original=extract_oci(archive,work/'original-layout');payload=work/'payload';payload.mkdir(mode=0o700)
        project_oci(original,payload/'images',images,arches)
        files=inventory(payload)
        require(sum(row['size']for row in files.values())+2*MAX_META+(len(files)+3)*1024<=MAX_ARCHIVE,
                'signed platform archive would exceed the consumer upload bound')
        manifest={'schema_version':1,'protocol':1,'kind':'platform','version':proof['tag'],'platform_range':platform_range,
                  'key_id':key_id,'architectures':bundle_arches,'components':components,'required_components':sorted(components),'images_path':'images','files':{}}
        source={'schema_version':1,'kind':'rainbond-signed-offline-source','bundle_kind':'platform','release':proof['tag'],
                'key_id':key_id,'platform_range':platform_range,'online_manifest_sha256':proof['cnb_manifest_sha256'],
                'lock_sha256':proof['lock_sha256'],'normal_producer_ref':reference,'platform_provenance_sha256':reference['file_sha256'],
                'continuation_result_ref':result_ref,'continuation_result_sha256':result_ref['sha256'],'original_platform_archive':row,
                'components':components,'bundle_architectures':bundle_arches,'images':images,'image_architectures':arches,'payload_inventory_sha256':sha(canonical(files)),
                'public_trust_ref':trust_ref,'public_trust_sha256':trust_ref['sha256'],'caller_workflow_path':caller,
                'public_downloads_verified':False,'signed':False,'platform_deployed':False}
        (work/'public-trust.json').write_bytes(trust_raw);write_new(work/'bundle-config.json',manifest);write_new(work/'source-receipt.json',source)
        shutil.rmtree(original);archive.unlink()
        return source
    except BaseException:
        shutil.rmtree(work);raise


def prepared(work,environment):
    work=Path(work).absolute();source=read_json(work/'source-receipt.json');manifest=read_json(work/'bundle-config.json')
    authority(environment,source['caller_workflow_path'],source['key_id'],regular(work/'public-trust.json',MAX_META).read_bytes(),source['public_trust_ref'])
    require(source.get('schema_version')==1 and source.get('kind')=='rainbond-signed-offline-source'
            and source.get('bundle_kind')=='platform'and source.get('platform_deployed')is False
            and source.get('signed')is False,'original platform source receipt required')
    proof_path=regular(work/'original-producer/release-provenance.json',MAX_META)
    proof=json.loads(proof_path.read_bytes());images,arches,components=component_inputs(proof)
    require(isinstance(source.get('bundle_architectures'),list)and all(isinstance(a,str)for a in source['bundle_architectures']),
            'original bundle architecture selection required')
    bundle_arches=selected_architectures(','.join(source['bundle_architectures']))
    components=declared_components(components,bundle_arches)
    require(file_sha(proof_path)==source['platform_provenance_sha256']and proof['source_origins']['rainbond']['commit']==environment['GITHUB_SHA']
            and source['normal_producer_ref']['file_sha256']==source['platform_provenance_sha256']
            and source['release']==proof['tag']and source['online_manifest_sha256']==proof['cnb_manifest_sha256']
            and source['lock_sha256']==proof['lock_sha256']and source['components']==components
            and source['images']==images and source['image_architectures']==arches
            and source['public_trust_sha256']==environment['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'],'prepared platform source changed')
    expected={'schema_version':1,'protocol':1,'kind':'platform','version':source['release'],'platform_range':source['platform_range'],
              'key_id':source['key_id'],'architectures':bundle_arches,'components':components,'required_components':sorted(components),'images_path':'images','files':{}}
    require(manifest==expected,'prepared platform manifest changed')
    return work,source,manifest


def archive_contents(path):
    path=regular(path,MAX_ARCHIVE);members={};manifest_raw=signature=None;total=0
    with tarfile.open(path,'r|')as archive:
        for member in archive:
            c.relative(member.name);require(member.isfile()and member.sparse is None and member.name not in members
                and len(members)<100002,'unsafe signed archive member')
            total+=member.size;require(0<=member.size<=MAX_PAYLOAD and total<=MAX_PAYLOAD+2*MAX_META,'signed payload exceeds bound')
            body=archive.extractfile(member);h=__import__('hashlib').sha256();count=0;small=[]
            if member.name in('bundle.json','bundle.sig'):require(member.size<=MAX_META,'signed metadata exceeds bound')
            for part in iter(lambda:body.read(1024**2),b''):
                count+=len(part);h.update(part)
                if member.name in('bundle.json','bundle.sig'):small.append(part)
            require(count==member.size,'signed archive member is truncated')
            members[member.name]={'sha256':h.hexdigest(),'size':count}
            if member.name=='bundle.json':manifest_raw=b''.join(small)
            elif member.name=='bundle.sig':signature=b''.join(small)
    require(manifest_raw and signature and len(base64.b64decode(signature.strip(),validate=True))==64,'original signed manifest/signature absent')
    manifest=json.loads(manifest_raw);members.pop('bundle.json');members.pop('bundle.sig')
    require(manifest.get('files')==members,'signed archive does not match its original inventory')
    return manifest,sha(manifest_raw),len(members)


def check_archive(work,source,manifest,published):
    path=work/'archive.tar';actual,bundle_sha,count=archive_contents(path)
    require(isinstance(published,dict)and set(published)=={'sha256','size','files'}and published['sha256']==file_sha(path)
            and type(published['size'])is int and published['size']==path.stat().st_size
            and type(published['files'])is int and published['files']==count,'actual Go publisher result differs from raw archive')
    require({k:v for k,v in actual.items()if k!='files'}=={k:v for k,v in manifest.items()if k!='files'}
            and sha(canonical(actual['files']))==source['payload_inventory_sha256'],'signed platform differs from prepared source')
    return {'file':path.name,**published,'bundle_manifest_sha256':bundle_sha}


def check_verification(value,source,manifest,archive):
    expected={'schema_version':1,'kind':'rainbond-platform-package-verification','verified':True,
              'archive_sha256':archive['sha256'],'archive_size':archive['size'],'files':archive['files'],
              'bundle_manifest_sha256':archive['bundle_manifest_sha256'],'public_trust_sha256':source['public_trust_sha256'],
              **{key:manifest[key]for key in('version','key_id','platform_range','architectures','components')}}
    require(isinstance(value,dict)and value==expected and value.get('verified')is True
            and all(type(value.get(key))is int for key in('schema_version','archive_size','files')),
            'external public-trust verifier summary differs from the actual archive or prepared source')


def pack(work,publisher,key_file,verifier,*,environment=None,runner=subprocess.run):
    env=dict(os.environ)if environment is None else environment;work,source,manifest=prepared(work,env)
    require(not(work/'publisher-result.json').exists()and not(work/'archive.tar').exists(),'refusing an existing signing result')
    publisher=regular(publisher);verifier=regular(verifier);key_file=regular(key_file,8192)
    require(os.access(publisher,os.X_OK)and os.access(verifier,os.X_OK)and key_file.stat().st_mode&0o077==0
            and work/'payload'not in key_file.parents and key_file!=work/'payload','existing owner-only publisher key must stay outside payload')
    oci.verify_layout(work/'payload/images',source['images'],source['image_architectures'])
    files=inventory(work/'payload');payload_bytes=sum(row['size']for row in files.values())
    require(sha(canonical(files))==source['payload_inventory_sha256'],'payload changed before signing')
    archive_bound=payload_bytes+2*MAX_META+(len(files)+3)*1024
    require(archive_bound<=MAX_ARCHIVE and shutil.disk_usage(work).free>=archive_bound+payload_bytes+2*MAX_META+1024**3,
            'insufficient bounded archive and Go verification workspace')
    safe={k:env[k]for k in('PATH','HOME','LANG','LC_ALL','TMPDIR')if k in env}
    done=runner([str(publisher),'-source',str(work/'payload'),'-manifest',str(work/'bundle-config.json'),
                 '-key',str(key_file),'-output',str(work/'archive.tar')],env=safe,capture_output=True,timeout=10800)
    require(done.returncode==0 and isinstance(done.stdout,bytes)and len(done.stdout)<=65536,'existing Go publisher failed; raw signing diagnostics withheld')
    published=json.loads(done.stdout);archive=check_archive(work,source,manifest,published)
    verified=runner([str(verifier),'-archive',str(work/'archive.tar'),'-public-trust',str(work/'public-trust.json'),
                     '-public-trust-sha256',env['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'],
                     '-manifest',str(work/'bundle-config.json')],env=safe,capture_output=True,timeout=10800)
    require(verified.returncode==0 and isinstance(verified.stdout,bytes)and len(verified.stdout)<=65536,
            'external public-trust signature/content verification failed; no successful result recorded')
    check_verification(json.loads(verified.stdout),source,manifest,archive)
    require(check_archive(work,source,manifest,published)==archive,'archive changed during external public-trust inspection')
    # Neither the publisher's own derived key nor a well-formed signature is
    # sufficient. Only independent external-trust verification reaches this bit.
    source['public_downloads_verified']=True
    (work/'source-receipt.json').write_bytes(canonical(source))
    with(work/'publisher-result.json').open('xb')as output:output.write(done.stdout)
    with(work/'verification-result.json').open('xb')as output:output.write(verified.stdout)
    write_new(work/'pack-result.json',{'archive':archive,'source_receipt_sha256':file_sha(work/'source-receipt.json'),
                                     'publisher_result_sha256':file_sha(work/'publisher-result.json'),'publisher_sha256':file_sha(publisher),
                                     'verification_result_sha256':file_sha(work/'verification-result.json'),'verifier_sha256':file_sha(verifier)})
    return archive


def verified_archive(work,source,manifest,packed,published):
    require(source.get('public_downloads_verified')is True and file_sha(work/'source-receipt.json')==packed['source_receipt_sha256']
            and file_sha(work/'publisher-result.json')==packed['publisher_result_sha256']
            and file_sha(work/'verification-result.json')==packed['verification_result_sha256'],
            'actual publisher and external public-trust verification results are required')
    archive=check_archive(work,source,manifest,published)
    require(archive==packed['archive'],'archive changed after external trust inspection')
    check_verification(read_json(work/'verification-result.json'),source,manifest,archive)
    return archive


def current_job(environment,caller,job_name,reader):
    identity={'repository':REPO,'run_id':int(environment.get('GITHUB_RUN_ID','0')),'attempt':int(environment.get('GITHUB_RUN_ATTEMPT','0')),
              'source_sha':environment['GITHUB_SHA'],'workflow_path':caller};c.validate_identity(identity)
    records=reader.records(identity);run=records['run']
    require(run.get('id')==identity['run_id']and run.get('run_attempt')==identity['attempt']and run.get('head_sha')==identity['source_sha']
            and run.get('repository',{}).get('full_name')==REPO and run.get('path')==caller and run.get('head_branch')=='main'
            and run.get('event')=='workflow_dispatch'and run.get('status')=='in_progress'and run.get('conclusion')is None,'actual current signing run differs')
    jobs=[row for row in records['jobs']if row.get('name')==job_name]
    require(len(jobs)==1,'one actual signing job name required');job=jobs[0]
    require(c.positive(job.get('id'))and job.get('run_id')==identity['run_id']and job.get('run_attempt')==identity['attempt']
            and job.get('head_sha')==identity['source_sha']
            and job.get('status')=='in_progress'and job.get('conclusion')is None and environment.get('RUNNER_NAME')
            and job.get('runner_name')==environment['RUNNER_NAME'],'actual signing job/attempt/runner differs')
    return identity,job['id']


def finalize(work,job_name,*,environment=None,reader=None):
    env=dict(os.environ)if environment is None else environment;work,source,manifest=prepared(work,env)
    packed=read_json(work/'pack-result.json');published=read_json(work/'publisher-result.json')
    archive=verified_archive(work,source,manifest,packed,published)
    reader=reader or offline_inputs.Resolver(work/'job-metadata',env)
    identity,job_id=current_job(env,source['caller_workflow_path'],job_name,reader)
    receipt={'schema_version':1,'kind':'rainbond-signed-offline-bundle-receipt','bundle_kind':'platform','version':source['release'],
             'key_id':source['key_id'],'archive':archive,'source_receipt_sha256':packed['source_receipt_sha256'],
             'source':{key:source[key]for key in('release','online_manifest_sha256','lock_sha256','platform_provenance_sha256','continuation_result_sha256')},
             'producer':identity,'job_id':job_id,'job_name':job_name,'publisher_workflow_path':identity['workflow_path'],
             'producer_final_success_verified':False,'signed':True,'signature_verified':True,'public_downloads_verified':True,'platform_deployed':False}
    write_new(work/'archive-receipt.json',receipt);return receipt


def artifact_refs(work,artifact_id,artifact_name,*,environment=None,reader=None):
    env=dict(os.environ)if environment is None else environment;work,source,manifest=prepared(work,env)
    receipt=read_json(work/'archive-receipt.json');reader=reader or offline_inputs.Resolver(work/'upload-metadata',env)
    identity,job_id=current_job(env,source['caller_workflow_path'],receipt['job_name'],reader)
    archive=verified_archive(work,source,manifest,read_json(work/'pack-result.json'),read_json(work/'publisher-result.json'))
    require(receipt['producer']==identity and receipt['job_id']==job_id and receipt['archive']==archive
            and receipt['source_receipt_sha256']==file_sha(work/'source-receipt.json'),'finalized source/archive/job changed')
    artifact_id=int(artifact_id);require(artifact_id>0 and isinstance(artifact_name,str)and artifact_name,'actual upload ID and name required')
    item=reader.api('/repos/'+REPO+'/actions/artifacts/'+str(artifact_id))
    require(item.get('id')==artifact_id and item.get('name')==artifact_name and item.get('expired')is False
            and item.get('workflow_run',{}).get('id')==identity['run_id']and item['workflow_run'].get('head_sha')==identity['source_sha']
            and re.fullmatch('sha256:[a-f0-9]{64}',item.get('digest','')),'actual uploaded artifact identity differs')
    def ref(name,limit):
        path=regular(work/name,limit)
        value={'kind':'github_artifact','repository':REPO,'run_id':identity['run_id'],'attempt':identity['attempt'],
               'artifact_id':artifact_id,'name':artifact_name,'file':name,'sha256':file_sha(path),'size':path.stat().st_size}
        c.validate_ref(value,max_bytes=limit);return value
    result={'archive_ref':ref('archive.tar',MAX_ARCHIVE),'producer':identity,'job_id':job_id,
            'source_receipt_ref':ref('source-receipt.json',MAX_META),'archive_receipt_ref':ref('archive-receipt.json',MAX_META)}
    write_new(work/'platform-input.json',result);return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);commands=parser.add_subparsers(dest='command',required=True)
    prepare_parser=commands.add_parser('prepare')
    for field in('producer-ref-ap','offline-set-ref-ap','public-trust-ref-ap','key-id','platform-range','caller-workflow-path','work-dir'):
        prepare_parser.add_argument('--'+field,required=True)
    prepare_parser.add_argument('--architectures',choices=('amd64,arm64','amd64','arm64'),default='amd64,arm64',metavar='ARCHES',
        help='Declared support: amd64,arm64 (default), amd64 or arm64; original full OCI graph is preserved')
    pack_parser=commands.add_parser('pack')
    for field in('work-dir','publisher','key-file','verifier'):pack_parser.add_argument('--'+field,required=True)
    final_parser=commands.add_parser('finalize')
    for field in('work-dir','job-name'):final_parser.add_argument('--'+field,required=True)
    ref_parser=commands.add_parser('artifact-ref')
    for field in('work-dir','artifact-id','artifact-name'):ref_parser.add_argument('--'+field,required=True)
    args=parser.parse_args(argv)
    if args.command=='prepare':
        value=prepare(args.producer_ref_ap,args.offline_set_ref_ap,args.public_trust_ref_ap,args.key_id,args.platform_range,args.work_dir,args.caller_workflow_path,
                      architectures=args.architectures)
        print(json.dumps({'stage':'platform_source_prepared','signed':False,'platform_deployed':False}))
    elif args.command=='pack':print(json.dumps(pack(args.work_dir,args.publisher,args.key_file,args.verifier),sort_keys=True))
    elif args.command=='finalize':
        finalize(args.work_dir,args.job_name);print(json.dumps({'stage':'actual_platform_signer_bound','platform_deployed':False}))
    else:
        value=artifact_refs(args.work_dir,args.artifact_id,args.artifact_name)
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'],'a')as output:
                for name,key in(('bundle_ref','archive_ref'),('source_receipt_ref','source_receipt_ref'),('archive_receipt_ref','archive_receipt_ref')):
                    output.write(name+'='+wire.encode_ref(value[key])+'\n')
                output.write('platform_input_ap='+wire.encode_bytes(canonical(value))+'\n')
        print(json.dumps(value,sort_keys=True))


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError,tarfile.TarError,subprocess.SubprocessError)as error:
        raise SystemExit('platform package producer rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

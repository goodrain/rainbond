#!/usr/bin/env python3
"""Verified public OCI CAS and final offline archive; no network, image execution or credentials."""
import argparse
import oci_archive
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import tempfile

ROLES={'builder','run','php_builder','php_run','buildkit'}
ARCHES={'amd64','arm64'}
INDEX={'application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE={'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'}
ARTIFACT='application/vnd.oci.artifact.manifest.v1+json'
DIGEST=re.compile(r'sha256:[0-9a-f]{64}\Z')
PIN=re.compile(r'[^@\s]+:[A-Za-z0-9_.-]+@sha256:[0-9a-f]{64}\Z')
HELPER_SHA='e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6'
MAX_METADATA=16*1024*1024
MAX_BYTES=32*1024**3
MAX_NODES=50000


def require(ok,message):
    if not ok:raise ValueError(message)

def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def sha(path):
    checksum=hashlib.sha256()
    with regular(path).open('rb')as stream:
        while True:
            chunk=stream.read(1024*1024)
            if not chunk:break
            checksum.update(chunk)
    return checksum.hexdigest()

def unlinked(path):
    path=Path(path).absolute()
    require(not any(p.is_symlink()for p in(path,*path.parents)),'OCI paths must not contain symbolic links')
    return path

def regular(path):
    path=unlinked(path);require(stat.S_ISREG(path.stat().st_mode),'regular public OCI file required');return path

def json_file(path):
    path=regular(path);require(path.stat().st_size<=MAX_METADATA,'bounded OCI metadata required');value=json.loads(path.read_bytes());require(isinstance(value,dict),'OCI metadata object required');return value

def digest_path(root,digest):
    require(isinstance(digest,str)and DIGEST.fullmatch(digest),'exact SHA256 digest required')
    return unlinked(Path(root)/'blobs/sha256'/digest[7:])

def check_blob(path,digest,size):
    path=regular(path);require(type(size)is int and size>=0 and path.stat().st_size==size and sha(path)==digest[7:],'OCI blob SHA256 or size differs');return path

def inventory(images,architectures):
    require(isinstance(images,dict)and isinstance(architectures,dict)and set(images)==set(architectures)==ROLES,'exact five public CNB roles required')
    require(all(isinstance(ref,str)and PIN.fullmatch(ref)for ref in images.values()),'full tagged digest pins required')
    require(len({ref.split('@',1)[0]for ref in images.values()})==5,'unique complete import names required')
    for role in ROLES:
        require(architectures[role]==(['amd64']if role=='php_builder'else['amd64','arm64']),'actual role architecture scope differs')

def graph(index,images,architectures,read_blob):
    inventory(images,architectures)
    require(index.get('schemaVersion')==2 and isinstance(index.get('manifests'),list)and len(index['manifests'])==5,'exact five-root OCI index required')
    required={};metadata=set();visited=set();documents={};platform_cache={}
    def descriptor(value):
        require(isinstance(value,dict)and DIGEST.fullmatch(str(value.get('digest','')))and type(value.get('size'))is int and value['size']>=0,'valid immutable OCI descriptor required')
        name=value['digest'];size=value['size'];require(name not in required or required[name]==size,'conflicting OCI descriptor sizes')
        required[name]=size;require(len(required)<=MAX_NODES and sum(required.values())<=MAX_BYTES,'bounded complete OCI graph required');return name
    def document(value):
        name=descriptor(value);metadata.add(name)
        if name not in documents:
            path=read_blob(name,required[name]);require(path.stat().st_size<=MAX_METADATA,'OCI metadata exceeds its bound');documents[name]=json_file(path)
        return documents[name]
    def visit(value,depth=0):
        require(depth<=64,'OCI graph depth exceeded');name=descriptor(value)
        if name in visited:return
        visited.add(name);body=document(value);kind=value.get('mediaType')
        require(body.get('schemaVersion')==2 and body.get('mediaType',kind)==kind,'OCI manifest type or schema differs')
        if kind in INDEX:
            require(isinstance(body.get('manifests'),list)and body['manifests'],'complete native index required')
            for child in body['manifests']:visit(child,depth+1)
        elif kind in IMAGE:
            config=body.get('config');document(config)
            require(isinstance(body.get('layers'),list),'complete image layer list required')
            for layer in body['layers']:descriptor(layer)
        elif kind==ARTIFACT:
            require(isinstance(body.get('blobs'),list),'complete attestation/artifact blobs required')
            for entry in body['blobs']:descriptor(entry)
        else:raise ValueError('unknown original OCI media type')
        if 'subject'in body:visit(body['subject'],depth+1)
    def platforms(value,depth=0):
        require(depth<=64,'platform graph depth exceeded');name=descriptor(value)
        if name in platform_cache:return platform_cache[name]
        body=document(value);kind=value.get('mediaType');found=set()
        if kind in INDEX:
            for child in body['manifests']:found.update(platforms(child,depth+1))
        elif kind in IMAGE:
            config=document(body['config']);actual=(config.get('os'),config.get('architecture'));claim=value.get('platform')
            require(claim is None or isinstance(claim,dict)and(claim.get('os'),claim.get('architecture'))==actual,'declared platform differs from actual config')
            if actual[0]=='linux'and actual[1]in ARCHES:found.add(actual[1])
        platform_cache[name]=found;return found
    remaining={}
    for role in sorted(images):remaining.setdefault(images[role].split('@',1)[1],[]).append(role)
    for row in index['manifests']:
        matching=remaining.get(row.get('digest'),[]);require(matching,'wrong or duplicated role root');role=matching.pop(0);visit(row)
        require(platforms(row)==set(architectures[role]),'actual config architecture inventory differs')
    require(not any(remaining.values()),'missing role root')
    return {'required':dict(sorted(required.items())),'metadata':sorted(metadata)}

def cache_blob(cache,digest,size):
    path=digest_path(cache,digest)
    if not path.exists():return None
    return check_blob(path,digest,size)

def plan(metadata_layout,images,architectures,cache):
    layout=unlinked(metadata_layout);require(layout.is_dir(),'public metadata layout required')
    for path in layout.rglob('*'):
        unlinked(path);name=path.relative_to(layout).as_posix()
        require(name in('blobs','blobs/sha256')if path.is_dir()else name in('index.json','oci-layout')or re.fullmatch(r'blobs/sha256/[0-9a-f]{64}',name),'extra public OCI metadata path')
    require(json_file(layout/'oci-layout')=={'imageLayoutVersion':'1.0.0'},'standard OCI layout required')
    def read_blob(digest,size):
        path=digest_path(layout,digest)
        if path.exists():return check_blob(path,digest,size)
        found=cache_blob(cache,digest,size);require(found is not None,'required manifest/config metadata is missing');return found
    result=graph(json_file(layout/'index.json'),images,architectures,read_blob)
    missing={};available={}
    for digest,size in result['required'].items():
        path=digest_path(layout,digest)
        if path.exists():check_blob(path,digest,size);available[digest]='metadata'
        else:
            found=cache_blob(cache,digest,size)
            if found is None:missing[digest]=size
            else:available[digest]='cache'
    return {'schema_version':1,'complete':not missing,'required':result['required'],'missing':missing,'available':available,'images':copy.deepcopy(images),'image_architectures':copy.deepcopy(architectures)}

def import_archive(archive,expected_sha256,expected_bytes,cache,source_manifest,*,reserve_bytes=1024**3):
    require(type(reserve_bytes)is int and reserve_bytes>=1024**3,'seed import reserve must be at least one GiB')
    archive=regular(archive);require(re.fullmatch('[0-9a-f]{64}',expected_sha256)and type(expected_bytes)is int and expected_bytes>0 and archive.stat().st_size==expected_bytes and sha(archive)==expected_sha256,'whole seed archive SHA256/size must be verified before import')
    inventory(source_manifest['images'],source_manifest['image_architectures'])
    cache=unlinked(cache);unlinked(cache/'blobs/sha256')
    if cache.exists():require(cache.is_dir()and stat.S_IMODE(cache.stat().st_mode)&0o077==0,'private cache root mode0700 required')
    else:cache.mkdir(mode=0o700)
    (cache/'blobs/sha256').mkdir(parents=True,exist_ok=True)
    seen=set();blob_sizes={};control={};total=0;imported=0;reused=0
    with tarfile.open(archive,'r|gz')as stream:
        for member in stream:
            name=member.name[2:]if member.name.startswith('./')else member.name
            name=name.rstrip('/')if member.isdir()else name
            require(name and not name.startswith('/')and'\\'not in name and str(PurePosixPath(name))==name and'..'not in PurePosixPath(name).parts and name not in seen,'noncanonical or duplicate seed tar path');seen.add(name)
            if member.isdir():require(name in('blobs','blobs/sha256'),'extra seed directory');continue
            require(member.isreg()and not member.issym()and not member.islnk()and member.size>=0,'seed tar must be link-free regular OCI data')
            reader=stream.extractfile(member);require(reader is not None,'missing seed bytes')
            if name in('index.json','oci-layout'):
                require(member.size<=MAX_METADATA,'bounded seed metadata required');body=reader.read(MAX_METADATA+1);require(len(body)==member.size,'truncated seed metadata');control[name]=body;continue
            require(re.fullmatch(r'blobs/sha256/[0-9a-f]{64}',name),'extra seed tar member')
            digest='sha256:'+name.rsplit('/',1)[1];total+=member.size;require(total<=MAX_BYTES and len(blob_sizes)<MAX_NODES,'seed archive bounds exceeded')
            target=digest_path(cache,digest);old=cache_blob(cache,digest,member.size);checksum=hashlib.sha256();count=0
            with tempfile.NamedTemporaryFile(dir=cache/'blobs/sha256',prefix='.public-import-',delete=False)as temporary:
                temporary_path=Path(temporary.name)
                try:
                    while True:
                        chunk=reader.read(1024*1024)
                        if not chunk:break
                        checksum.update(chunk);count+=len(chunk)
                        if old is None:
                            require(shutil.disk_usage(cache).free>=len(chunk)+reserve_bytes,'seed import reserve would be exhausted');temporary.write(chunk)
                    require(count==member.size and checksum.hexdigest()==digest[7:],'seed blob bytes differ from SHA256 descriptor')
                    temporary.flush();os.fsync(temporary.fileno())
                    if old is None:
                        try:os.link(temporary_path,target)
                        except FileExistsError:check_blob(target,digest,member.size)
                        imported+=1
                    else:reused+=1
                finally:temporary_path.unlink(missing_ok=True)
            blob_sizes[digest]=member.size
    require(set(control)=={'index.json','oci-layout'}and json.loads(control['oci-layout'])=={'imageLayoutVersion':'1.0.0'},'complete seed OCI control files required')
    def cached(digest,size):
        require(digest in blob_sizes and blob_sizes[digest]==size,'seed graph references absent blob');return check_blob(digest_path(cache,digest),digest,size)
    actual=graph(json.loads(control['index.json']),source_manifest['images'],source_manifest['image_architectures'],cached)
    require(actual['required']==blob_sizes,'seed archive has missing or unreferenced extra blobs')
    return {'schema_version':1,'complete':True,'source_archive_sha256':expected_sha256,'source_archive_bytes':expected_bytes,'required':actual['required'],'imported_blobs':imported,'reused_blobs':reused,'public_blob_bytes':total}

def assemble(metadata_layout,images,architectures,cache,work_dir,output,archive_helper=None):
    require(archive_helper is None or sha(archive_helper)==sha(oci_archive.__file__),'fingerprinted normal OCI verifier/archiver required')
    result=plan(metadata_layout,images,architectures,cache);require(result['complete'],'new OCI layout still has missing blobs')
    work=unlinked(work_dir);output=unlinked(output);require(not work.exists()and not output.exists()and output.name.endswith('.tar.gz'),'fresh private server output paths required')
    expected=sum(result['required'].values());require(shutil.disk_usage(work.parent).free>=2*expected+64*1024*1024,'insufficient free disk for bounded final OCI assembly')
    work.mkdir(mode=0o700);layout=work/'layout';(layout/'blobs/sha256').mkdir(parents=True)
    try:
        for digest,size in result['required'].items():
            origin=metadata_layout if result['available'][digest]=='metadata'else cache
            source=check_blob(digest_path(origin,digest),digest,size);destination=digest_path(layout,digest);shutil.copyfile(source,destination)
        for name in('index.json','oci-layout'):shutil.copyfile(regular(Path(metadata_layout)/name),layout/name)
        module=oci_archive
        media,blobs=module.verify_layout(layout,images,architectures)
        require(set(blobs)==set(result['required']),'final closure differs from the exact transfer plan')
        partial=work/'final.part';module.write_archive(layout,partial,blobs)
        os.link(partial,output);partial.unlink()
        output.chmod(0o400)
        return {'schema_version':1,'complete':True,'images':copy.deepcopy(images),'image_architectures':copy.deepcopy(architectures),'media_types':media,'sha256':sha(output),'bytes':output.stat().st_size,'required_blob_count':len(blobs),'required_blob_bytes':expected,'archive_helper_sha256':sha(oci_archive.__file__),'image_execution':False,'uploaded':False}
    finally:shutil.rmtree(work)

def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    p=sub.add_parser('import')
    for name in('archive','expected-sha256','expected-bytes','cache','manifest'):p.add_argument('--'+name,required=True)
    for command in('plan','assemble'):
        p=sub.add_parser(command)
        for name in('metadata-layout','manifest','cache'):p.add_argument('--'+name,required=True)
        if command=='assemble':
            for name in('work-dir','output','archive-helper'):p.add_argument('--'+name,required=True)
    args=vars(parser.parse_args());command=args.pop('command');manifest=json_file(args.pop('manifest'))
    if command=='import':args['expected_bytes']=int(args['expected_bytes']);args['source_manifest']=manifest;value=import_archive(**args)
    else:
        args.update(images=manifest['images'],architectures=manifest['image_architectures']);value=(plan if command=='plan'else assemble)(**args)
    print(json.dumps(value,sort_keys=True))

if __name__=='__main__':main()

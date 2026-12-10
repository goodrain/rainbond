#!/usr/bin/env python3
"""Preserve all five fixed CNB image manifests and their complete OCI blob closure."""
import argparse
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

ROLES=('builder','run','php_builder','php_run','buildkit')
ARCHES=('amd64','arm64')
DIGEST=re.compile(r'sha256:[a-f0-9]{64}')
IMAGE=re.compile(r'[^@\s]+:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}')
INDEX_TYPES={'application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE_TYPES={'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'}
ARTIFACT_TYPE='application/vnd.oci.artifact.manifest.v1+json'
LIMIT=16*1024*1024


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()

def sha(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        while body:=stream.read(1024*1024):value.update(body)
    return value.hexdigest()


def real(path,directory=False):
    path=Path(path)
    if any(part.is_symlink() for part in (path,*path.parents)):
        raise ValueError('linked image archive path is forbidden')
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError('image archive input is not the required regular file or directory')
    return path


def metadata(path):
    path=real(path)
    if path.stat().st_size>LIMIT:raise ValueError('image metadata exceeds its bound')
    value=json.loads(path.read_bytes())
    if not isinstance(value,dict):raise ValueError('image metadata must be an object')
    return value


def shared_php_pair(images):
    """Only the complete exact Noble pair can alias the legacy PHP roles."""
    builder = 'builder' in images and 'php_builder' in images and images['builder'] == images['php_builder']
    run = 'run' in images and 'php_run' in images and images['run'] == images['php_run']
    if builder != run:
        raise ValueError('PHP compatibility aliases require the complete same Builder/Run pair')
    return builder


def reference_groups(images):
    """Return physical import names, retaining every logical role for checks."""
    shared_php_pair(images)
    groups = {}
    for role in sorted(images):
        reference = images[role].split('@', 1)[0]
        roles = groups.setdefault(reference, [])
        if roles and images[role] != images[roles[0]]:
            raise ValueError('one image import name cannot select different digests')
        roles.append(role)
    aliases = ({'builder', 'php_builder'}, {'run', 'php_run'})
    for roles in groups.values():
        if len(roles) > 1 and set(roles) not in aliases:
            raise ValueError('only the same PHP Builder/Run pair may share image import names')
    return groups


def validate_image_inventory(images, architectures):
    if (not isinstance(images, dict) or set(images) != set(ROLES)
            or not isinstance(architectures, dict) or set(architectures) != set(ROLES)):
        raise ValueError('the exact five CNB image roles and actual architecture inventory are required')
    for image in images.values():
        if not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise ValueError('every CNB image needs its full tagged SHA256 pin')
    shared = shared_php_pair(images)
    reference_groups(images)
    for role in ROLES:
        expected = architectures['builder'] if role == 'php_builder' and shared else (['amd64'] if role == 'php_builder' else list(ARCHES))
        if architectures[role] != expected:
            raise ValueError('actual CNB architecture inventory differs from the audited five-role scope')


def read_manifest(path):
    path=real(path);manifest=metadata(path)
    validate_image_inventory(manifest.get('images'), manifest.get('image_architectures'))
    return manifest


def verify_layout(layout,images,architectures):
    groups=reference_groups(images)
    layout=real(layout,True);files={};blobs={}
    for path in sorted(layout.rglob('*')):
        if path.is_symlink():raise ValueError('OCI layout links are forbidden')
        name=path.relative_to(layout).as_posix()
        if path.is_dir():
            if name not in ('blobs','blobs/sha256'):raise ValueError('extra OCI layout directory')
            continue
        real(path)
        if name in ('index.json','oci-layout'):files[name]=path
        elif re.fullmatch(r'blobs/sha256/[a-f0-9]{64}',name):
            digest='sha256:'+path.name
            if sha(path)!=path.name:raise ValueError('OCI blob filename differs from its actual SHA256')
            blobs[digest]=(path,path.stat().st_size)
        else:raise ValueError('extra OCI layout path')
    if set(files)!= {'index.json','oci-layout'} or metadata(files['oci-layout'])!={'imageLayoutVersion':'1.0.0'}:
        raise ValueError('the complete standard OCI layout is required')
    root=metadata(files['index.json']);rows=root.get('manifests')
    if root.get('schemaVersion')!=2 or not isinstance(rows,list) or len(rows)!=len(groups):raise ValueError('OCI root must contain exactly the fixed image descriptors')
    used=set();cache={};visited=set()
    def descriptor(value):
        if (not isinstance(value,dict) or not isinstance(value.get('digest'),str) or not DIGEST.fullmatch(value['digest'])
            or type(value.get('size')) is not int or value['size']<0 or value['digest'] not in blobs
            or blobs[value['digest']][1]!=value['size']):raise ValueError('OCI descriptor requires its complete actual SHA256/size blob')
        used.add(value['digest']);return blobs[value['digest']][0]
    def obj(value):
        path=descriptor(value);digest=value['digest']
        if digest not in cache:cache[digest]=metadata(path)
        return cache[digest]
    def closure(value,depth=0):
        if depth>64 or len(visited)>50000:raise ValueError('OCI graph exceeds its bound')
        raw=obj(value);digest=value['digest']
        if digest in visited:return
        visited.add(digest);kind=value.get('mediaType')
        if raw.get('schemaVersion')!=2 or raw.get('mediaType',kind)!=kind:raise ValueError('OCI manifest media type/schema differs from its descriptor')
        if kind in INDEX_TYPES:
            if not isinstance(raw.get('manifests'),list) or not raw['manifests']:raise ValueError('image index must retain all platform descriptors')
            for child in raw['manifests']:closure(child,depth+1)
        elif kind in IMAGE_TYPES:
            descriptor(raw.get('config'))
            if not isinstance(raw.get('layers'),list):raise ValueError('image manifest must retain its layers')
            for layer in raw['layers']:descriptor(layer)
        elif kind==ARTIFACT_TYPE:
            if not isinstance(raw.get('blobs'),list):raise ValueError('artifact manifest must retain every blob')
            for blob in raw['blobs']:descriptor(blob)
        else:raise ValueError('unsupported original OCI graph media type')
        if 'subject' in raw:closure(raw['subject'],depth+1)
    def platforms(value,depth=0):
        if depth>64:raise ValueError('platform graph exceeds its bound')
        raw=obj(value);kind=value['mediaType']
        if kind in INDEX_TYPES:
            found=set()
            for child in raw['manifests']:found.update(platforms(child,depth+1))
            return found
        if kind not in IMAGE_TYPES:return set()
        config=obj(raw['config']);actual=(config.get('os'),config.get('architecture'))
        claimed=value.get('platform')
        if claimed is not None and (not isinstance(claimed,dict) or (claimed.get('os'),claimed.get('architecture'))!=actual):
            raise ValueError('declared OCI platform differs from actual image config')
        return {actual[1]} if actual[0]=='linux' and actual[1] in ARCHES else set()
    remaining={}
    for roles in groups.values():
        remaining.setdefault(images[roles[0]].split('@',1)[1],[]).append(roles)
    media={}
    for row in rows:
        matching=remaining.get(row.get('digest'),[])
        if not matching:raise ValueError('OCI root selected an unrelated or duplicate image')
        roles=matching.pop(0);closure(row)
        actual=platforms(row)
        for role in roles:
            if actual!=set(architectures[role]):raise ValueError('image config architectures differ from the complete inventory')
            media[role]=row['mediaType']
        reference=images[roles[0]].split('@',1)[0]
        row['annotations']={'org.opencontainers.image.ref.name':reference,'io.containerd.image.name':reference}
    if any(remaining.values()) or used!=set(blobs):raise ValueError('OCI layout has missing references or unreferenced extra blobs')
    rows.sort(key=lambda row:row['annotations']['io.containerd.image.name'])
    files['index.json'].write_bytes(canonical(root))
    return media,blobs


class HashedReader:
    def __init__(self,stream):self.stream=stream;self.digest=hashlib.sha256();self.count=0
    def read(self,size=-1):
        data=self.stream.read(size);self.digest.update(data);self.count+=len(data);return data


def write_archive(layout,output,blobs):
    # All descriptors and blobs were verified before the first archive byte. Rehash
    # each consumed blob while writing, then promptly unlink it to free runner disk.
    with output.open('xb') as raw,gzip.GzipFile(filename='',fileobj=raw,mode='wb',mtime=0) as compressed:
        with tarfile.open(fileobj=compressed,mode='w|',format=tarfile.USTAR_FORMAT) as archive:
            for path in sorted(layout.rglob('*')):
                if path.is_dir():continue
                real(path);name=path.relative_to(layout).as_posix();size=path.stat().st_size
                entry=tarfile.TarInfo(name);entry.size=size;entry.mode=0o644;entry.uid=entry.gid=entry.mtime=0;entry.uname=entry.gname=''
                with path.open('rb') as source:
                    stream=HashedReader(source);archive.addfile(entry,stream)
                    if stream.count!=size or source.read(1):raise ValueError('OCI file changed while streaming its archive')
                    if name.startswith('blobs/') and stream.digest.hexdigest()!=path.name:
                        raise ValueError('OCI blob changed after graph verification')
                path.unlink()


def archive(images,architectures,output,*,registry_environment=None):
    if (not isinstance(images,dict) or not images or not isinstance(architectures,dict)
        or set(images)!=set(architectures)):
        raise ValueError('pinned images and their actual architecture inventory are required')
    for name,image in images.items():
        if (not isinstance(name,str) or not name or not isinstance(image,str)
            or not re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}',image)):
            raise ValueError('every image archive input must be digest pinned')
        arches=architectures[name]
        if not isinstance(arches,list) or not arches or len(set(arches))!=len(arches) or not set(arches)<=set(ARCHES):
            raise ValueError('image archive architecture scope is invalid')
    groups=reference_groups(images)
    output=Path(output)
    if not output.name.endswith('.tar.gz') or output.exists() or output.is_symlink():raise ValueError('CNB image output must be a fresh .tar.gz archive')
    real(output.parent,True)
    created=False
    try:
        with tempfile.TemporaryDirectory(prefix='cnb-images-',dir=output.parent) as temporary:
            root=Path(temporary);auth=root/'auth';auth.mkdir(mode=0o700);(auth/'config.json').write_text('{"auths":{}}\n');(auth/'config.json').chmod(0o600)
            credential_keys={'GH_TOKEN','GITHUB_TOKEN','CNB_REGISTRY_USERNAME','CNB_REGISTRY_PASSWORD',
                             'DOCKER_USERNAME','DOCKER_PASSWORD','TOS_ACCESS_KEY','TOS_SECRET_KEY'}
            environment={key:value for key,value in os.environ.items() if key not in credential_keys}
            environment['DOCKER_CONFIG']=str(auth)
            if registry_environment is not None:
                if set(registry_environment)!={'DOCKER_CONFIG'} or not registry_environment['DOCKER_CONFIG']:
                    raise ValueError('archive registry environment must name only its controlled Docker config')
                real(Path(registry_environment['DOCKER_CONFIG']),True)
                real(Path(registry_environment['DOCKER_CONFIG'])/'config.json')
                environment.update(registry_environment)
            layout=root/'oci'
            command=['crane','pull','--format','oci','--annotate-ref']+[images[roles[0]] for roles in groups.values()]+[str(layout)]
            result=subprocess.run(command,env=environment,capture_output=True,text=True,timeout=5400)
            if result.returncode:raise ValueError('anonymous crane OCI pull failed: '+result.stderr[-8000:])
            media,blobs=verify_layout(layout,images,architectures)
            partial=root/'archive.part'
            write_archive(layout,partial,blobs)
            os.link(partial,output)
            created=True
            partial.unlink()
        return {'schema_version':1,'images':copy.deepcopy(images),
                'image_architectures':copy.deepcopy(architectures),'media_types':media,
                'sha256':sha(output),'bytes':output.stat().st_size,'complete':True}
    except BaseException:
        if created and output.is_file() and not output.is_symlink():output.unlink()
        raise


def make(manifest_path,output):
    manifest=read_manifest(manifest_path)
    result=archive(manifest['images'],manifest['image_architectures'],output)
    result['manifest_sha256']=sha(manifest_path)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--manifest',required=True);parser.add_argument('--output',required=True)
    args=parser.parse_args();print(json.dumps(make(args.manifest,args.output),sort_keys=True,indent=2))


if __name__=='__main__':main()

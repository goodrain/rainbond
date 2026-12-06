"""Preserve the exact 19 platform indexes; stream only their CAS closure to zstd.

Metadata callbacks are read-only and fetch manifests/configs only. The controller
holds the common pack lease across transfer, make, upload and owned cleanup.
This module never deletes shared CAS blobs, runs images, publishes, or grants Ready.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time

import platform_test_bundle as legacy

LEGACY_SHA = '487e2f3efd7de2d705e189b4c8bf52298a6a044bb61d0e7b1060a0372ea60d77'
NAME = 'rainbond-platform-images-all.tar.zst'
PREFIX = 'https://buildpack.rainbond.com/cnb/releases/6d76cd1fd77dcac7/packages'

def cnb_item_public(item):
    cnb=_fixed(item);snapshot=cnb['snapshot'];require(re.fullmatch('[a-f0-9]{16}',snapshot))
    require(cnb['dependency_mirror']=='https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/dependencies')
    return 'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages'
INDEX_DOCKER = 'application/vnd.docker.distribution.manifest.list.v2+json'
INDEX_OCI = 'application/vnd.oci.image.index.v1+json'
IMAGE_DOCKER = 'application/vnd.docker.distribution.manifest.v2+json'
IMAGE_OCI = 'application/vnd.oci.image.manifest.v1+json'
ARTIFACT = 'application/vnd.oci.artifact.manifest.v1+json'
INDEX_TYPES = {INDEX_DOCKER, INDEX_OCI}
IMAGE_TYPES = {IMAGE_DOCKER, IMAGE_OCI}
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
LIMIT = 4 * 1024**2
TOTAL_METADATA = 256 * 1024**2
GIB = 1024**3


class CacheError(ValueError):
    def __init__(self, stage=1):
        super().__init__('platform OCI cache rejected (stage=%d)' % stage)


def require(value, stage=1):
    if not value: raise CacheError(stage)


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _path(path):
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts and not any(p.is_symlink() for p in (path, *path.parents)))
    return path


def _file(path):
    path = _path(path); info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022)
    return path


def _directory(path):
    path = _path(path); info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022)
    return path


def file_sha(path):
    value = hashlib.sha256()
    with _file(path).open('rb') as stream:
        for body in iter(lambda: stream.read(1024**2), b''): value.update(body)
    return value.hexdigest()


def _pairs(values):
    result = {}
    for key, value in values:
        require(key not in result); result[key] = value
    return result


def _json(raw,limit=LIMIT):
    require(isinstance(raw, bytes) and len(raw) <= limit)
    value = json.loads(raw, object_pairs_hook=_pairs); require(isinstance(value, dict))
    return value


def _fixed(item):
    require(isinstance(item, dict) and set(item) == {'path', 'sha256'} and isinstance(item['sha256'], str) and re.fullmatch('[0-9a-f]{64}', item['sha256']))
    path = _file(item['path']); require(path.stat().st_size <= 8*1024**2)
    body = path.read_bytes(); require(hashlib.sha256(body).hexdigest() == item['sha256'])
    return _json(body,8*1024**2)


def _expected(published_item, cnb_item):
    require(file_sha(Path(legacy.__file__).absolute()) == LEGACY_SHA)
    published, cnb = _fixed(published_item), _fixed(cnb_item)
    legacy.verify_contract(published, cnb, cnb_item['sha256'])
    require(re.fullmatch('[a-f0-9]{16}',cnb['snapshot']))
    baseline = published.get('baseline_images'); require(isinstance(baseline, dict) and len(baseline) == 11)
    images = {**published['images'], **baseline}; require(len(images) == 19)
    expected = {}; originals = copy.deepcopy(images)
    for name, record in images.items():
        require(isinstance(record, dict) and isinstance(record.get('image'), str) and legacy.IMAGE.fullmatch(record['image'])
                and isinstance(record.get('children'), dict) and set(record['children']) == {'amd64', 'arm64'})
        for child in record['children'].values(): require(isinstance(child, str) and legacy.IMAGE.fullmatch(child))
        reference = record['image'].split('@')[0]; require(reference not in expected)
        expected[reference] = {**copy.deepcopy(record), '_exact_two': name in legacy.FRESH and published.get('kind')!='rainbond-offline-platform-view'}
    return published, originals, expected


def _descriptor(value):
    require(isinstance(value, dict) and isinstance(value.get('digest'), str) and DIGEST.fullmatch(value['digest'])
            and type(value.get('size')) is int and 0 <= value['size'] <= 1024**4
            and isinstance(value.get('mediaType'), str))
    return value


def _derive(expected, read):
    required = {}; metadata = set(); objects = {}; visited = set()
    def record(desc, repo, kind):
        _descriptor(desc); digest = desc['digest']
        row = required.setdefault(digest, {'digest': digest, 'size': desc['size'], 'sources': []})
        require(row['size'] == desc['size'])
        source = {'kind': kind, 'reference': repo + '@' + digest}
        if source not in row['sources']: row['sources'].append(source)
    def obj(desc, repo, kind='manifest'):
        record(desc, repo, kind); body = read(kind, repo, desc['digest'])
        require(len(body) == desc['size'] and hashlib.sha256(body).hexdigest() == desc['digest'].split(':')[1])
        value = _json(body); metadata.add(desc['digest']); objects[desc['digest']] = value
        return value
    def closure(desc, repo, depth=0):
        require(depth <= 64 and len(visited) <= 50000)
        value = obj(desc, repo); kind = desc['mediaType']
        require(value.get('schemaVersion') == 2 and value.get('mediaType', kind) == kind)
        if desc['digest'] in visited: return
        visited.add(desc['digest'])
        if kind in INDEX_TYPES:
            require(isinstance(value.get('manifests'), list) and value['manifests'])
            for child in value['manifests']: closure(child, repo, depth+1)
        elif kind in IMAGE_TYPES:
            require(isinstance(value.get('config'), dict) and isinstance(value.get('layers'), list))
            obj(value['config'], repo, 'config')
            for layer in value['layers']: record(layer, repo, 'blob')
        elif kind == ARTIFACT:
            require(isinstance(value.get('blobs'), list))
            for blob in value['blobs']: record(blob, repo, 'blob')
        else: raise CacheError(2)
        if 'subject' in value: closure(value['subject'], repo, depth+1)
    roots = []
    for reference, image in sorted(expected.items()):
        repo = reference.rsplit(':', 1)[0]; digest = image['image'].rsplit('@', 1)[1]
        body = read('manifest', repo, digest); value = _json(body)
        require(hashlib.sha256(body).hexdigest() == digest.split(':')[1] and value.get('mediaType') in INDEX_TYPES)
        desc = {'mediaType': value['mediaType'], 'digest': digest, 'size': len(body)}
        closure(desc, repo)
        rows = value['manifests']
        actual = {(row.get('platform', {}).get('os'), row.get('platform', {}).get('architecture'), row['digest']) for row in rows}
        wanted = {('linux', arch, child.rsplit('@', 1)[1]) for arch, child in image['children'].items()}
        require(wanted <= actual and (not image['_exact_two'] or len(rows) == 2 and actual == wanted))
        for arch, child in image['children'].items():
            matches = [row for row in rows if row['digest'] == child.rsplit('@',1)[1] and row.get('platform',{}).get('os') == 'linux' and row.get('platform',{}).get('architecture') == arch]
            require(matches)
            manifest = objects[matches[0]['digest']]; require(matches[0]['mediaType'] in IMAGE_TYPES)
            config = objects[manifest['config']['digest']]
            require(config.get('os') == 'linux' and config.get('architecture') == arch)
        desc['annotations'] = {'io.containerd.image.name': reference, 'org.opencontainers.image.ref.name': reference}; roots.append(desc)
    for row in required.values(): row['sources'].sort(key=lambda item:(item['kind'],item['reference']))
    return {'schemaVersion':2, 'mediaType':INDEX_OCI, 'manifests':roots}, [required[key] for key in sorted(required)], sorted(metadata)


def fetch_metadata(published_item, cnb_item, destination, fetch_callback):
    created = False
    try:
        _, _, expected = _expected(published_item, cnb_item)
        root = _path(destination); require(not root.exists()); _directory(root.parent)
        root.mkdir(mode=0o700); created = True
        (root/'blobs').mkdir(mode=0o700); (root/'blobs/sha256').mkdir(mode=0o700)
        seen = {}; total = 0
        def read(kind, repo, digest):
            nonlocal total
            if digest not in seen:
                body = fetch_callback(kind, repo+'@'+digest, LIMIT)
                require(isinstance(body, bytes) and len(body) <= LIMIT and hashlib.sha256(body).hexdigest() == digest.split(':')[1])
                _json(body); total += len(body); require(total <= TOTAL_METADATA)
                (root/'blobs/sha256'/digest.split(':')[1]).write_bytes(body); seen[digest] = body
            return seen[digest]
        index, required, metadata = _derive(expected, read)
        catalog = {'schema_version':1,'published_sha256':published_item['sha256'],'cnb_sha256':cnb_item['sha256'],
                   'legacy_helper_sha256':LEGACY_SHA,'required':required,'metadata_digests':metadata}
        (root/'index.json').write_bytes(canonical(index)); (root/'oci-layout').write_bytes(canonical({'imageLayoutVersion':'1.0.0'}))
        (root/'blob_sources.json').write_bytes(canonical(catalog))
        return catalog
    except BaseException:
        if created: shutil.rmtree(root)
        raise CacheError(3) from None


def _metadata(root, published_item, cnb_item):
    _, images, expected = _expected(published_item, cnb_item); root = _directory(root)
    files = set(); stored = set()
    for path in root.rglob('*'):
        require(not path.is_symlink())
        relative = path.relative_to(root).as_posix()
        if path.is_dir(): require(relative in ('blobs','blobs/sha256')); continue
        _file(path); files.add(relative)
        if relative.startswith('blobs/sha256/'):
            require(re.fullmatch('blobs/sha256/[0-9a-f]{64}',relative)); stored.add('sha256:'+path.name)
        else: require(relative in ('index.json','oci-layout','blob_sources.json'))
    require({'index.json','oci-layout','blob_sources.json'} <= files)
    def read(kind, repo, digest):
        path = _file(root/'blobs/sha256'/digest.split(':')[1]); require(path.stat().st_size <= LIMIT)
        body = path.read_bytes(); require(hashlib.sha256(body).hexdigest() == digest.split(':')[1]); return body
    index, required, metadata = _derive(expected, read)
    catalog = {'schema_version':1,'published_sha256':published_item['sha256'],'cnb_sha256':cnb_item['sha256'],
               'legacy_helper_sha256':LEGACY_SHA,'required':required,'metadata_digests':metadata}
    require(stored == set(metadata) and (root/'index.json').read_bytes() == canonical(index)
            and (root/'oci-layout').read_bytes() == canonical({'imageLayoutVersion':'1.0.0'})
            and (root/'blob_sources.json').read_bytes() == canonical(catalog))
    return root, images, expected, required


def _cached(cache, row):
    path = _path(Path(cache)/'blobs/sha256'/row['digest'].split(':')[1])
    if not path.exists(): return None
    _file(path); require(path.stat().st_size == row['size'] and file_sha(path) == row['digest'].split(':')[1])
    return path


def plan(metadata_root, published_item, cnb_item, cache):
    try:
        _, _, _, required = _metadata(metadata_root,published_item,cnb_item); _directory(cache)
        missing = [copy.deepcopy(row) for row in required if _cached(cache,row) is None]
        return {'schema_version':1,'image_count':19,'required':required,'missing':missing}
    except Exception:
        raise CacheError(4) from None


def _stop(process):
    if process is None: return
    try:
        if process.poll() is None:
            try: process.terminate()
            except ProcessLookupError: pass
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=5)
    finally:
        for name in ('stdin','stdout','stderr'):
            pipe=getattr(process,name,None)
            if pipe is not None and not pipe.closed:pipe.close()


class _Guard:
    def __init__(self, output, maximum, reserve, timeout=5400):
        self.output,self.maximum,self.reserve = output,maximum,reserve; self.deadline = time.monotonic()+timeout
    def check(self):
        require(time.monotonic() < self.deadline, 5)
        require(shutil.disk_usage(self.output.parent).free >= self.reserve,5)
        require(not self.output.exists() or self.output.stat().st_size <= self.maximum,5)
    def remaining(self): return max(.001,self.deadline-time.monotonic())


class _Sink:
    def __init__(self, process, guard): self.process,self.guard = process,guard; os.set_blocking(process.stdin.fileno(),False)
    def write(self, body):
        size = len(body); view=memoryview(body)
        while view:
            self.guard.check(); require(self.process.poll() is None,5)
            if not select.select([], [self.process.stdin], [], .1)[1]: continue
            try: count=os.write(self.process.stdin.fileno(),view[:65536])
            except BlockingIOError: continue
            require(count>0,5);view=view[count:]
        self.guard.check();return size
    def flush(self): pass


class _Source:
    def __init__(self, process, guard, maximum):
        self.process,self.guard,self.maximum,self.count=process,guard,maximum,0;os.set_blocking(process.stdout.fileno(),False)
    def read(self, size=-1):
        self.guard.check()
        if size<0:size=1024**2
        while True:
            self.guard.check()
            if not select.select([self.process.stdout],[],[],.1)[0]: continue
            try: body=os.read(self.process.stdout.fileno(),min(size,1024**2))
            except BlockingIOError:continue
            self.count+=len(body);require(self.count<=self.maximum,5);return body


class _Hashed:
    def __init__(self,stream):self.stream=stream;self.digest=hashlib.sha256();self.count=0
    def read(self,size=-1):
        body=self.stream.read(size);self.digest.update(body);self.count+=len(body);return body


def make(metadata_root,published_item,cnb_item,cache,output,*,compressor,compressor_sha256,max_output_bytes,reserve_bytes=GIB,popen_factory=None):
    created=False;created_inode=None;process=None;decoder=None
    try:
        root,images,expected,required=_metadata(metadata_root,published_item,cnb_item);_directory(cache)
        paths={row['digest']:_cached(cache,row) for row in required};require(all(paths.values()))
        output=_path(output);require(output.name==NAME and not output.exists());_directory(output.parent)
        tool=_file(compressor);require(os.access(tool,os.X_OK)and isinstance(compressor_sha256,str)
            and re.fullmatch('[0-9a-f]{64}',compressor_sha256)and file_sha(tool)==compressor_sha256)
        require(type(max_output_bytes)is int and 0<max_output_bytes<=128*GIB and type(reserve_bytes)is int and reserve_bytes>=0)
        require(shutil.disk_usage(output.parent).free>=max_output_bytes+reserve_bytes)
        popen=popen_factory or subprocess.Popen
        with tempfile.TemporaryDirectory(prefix='.platform-oci-',dir=output.parent)as temporary:
            stage=Path(temporary);stage.chmod(0o700);partial=stage/NAME
            guard=_Guard(partial,max_output_bytes,reserve_bytes)
            environment={'PATH':'/usr/bin:/bin','LANG':'C','LC_ALL':'C','TMPDIR':str(stage)}
            process=popen([str(tool),'-T2','-1','-o',str(partial)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=environment)
            sink=_Sink(process,guard);total=0
            with tarfile.open(fileobj=sink,mode='w|',format=tarfile.USTAR_FORMAT)as archive:
                rows=[('index.json',root/'index.json',None),('oci-layout',root/'oci-layout',None)]
                rows.extend(('blobs/sha256/'+row['digest'].split(':')[1],paths[row['digest']],row)for row in required)
                for name,path,row in rows:
                    guard.check();_file(path);info=path.stat();entry=tarfile.TarInfo(name);entry.mode=0o644;entry.size=info.st_size
                    total+=512+((entry.size+511)//512)*512
                    with path.open('rb')as stream:
                        reader=_Hashed(stream);archive.addfile(entry,reader)
                        require(reader.count==entry.size and not reader.read(1)and path.stat().st_size==entry.size)
                        if row:require(reader.digest.hexdigest()==row['digest'].split(':')[1]and entry.size==row['size'])
            process.stdin.close();require(process.wait(timeout=guard.remaining())==0,6);guard.check()
            require(file_sha(tool)==compressor_sha256)
            decoder=popen([str(tool),'-dc',str(partial)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,env=environment)
            source=_Source(decoder,guard,total+2*tarfile.RECORDSIZE)
            legacy.verify_oci_tar(source,expected,'amd64')
            while True:
                body=source.read(65536)
                if not body:break
                require(not body.strip(b'\x00'),6)
            decoder.stdout.close();require(decoder.wait(timeout=guard.remaining())==0,6);guard.check()
            _expected(published_item,cnb_item)
            checksum=file_sha(partial);size=partial.stat().st_size;require(0<size<=max_output_bytes)
            info=partial.stat();created_inode=(info.st_dev,info.st_ino)
            os.link(partial,output,follow_symlinks=False);created=True;partial.unlink();output.chmod(0o400)
        return {'schema_version':1,'kind':'platform-oci-source','architecture':'all',
                'cnb_manifest_sha256':cnb_item['sha256'],'platform_provenance_sha256':published_item['sha256'],
                'full_original_indexes':True,'image_count':19,'images':images,'legacy_oci_verifier_sha256':LEGACY_SHA,
                'artifact':{'name':NAME,'url':cnb_item_public(cnb_item)+'/'+checksum+'/'+NAME,'sha256':checksum,'bytes':size}}
    except BaseException:
        if created and output.exists() and not output.is_symlink():
            info=output.lstat()
            if stat.S_ISREG(info.st_mode) and (info.st_dev,info.st_ino)==created_inode:output.unlink()
        raise CacheError(7) from None
    finally:
        _stop(process);_stop(decoder)

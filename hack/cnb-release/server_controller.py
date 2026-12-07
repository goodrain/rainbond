#!/usr/bin/env python3
"""Small local server coordinator; callers supply sealed public bytes and opaque auth."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import sys

import offline_set
import offline_storage
import platform_oci_cache
import sdk_sources
import storage_primitives as primitives

PRIMITIVES_SHA='c49984e2f22180beb93197daa9e4508101917692ccef9838e78bad40d620b41f'
NORMAL_ARCHIVE_SHA='92132a96bb7906d543593b449d9b813eea50be6853cd45e734cb15f25d8c47f0'
_HELD={}


def require(ok):
    if not ok: raise ValueError('scoped offline-set server operation rejected')


require(offline_set.sha(Path(primitives.__file__))==PRIMITIVES_SHA)


def _verify_held(namespace,entry):
    pid,descriptor=entry;require(pid==os.getpid())
    info=os.fstat(descriptor);current=(namespace/'.cnb-pack.lock').lstat()
    require(stat.S_ISREG(info.st_mode)and info.st_nlink==1 and info.st_uid==os.geteuid()and stat.S_IMODE(info.st_mode)==0o600
        and(info.st_dev,info.st_ino)==(current.st_dev,current.st_ino))
    fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)


@contextmanager
def pack_lease(home=None):
    home=Path.home()if home is None else Path(home)
    namespace=(home/'cnb-transfer').absolute();require(not any(p.is_symlink()for p in(namespace,*namespace.parents)))
    info=namespace.stat();require(stat.S_ISDIR(info.st_mode)and info.st_uid==os.geteuid()and stat.S_IMODE(info.st_mode)==0o700)
    normal=sys.modules.get('server_archive')
    if normal is not None:
        require(offline_set.sha(Path(normal.__file__))==NORMAL_ARCHIVE_SHA)
        try:normal._held_lock(namespace)
        except (OSError,normal.ArchiveError):pass
        else:
            yield namespace;normal._held_lock(namespace);return
    key=str(namespace)
    if key in _HELD:
        _verify_held(namespace,_HELD[key]);yield namespace;_verify_held(namespace,_HELD[key]);return
    path=namespace/'.cnb-pack.lock'
    fd=os.open(path,os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_CLOEXEC',0),0o600)
    try:
        item=os.fstat(fd);require(stat.S_ISREG(item.st_mode)and item.st_nlink==1 and item.st_uid==os.geteuid()and stat.S_IMODE(item.st_mode)==0o600)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:raise ValueError('offline-set heavy server phase is already active')from None
        _HELD[key]=(os.getpid(),fd);_verify_held(namespace,_HELD[key]);yield namespace
    finally:
        _HELD.pop(key,None);os.close(fd)


def transaction(phases,*,home=None):
    require(isinstance(phases,dict)and set(phases)=={'incoming','pack','publish','cleanup'}and all(callable(value)for value in phases.values()))
    with pack_lease(home):return {stage:phases[stage]()for stage in('incoming','pack','publish','cleanup')}


@contextmanager
def private_creation_umask():
    previous=os.umask(0o077)
    try:yield
    finally:os.umask(previous)


def write_document(root,tag,body):
    root=Path(root).absolute();require(isinstance(body,bytes)and 0<len(body)<=4*1024**2)
    require(valid_tag(tag))
    require(not any(p.is_symlink()for p in(root,*root.parents))and root.is_dir())
    target=root/(tag+'-offline-set.json');require(not target.exists()and not target.is_symlink())
    with private_creation_umask():
        with target.open('xb')as stream:
            stream.write(body);stream.flush();os.fsync(stream.fileno());os.fchmod(stream.fileno(),0o400)
    return target


def owned_root(tag,home=None,create=False,execution=None):
    require(valid_tag(tag))
    home=Path.home()if home is None else Path(home)
    namespace=(home/'cnb-transfer').absolute()
    paths=[namespace,namespace/'platform-tests',namespace/'platform-tests'/tag]
    if execution is not None:
        require(isinstance(execution,str)and offline_set.re.fullmatch('[1-9][0-9]*[.][1-9][0-9]*(?:-(?:pack|metadata))?',execution));paths.append(paths[-1]/execution)
    for path in paths:
        require(not any(p.is_symlink()for p in(path,*path.parents)))
        if not path.exists():
            require(create and path!=namespace);path.mkdir(mode=0o700)
        info=path.stat();require(stat.S_ISDIR(info.st_mode)and info.st_uid==os.geteuid()and stat.S_IMODE(info.st_mode)==0o700)
    return paths[-1]


def valid_tag(tag):
    return isinstance(tag,str)and offline_set.re.fullmatch(r'(?:dev-cnb-[a-f0-9]{16}-[1-9][0-9]*[.][1-9][0-9]*|v[0-9]+[.][0-9]+[.][0-9]+-release)',tag)


def original_sdk_plan(checker,architecture,cwd,*,selection=None,runner=None):
    require(architecture in('amd64','arm64')and set(checker)=={'path','sha256'})
    path=offline_set.regular(checker['path']);require(path.stat().st_size<=256*1024**2 and offline_set.sha(path)==checker['sha256'])
    header=path.read_bytes()[:20]
    require(header[:6]==b'\x7fELF\x02\x01'and int.from_bytes(header[18:20],'little')==62 and os.access(path,os.X_OK))
    require(platform.system()=='Linux'and platform.machine().lower()in('x86_64','amd64'))
    try:
        arguments=[str(path),'--sdk-plan',architecture]
        if selection is not None:
            offline_set.read_fixed(selection);arguments+=['--selection-config',str(selection['path']),'--selection-sha256',selection['sha256']]
        done=(runner or primitives.ProcessRunner())(arguments,timeout=30,cwd=cwd)
        require(done.returncode==0 and not done.truncated and len(done.stdout)<=64*1024)
        result=json.loads(done.stdout);require(isinstance(result,list)and result)
        return result
    except BaseException:raise ValueError('original installer SDK-plan authority failed')from None


def prepare_bootstrap(published_item,cnb_item,remote_item,local_assets,roi_source_commit,work_dir,*,source_proofs,sdk_checker,selection=None,execution=None,max_bootstrap_bytes=256*1024**2,home=None,runner=None):
    target=json.loads(offline_set.read_fixed(remote_item))['architecture']
    pub=json.loads(offline_set.read_fixed(published_item));cnb=json.loads(offline_set.read_fixed(cnb_item))
    tag=offline_set.legacy.verify_contract(pub,cnb,cnb_item['sha256'])
    root=owned_root(tag,home,create=True,execution=execution)
    require(Path(work_dir).absolute()==root/target)
    with pack_lease(home):
        actual=original_sdk_plan(sdk_checker,target,Path(work_dir).parent,selection=selection,runner=runner)
        return offline_set.prepare(published_item,cnb_item,remote_item,local_assets,roi_source_commit,work_dir,
                                   source_proofs=source_proofs,original_sdk_plan=actual,max_bootstrap_bytes=max_bootstrap_bytes)


def resolve_sdk_sources(checker,architecture,roi_source_commit,native_verifier_sha256,cnb_item,published_item,work_dir,*,selection=None,execution=None,home=None,runner=None,opener=None):
    pub=json.loads(offline_set.read_fixed(published_item));cnb=json.loads(offline_set.read_fixed(cnb_item))
    tag=offline_set.legacy.verify_contract(pub,cnb,cnb_item['sha256']);root=owned_root(tag,home,create=True,execution=execution)
    require(Path(work_dir).absolute()==root)
    with pack_lease(home):
        actual=original_sdk_plan(checker,architecture,root,selection=selection,runner=runner)
        return sdk_sources.resolve(actual,architecture,roi_source_commit,native_verifier_sha256,cnb_item['sha256'],published_item['sha256'],opener=opener)


def platform_plan(metadata_root,published_item,cnb_item,cache,*,home=None):
    with pack_lease(home):return platform_oci_cache.plan(metadata_root,published_item,cnb_item,cache)


def make_platform(metadata_root,published_item,cnb_item,cache,work_dir,*,compressor,compressor_sha256,max_output_bytes,reserve_bytes=1024**3,execution=None,home=None):
    pub=json.loads(offline_set.read_fixed(published_item));cnb=json.loads(offline_set.read_fixed(cnb_item))
    tag=offline_set.legacy.verify_contract(pub,cnb,cnb_item['sha256']);root=owned_root(tag,home,create=True,execution=execution)
    require(Path(work_dir).absolute()==root)
    with pack_lease(home):return platform_oci_cache.make(metadata_root,published_item,cnb_item,cache,root/platform_oci_cache.NAME,
        compressor=compressor,compressor_sha256=compressor_sha256,max_output_bytes=max_output_bytes,reserve_bytes=reserve_bytes)


def publish(envelope,document_bytes,cnb_bytes,published_bytes,work_dir,*,verified_memfd_client_sha256,execution=None,home=None,**dependencies):
    document=json.loads(document_bytes);root=Path(work_dir).absolute()
    require(root==owned_root(document['platform_tag'],home,execution=execution))
    selected=offline_storage.select_subject(document_bytes,cnb_bytes,published_bytes,envelope['binding'],envelope['subject'],
        source_sha256=envelope['source_sha256'],source_size=envelope['source_size'])
    subject=envelope['subject'];kind=subject['kind']
    if kind=='bootstrap':expected=root/subject['architecture']/selected['name']
    else:expected=root/selected['name']
    require(Path(envelope['source_path']).absolute()==expected and document['platform_tag']in expected.parts)
    with pack_lease(home),private_creation_umask():
        result=offline_storage.upload(envelope,document_bytes,cnb_bytes,published_bytes,
            verified_memfd_client_sha256=verified_memfd_client_sha256,**dependencies)
        require(result['ok']is True and result['sha256']==envelope['source_sha256']and result['size']==envelope['source_size']
            and result['authenticated_whole_object_verified']is True and result['public_whole_object_verified']is True)
        return result


def cleanup_uploaded(path,own_root,expected_sha256,expected_size,publication,*,home=None):
    path=offline_set.regular(path);own_root=Path(own_root).absolute()
    require(own_root==owned_root(own_root.name,home) and own_root in path.parents
        and publication.get('sha256')==expected_sha256 and publication.get('size')==expected_size
        and publication.get('authenticated_whole_object_verified')is True and publication.get('public_whole_object_verified')is True
        and path.stat().st_size==expected_size and offline_set.sha(path)==expected_sha256)
    path.unlink()

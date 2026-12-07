"""Consume only a task-private CAS under the common packing lease.

The public shared cache is read-only. A verified seed may be imported into this
private CAS and removed before assembly. Only sibling private CAS files move;
unconsumed files are restored on failure. No Ready or producer claims are made.
"""
import copy
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import sys
import tarfile
import types
from pathlib import PurePosixPath
from types import SimpleNamespace
import server_archive
import server_oci as oci

GIB=1024**3


def budget(seed_bytes,seed_blob_bytes,graph_bytes,delta_bytes,control_bytes,*,reserve=2*GIB):
    values=(seed_bytes,seed_blob_bytes,graph_bytes,delta_bytes,control_bytes,reserve)
    oci.require(all(type(n)is int and n>=0 for n in values),'nonnegative integer phase sizes required')
    # Deflate/gzip and tar upper bounds, including per-file padding. Consumers
    # must supply control_bytes >= tar header/padding plus metadata overhead.
    archive_bound=graph_bytes+graph_bytes//1000+control_bytes
    phases={'seed_import':seed_bytes+seed_blob_bytes+reserve,
            'private_prepare':seed_blob_bytes+delta_bytes+control_bytes+reserve,
            'pack':archive_bound+reserve,
            'publish':2*archive_bound+reserve}
    return dict(phases,initial_required=max(phases.values()),archive_bound=archive_bound)


def fixed_helper():
    loaded=sys.modules.get('server_fixed_archive')
    path=Path(loaded.__file__) if loaded is not None else Path(__file__).with_name('server_fixed_archive.py')
    oci.require(oci.sha(path)==oci.HELPER_SHA,'fixed original archive helper SHA256 differs')
    module=types.ModuleType('_cnb_fixed_e3');module.__file__=str(path)
    exec(compile(path.read_bytes(),str(path),'exec'),module.__dict__)
    if not hasattr(hashlib,'file_digest'):
        # Python 3.8 compatibility for the original helper's hashing call only.
        # Source bytes and all graph/archive functions remain the pinned e3 code.
        def file_digest(stream,algorithm):
            value=hashlib.new(algorithm)
            for body in iter(lambda:stream.read(1024**2),b''):value.update(body)
            return value
        module.hashlib=SimpleNamespace(file_digest=file_digest,sha256=hashlib.sha256)
    return module


def _private(path):
    path=oci.unlinked(path);info=path.stat()
    oci.require(stat.S_ISDIR(info.st_mode)and info.st_uid==os.geteuid()and stat.S_IMODE(info.st_mode)==0o700,'owned private directory required')
    return path


def assemble(metadata_layout,images,architectures,private_cas,work_dir,output,*,namespace,reserve_bytes=2*GIB):
    namespace=_private(namespace);server_archive._held_lock(namespace)
    meta=_private(metadata_layout);cas=_private(private_cas)
    work=oci.unlinked(work_dir);output=oci.unlinked(output);scope=_private(work.parent)
    oci.require(namespace in scope.parents and meta.parent==cas.parent==scope==output.parent
                and meta!=cas and not work.exists()and not output.exists()
                and output.name.endswith('.tar.gz')and type(reserve_bytes)is int and reserve_bytes>=GIB,
                'fresh sibling private assembly paths required')
    result=oci.plan(meta,images,architectures,cas);oci.require(result['complete'],'complete original OCI graph required')
    expected=sum(result['required'].values())
    overhead=16*1024**2+len(result['required'])*1024
    bound=expected+expected//1000+overhead
    oci.require(shutil.disk_usage(scope).free>=bound+reserve_bytes,'private archive phase exceeds free space')
    # Validate every source before the first mutation. Reject hardlinks so the
    # fixed consuming archiver cannot silently leave a full shared allocation.
    sources={}
    for digest,size in result['required'].items():
        origin=meta if result['available'][digest]=='metadata'else cas
        source=oci.check_blob(oci.digest_path(origin,digest),digest,size);info=source.stat()
        oci.require(info.st_uid==os.geteuid()and info.st_nlink==1,'private unlinked blob required')
        sources[digest]=source
    helper=fixed_helper();work.mkdir(mode=0o700);layout=work/'layout'
    (layout/'blobs/sha256').mkdir(parents=True,mode=0o700);moved=[]
    try:
        for digest,source in sources.items():
            destination=oci.digest_path(layout,digest);os.rename(source,destination);moved.append((source,destination))
        for name in ('index.json','oci-layout'):shutil.copyfile(oci.regular(meta/name),layout/name)
        media,blobs=helper.verify_layout(layout,images,architectures)
        oci.require(set(blobs)==set(result['required']),'exact original closure required')
        partial=work/'archive.part';helper.write_archive(layout,partial,blobs)
        oci.require(partial.stat().st_size<=bound,'archive exceeded conservative gzip/tar bound')
        os.link(partial,output);partial.unlink();output.chmod(0o400)
        return {'schema_version':1,'complete':True,'images':copy.deepcopy(images),'image_architectures':copy.deepcopy(architectures),
                'media_types':media,'sha256':oci.sha(output),'bytes':output.stat().st_size,
                'required_blob_count':len(blobs),'required_blob_bytes':expected,'archive_helper_sha256':oci.HELPER_SHA,
                'private_cas_consumed':True,'image_execution':False,'uploaded':False}
    finally:
        for source,destination in moved:
            if destination.exists():os.rename(destination,source)
        shutil.rmtree(work)


def archive_bound(graph_bytes,blob_count):
    oci.require(type(graph_bytes)is int and graph_bytes>=0 and type(blob_count)is int and blob_count>=0,'valid graph budget required')
    return graph_bytes+graph_bytes//1000+16*1024**2+blob_count*1024


def transaction_budget(graph_bytes,private_bytes,shared_copy_bytes,incoming_bytes,blob_count,*,reserve=2*GIB):
    values=(graph_bytes,private_bytes,shared_copy_bytes,incoming_bytes,blob_count,reserve)
    oci.require(all(type(n)is int and n>=0 for n in values)and private_bytes<=graph_bytes,'valid private CAS stage sizes required')
    bound=archive_bound(graph_bytes,blob_count)
    # Incoming bytes remain in B's shared CAS and are copied once to private CAS.
    # Existing private graph bytes are consumed while packing and reclaimed before
    # the authenticated readback; unrelated/shared bytes are never credited.
    transfer=shared_copy_bytes+2*incoming_bytes+bound+reserve
    publication=2*bound+incoming_bytes-private_bytes+reserve
    return {'required_transfer_live_bytes':transfer,'required_package_live_bytes':max(transfer,publication),
            'archive_bound':bound,'private_graph_bytes':private_bytes,'shared_copy_bytes':shared_copy_bytes,
            'required_publication_live_bytes':publication,'reserve_bytes':reserve}


def import_seed(archive,expected_sha256,expected_bytes,private_cas,source_manifest,*,namespace,reserve_bytes=2*GIB):
    namespace=_private(namespace);server_archive._held_lock(namespace);cas=_private(private_cas)
    archive=oci.regular(archive)
    oci.require(cas.parent==archive.parent and namespace in cas.parents,'seed and private CAS must share a task scope')
    oci.require(archive.stat().st_size==expected_bytes and oci.sha(archive)==expected_sha256,'whole seed bytes differ before expansion budget')
    # Scan bounded tar headers before allocating expanded bytes. The original
    # importer subsequently verifies every byte and the complete source graph.
    seen=set();sizes={};controls=set()
    with tarfile.open(archive,'r|gz')as stream:
        for member in stream:
            name=member.name[2:]if member.name.startswith('./')else member.name
            name=name.rstrip('/')if member.isdir()else name
            oci.require(name and not name.startswith('/')and '\\'not in name and str(PurePosixPath(name))==name and '..'not in PurePosixPath(name).parts and name not in seen,'invalid seed tar budget path');seen.add(name)
            if member.isdir():oci.require(name in('blobs','blobs/sha256'),'extra seed directory');continue
            oci.require(member.isreg()and member.size>=0,'seed budget rejects links and special members')
            if name in('index.json','oci-layout'):
                oci.require(member.size<=oci.MAX_METADATA,'bounded seed control required');controls.add(name);continue
            import re
            oci.require(re.fullmatch(r'blobs/sha256/[0-9a-f]{64}',name),'extra seed budget member')
            sizes['sha256:'+name.rsplit('/',1)[1]]=member.size
            oci.require(len(sizes)<=oci.MAX_NODES and sum(sizes.values())<=oci.MAX_BYTES,'bounded seed expansion required')
    oci.require(controls=={'index.json','oci-layout'},'seed control files missing')
    additional=0
    for digest,size in sizes.items():
        if oci.cache_blob(cas,digest,size)is None:additional+=size
    oci.require(shutil.disk_usage(cas).free>=additional+reserve_bytes,'seed expansion exceeds private CAS space budget')
    result=oci.import_archive(archive,expected_sha256,expected_bytes,cas,source_manifest,reserve_bytes=reserve_bytes)
    oci.require(result['required']==sizes,'seed header budget differs from verified graph')
    result['additional_private_bytes']=additional
    return result


def recover_work(work_dir,private_cas,required,*,namespace):
    """Recover only recognized owned leftovers of an interrupted consuming pack."""
    namespace=_private(namespace);server_archive._held_lock(namespace)
    cas=_private(private_cas);work=oci.unlinked(work_dir)
    oci.require(work.parent==cas.parent and namespace in work.parents,'recovery must stay in the same task')
    if not work.exists():return
    _private(work);layout=work/'layout';moves=[];remove=[]
    allowed_dirs={layout,layout/'blobs',layout/'blobs/sha256'}
    for path in work.rglob('*'):
        oci.unlinked(path);info=path.stat()
        oci.require(info.st_uid==os.geteuid(),'owned interrupted assembly required')
        if path.is_dir():
            oci.require(path in allowed_dirs and not info.st_mode&0o022,'unknown assembly directory');continue
        oci.require(stat.S_ISREG(info.st_mode)and info.st_nlink==1,'unlinked assembly file required')
        if path in(work/'archive.part',layout/'index.json',layout/'oci-layout'):
            oci.require(info.st_size<=(oci.MAX_BYTES if path.name=='archive.part'else oci.MAX_METADATA),'bounded interrupted assembly required');remove.append(path)
        else:
            import re
            oci.require(path.parent==layout/'blobs/sha256'and re.fullmatch('[0-9a-f]{64}',path.name),'unknown interrupted assembly file')
            digest='sha256:'+path.name;oci.require(digest in required,'unrelated interrupted OCI blob')
            oci.check_blob(path,digest,required[digest]);target=oci.digest_path(cas,digest)
            if target.exists():oci.check_blob(target,digest,required[digest]);remove.append(path)
            else:moves.append((path,target))
    # Validate all paths and bytes before mutating any of this tree.
    for source,target in moves:os.rename(source,target)
    for path in remove:path.unlink()
    for path in sorted((p for p in work.rglob('*')if p.is_dir()),key=lambda p:len(p.parts),reverse=True):path.rmdir()
    work.rmdir()

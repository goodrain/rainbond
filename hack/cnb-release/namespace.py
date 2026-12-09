"""One owned server namespace and immutable current-job context; no connection values."""
import hashlib,json,os,re,stat
from pathlib import Path


def require(ok):
    if not ok:raise ValueError('owned transfer namespace rejected')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


def unlinked(path):
    path=Path(path).absolute();require(not any(p.is_symlink()for p in(path,*path.parents)));return path


def directory(path,root,adopt_parent=None):
    path=unlinked(path);root=unlinked(root);require(path==root or root in path.parents)
    if not path.exists():path.mkdir(mode=0o700)
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_DIRECTORY',0)|getattr(os,'O_NOFOLLOW',0))
    try:
        info=os.fstat(descriptor);require(stat.S_ISDIR(info.st_mode)and info.st_uid==os.geteuid())
        if adopt_parent is not None:
            parent=unlinked(adopt_parent);owner=parent.stat()
            require(path==root==parent/'cnb-transfer'and owner.st_uid==os.geteuid()and not stat.S_IMODE(owner.st_mode)&0o022 and not info.st_mode&0o002)
        else:require(not info.st_mode&0o022)
        os.fchmod(descriptor,0o700);current=path.stat();require((current.st_dev,current.st_ino)==(info.st_dev,info.st_ino))
    finally:os.close(descriptor)
    return path


def context(value):
    require(isinstance(value,dict)and set(value)=={'release','snapshot','run_id','attempt','source'}
        and isinstance(value['release'],str)and re.fullmatch('v[0-9]+[.][0-9]+[.][0-9]+-release',value['release'])
        and isinstance(value['snapshot'],str)and re.fullmatch('[0-9a-f]{16}',value['snapshot'])
        and isinstance(value['run_id'],str)and re.fullmatch('[1-9][0-9]{0,19}',value['run_id'])
        and type(value['attempt'])is int and 1<=value['attempt']<=1000
        and isinstance(value['source'],str)and re.fullmatch('[0-9a-f]{40}',value['source']))
    return value


def paths(value,home=None):
    context(value);home=Path.home()if home is None else Path(home)
    root=unlinked(home/'cnb-transfer');directory(root,root,home)
    cache=directory(root/'cache',root);blobs=directory(cache/'blobs',root);directory(blobs/'sha256',root)
    staging=directory(root/'staging',root);task=directory(staging/(value['run_id']+'.'+str(value['attempt'])),root)
    record=task/'context.json';raw=canonical(value)+b'\n'
    if record.exists():require(unlinked(record).read_bytes()==raw)
    else:
        with record.open('xb')as stream:stream.write(raw)
        record.chmod(0o600)
    return root,cache,task


def regular(path,limit):
    path=unlinked(path);info=path.stat();require(stat.S_ISREG(info.st_mode)and info.st_nlink==1 and info.st_uid==os.geteuid()and 0<=info.st_size<=limit);return path


def sha(path):
    value=hashlib.sha256()
    with regular(path,1024**4).open('rb')as stream:
        while body:=stream.read(1024**2):value.update(body)
    return value.hexdigest()


def reserve_marker(root,value):
    """Publish only a complete owned reservation while the COMMON lease is held."""
    import tempfile
    import server_archive
    root=unlinked(root);server_archive._held_lock(root)
    path=root/'.cnb-transfer-reservation.json'
    if path.exists():
        old=regular(path,2*1024**2);info=old.stat();require(info.st_mode&0o777==0o600)
        previous=json.loads(old.read_bytes())
        require(set(previous)=={'schema_version','reservation_id','owner_pid','context','files','manifest_sha256','incoming_bytes','reserve_bytes'}
            and previous['schema_version']==1 and re.fullmatch('[0-9a-f]{64}',previous['reservation_id'])
            and type(previous['owner_pid'])is int and previous['owner_pid']>0 and re.fullmatch('[0-9a-f]{64}',previous['manifest_sha256'])
            and isinstance(previous['files'],dict)and all(re.fullmatch('[0-9a-f]{64}',key)and type(size)is int and 0<size<=16*1024**3 for key,size in previous['files'].items())
            and type(previous['incoming_bytes'])is int and 0<=previous['incoming_bytes']<=sum(previous['files'].values())
            and type(previous['reserve_bytes'])is int and previous['reserve_bytes']>=1024**3)
        context(previous['context'])
    descriptor,name=tempfile.mkstemp(prefix='.cnb-reservation-',dir=root);temporary=Path(name)
    try:
        os.fchmod(descriptor,0o600)
        with os.fdopen(descriptor,'wb')as stream:stream.write(canonical(value)+b'\n');stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        directory=os.open(root,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:temporary.unlink(missing_ok=True)
    return path

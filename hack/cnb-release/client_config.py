#!/usr/bin/env python3
"""Caller-side helpers for the pinned TOS client gate; never implement object upload."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

CONFIG_LIMIT = 64 * 1024
PATH_KEYS = ('utilLogPath', 'defaultCheckpointDir', 'defaultOutputDir', 'defaultTempFileDir')
PATH_LINE = re.compile(rb'^[ \t]*(utilLogPath|defaultCheckpointDir|defaultOutputDir|defaultTempFileDir)[ \t]*=')
HEX = re.compile(r'[0-9a-f]{64}\Z')
DOC = 'https://docs.volcengine.com/docs/torch-object-storage/tos-util-configuration-para-meters?lang=zh'


def require(ok):
    if not ok: raise ValueError('fixed client caller input rejected')


def no_links(path):
    path = Path(path).absolute()
    require(not any(item.is_symlink() for item in (path, *path.parents)))
    return path


def private(path, namespace):
    path = no_links(path); namespace = no_links(namespace)
    require(path == namespace or namespace in path.parents)
    if not path.exists(): path.mkdir(mode=0o700)
    item = path.stat()
    require(stat.S_ISDIR(item.st_mode) and item.st_uid == os.geteuid() and stat.S_IMODE(item.st_mode) == 0o700)
    return path



TOOL_RESERVE = 1024**3
TOOL_ZIP_OVERHEAD = 128*1024
TOOL_FRAME = 16384


def tool_transfer_budget(name, size, available):
    """Bound the ZIP+CAS receive peak and subsequent immutable tool copy peak."""
    require(name in ('tosutil','crane') and type(size) is int and 64 <= size <= 256*1024**2
            and type(available) is int and available >= 0)
    receive_peak=2*size+TOOL_ZIP_OVERHEAD+TOOL_RESERVE
    stage_peak=2*size+TOOL_RESERVE
    require(available >= max(receive_peak,stage_peak))
    return dict(schema_version=1,kind='tool-reservation',tool=name,available_bytes=available,incoming_bytes=size,
                maximum_parallel_files=1,reserve_bytes=TOOL_RESERVE,
                required_transfer_live_bytes=size+TOOL_RESERVE,required_package_live_bytes=stage_peak,
                required_artifact_transfer_live_bytes=receive_peak,required_tool_stage_live_bytes=stage_peak)


def validate_tool_budget(value, name, checksum, size):
    require(isinstance(value,dict) and isinstance(checksum,str) and HEX.fullmatch(checksum)
            and isinstance(value.get('reservation_id'),str) and HEX.fullmatch(value['reservation_id']))
    expected=tool_transfer_budget(name,size,value.get('available_bytes'))
    require(set(value) == set(expected)|{'reservation_id','files'}
            and all(value[k] == v and type(value[k]) is type(v) for k,v in expected.items())
            and isinstance(value.get('files'),dict)and value['files'] == {checksum:size}and type(value['files'][checksum])is int
            and len(json.dumps(value,sort_keys=True,separators=(',',':')).encode()) <= TOOL_FRAME)
    return value


def rebase_documented_paths(data, workspace):
    """Change only four documented non-authentication keys; other bytes stay opaque.

    Never log this return value, parsed lines, or configuration hashes. The caller
    keeps it in memory and passes it only to the sealed-memfd publisher.
    """
    workspace = no_links(workspace); item = workspace.stat()
    require(stat.S_ISDIR(item.st_mode) and item.st_uid == os.geteuid() and stat.S_IMODE(item.st_mode) == 0o700)
    require(isinstance(data, (bytes, bytearray)) and 0 < len(data) <= CONFIG_LIMIT and b'\x00' not in data)
    targets = {'utilLogPath': b'/dev/null'}
    for key, folder in (('defaultCheckpointDir', 'checkpoints'), ('defaultOutputDir', 'output'), ('defaultTempFileDir', 'download')):
        destination = private(workspace / folder, workspace)
        targets[key] = str(destination).encode('utf-8')
    result = bytearray(); seen = set(); ending = b'\r\n' if b'\r\n' in data else b'\n'
    for line in data.splitlines(keepends=True):
        # Official tosutil config is a flat property file. An unknown sectioned
        # format is rejected rather than moving credentials or keys between sections.
        require(not line.lstrip().startswith(b'['))
        found = PATH_LINE.match(line)
        if found:
            key = found.group(1).decode('ascii'); require(key not in seen); seen.add(key)
            result.extend(key.encode() + b'=' + targets[key] + ending)
        else: result.extend(line)
    if result and not result.endswith((b'\n', b'\r')): result.extend(ending)
    for key in PATH_KEYS:
        if key not in seen: result.extend(key.encode() + b'=' + targets[key] + ending)
    require(len(result) <= CONFIG_LIMIT)
    return result


def sha_stream(stream):
    checksum = hashlib.sha256()
    while body := stream.read(1024 * 1024): checksum.update(body)
    return checksum.hexdigest()


def exact_client(path, expected):
    path = no_links(path)
    if not path.exists(): return None
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 64 <= info.st_size <= 256 * 1024**2)
    with path.open('rb') as stream:
        header = stream.read(64); stream.seek(0); actual = sha_stream(stream)
    require(actual == expected and header[:6] == b'\x7fELF\x02\x01'
            and int.from_bytes(header[18:20], 'little') == 62)
    return info.st_size


def stage_existing_client(expected, home=None, which=None, name='tosutil'):
    """Inspect/copy only a matching public binary. Never execute a client or read auth."""
    require(isinstance(expected, str) and HEX.fullmatch(expected) and name in ('tosutil','crane'))
    home = Path.home() if home is None else Path(home)
    namespace = no_links(home / 'cnb-transfer'); require(namespace.is_dir())
    require(namespace.stat().st_uid == os.geteuid() and stat.S_IMODE(namespace.stat().st_mode) == 0o700)
    tools = private(namespace / 'tools', namespace); tool_dir = private(tools / expected, namespace)
    target = tool_dir / name
    if target.exists():
        size = exact_client(target, expected); require(os.access(target, os.X_OK))
        return {'schema_version': 1, 'state': 'pinned_client_present', 'sha256': expected, 'bytes': size, 'elf_amd64': True}
    cached = namespace / 'cache/blobs/sha256' / expected
    candidates = []
    if cached.exists(): candidates.append(cached)
    system = (which or shutil.which)(name)
    if system:
        # A public system tool may be installed through a symlink. Resolve the
        # source, then still require its complete pinned SHA and ELF before copy.
        candidate = Path(system).resolve(strict=True)
        if candidate not in candidates: candidates.append(candidate)
    for source in candidates:
        try: size = exact_client(source, expected)
        except (ValueError, OSError):
            if source == cached: raise
            continue
        if size is None: continue
        require(shutil.disk_usage(namespace).free >= size+TOOL_RESERVE)
        descriptor,temporary_name=tempfile.mkstemp(prefix='.tool-stage-',dir=tool_dir);temporary=Path(temporary_name)
        try:
            started=time.monotonic();remaining=size
            with os.fdopen(descriptor,'wb') as dst,source.open('rb') as src:
                while remaining:
                    require(time.monotonic()-started<120 and shutil.disk_usage(namespace).free>=remaining+TOOL_RESERVE)
                    body=src.read(min(1024**2,remaining));require(bool(body)and dst.write(body)==len(body));remaining-=len(body)
                require(not src.read(1));dst.flush();os.fsync(dst.fileno())
            require(exact_client(temporary,expected)==size and not target.exists()and not target.is_symlink())
            temporary.chmod(0o500);os.replace(temporary,target)
        finally:temporary.unlink(missing_ok=True)
        return {'schema_version': 1, 'state': 'pinned_client_staged', 'sha256': expected, 'bytes': size, 'elf_amd64': True}
    return {'schema_version': 1, 'state': 'pinned_client_missing', 'sha256': expected, 'bytes': 0, 'elf_amd64': False}



def verify_readonly(profile, manifest, plan, *, runner=None, memory_factory=None):
    """Read only an explicitly whole-verified existing object before any Put."""
    import base64,json,tempfile
    import remote_storage as storage
    from urllib.parse import urlsplit
    mirror=manifest['dependency_mirror'];ending='/releases/'+manifest['snapshot']+'/dependencies'
    public=mirror[:-len(ending)]if mirror.endswith(ending)else mirror
    existing=[row for row in plan['resources']if row['disposition']=='reuse'and row['source_url'].startswith(public+'/')]
    require(existing)
    return verify_anchor(profile,public,existing[0]['source_url'],runner=runner,memory_factory=memory_factory)


def verify_anchor(profile,public,url,*,runner=None,memory_factory=None):
    import base64,tempfile
    import remote_storage as storage
    require(isinstance(url,str)and url.startswith(public+'/'))
    suffix=url[len(public):]
    storage._path(suffix[1:]if suffix.startswith('/')else suffix);storage._tos_prefix(profile['tos_prefix'])
    target=profile['tos_prefix']+suffix
    client=Path(profile['client_path']);require(exact_client(client,profile['client_sha256'])is not None)
    config=bytearray(base64.b64decode(profile['tos_config_b64'],validate=True))
    try:
        require(0<len(config)<=65536 and hashlib.sha256(config).hexdigest()==profile['tos_config_sha256'])
        with storage._session(),tempfile.TemporaryDirectory(prefix='.read-client-',dir=client.parent)as temporary:
            os.chmod(temporary,0o700)
            with (memory_factory or storage.MemoryConfig)(config)as memory_path:
                config[:]=b'\x00'*len(config)
                result=(runner or storage.ProcessRunner())([str(client),'stat',target,'-conf='+memory_path],timeout=60,cwd=temporary)
                require(result.returncode==0)
        return {'client_sha256':profile['client_sha256'],'memfd_config_read_accepted':True,'stat_succeeded':True,'object_integrity_verified':False}
    finally:config[:]=b'\x00'*len(config)

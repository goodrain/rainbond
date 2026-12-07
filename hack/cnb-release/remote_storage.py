#!/usr/bin/env python3
"""Upload one explicit current-manifest subject with memory-only TOS config.

The caller validates resource receipt bodies and all normal release gates before
selecting uploads. This storage primitive neither creates Ready proof nor changes
release approval rules. Linux/Python 3.8+, standard library only.
"""
import base64
import contextlib
from dataclasses import dataclass, field
from enum import IntEnum
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import selectors
import shutil
import socket
import ssl
import signal
import stat
import struct
import subprocess
import tempfile
import sys
import time
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_MANIFEST = 8 * 1024 * 1024
RELEASE = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+-release\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')
BINDING_KEYS = {'release', 'snapshot', 'manifest_sha256', 'tos_prefix', 'public_base'}
PACKAGE_SELECTORS = {('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')}
MAX_CONFIG = 64 * 1024
MAX_ENVELOPE = 128 * 1024
MAX_TOOL_OUTPUT = 64 * 1024
CHUNK = 4 * 1024 * 1024
GIB = 1024 ** 3
COMMAND_SECONDS = 3600
OVERALL_SECONDS = 4 * 3600
HEX = re.compile(r'[0-9a-f]{64}\Z')
KEYS = {'schema_version', 'tos_config_b64', 'tos_config_sha256', 'client_path',
        'client_sha256', 'source_path', 'source_sha256', 'source_size', 'disk_budget_bytes', 'binding', 'subject'}


class Stage(IntEnum):
    INPUT = 10
    SUBJECT = 15
    CLIENT = 20
    SOURCE = 30
    DISK = 40
    MEMORY = 50
    STAT = 60
    UPLOAD = 70
    AUTH_READBACK = 80
    PUBLIC_READBACK = 90
    SESSION = 100
    CLEANUP = 110


class Code(IntEnum):
    INVALID = 1
    IDENTITY = 2
    IO = 3
    TOOL = 4
    TIMEOUT = 5
    MISMATCH = 6
    UNVERIFIED = 7
    INTERRUPTED = 8


class Failure(Exception):
    def __init__(self, stage, code):
        self.stage, self.code = Stage(stage), Code(code)
        super().__init__('upload failed (stage=%d, code=%d)' % (self.stage, self.code))


@dataclass(repr=False)
class Completed:
    returncode: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    truncated: bool = False

    def __repr__(self):
        return 'Completed(returncode=%d, truncated=%r)' % (self.returncode, self.truncated)


def require(condition, stage, code=Code.INVALID):
    if not condition:
        raise Failure(stage, code)


def _pairs(values):
    result = {}
    for key, value in values:
        require(key not in result, Stage.INPUT)
        result[key] = value
    return result


def validate_envelope(value):
    require(isinstance(value, dict) and set(value) == KEYS, Stage.INPUT)
    require(isinstance(value['binding'], dict) and isinstance(value['subject'], dict), Stage.INPUT)
    require(type(value['schema_version']) is int and value['schema_version'] == 1, Stage.INPUT)
    for name in ('tos_config_sha256', 'client_sha256', 'source_sha256'):
        require(isinstance(value[name], str) and HEX.fullmatch(value[name]), Stage.INPUT)
    require(type(value['source_size']) is int and 0 < value['source_size'] <= 1024 * GIB, Stage.INPUT)
    require(type(value['disk_budget_bytes']) is int and 0 < value['disk_budget_bytes'] <= 16 * 1024 * GIB, Stage.INPUT)
    for name in ('client_path', 'source_path'):
        require(isinstance(value[name], str) and len(value[name]) <= 4096 and '\x00' not in value[name]
                and Path(value[name]).is_absolute(), Stage.INPUT)
    require(isinstance(value['tos_config_b64'], str) and len(value['tos_config_b64']) <= 4 * ((MAX_CONFIG + 2) // 3), Stage.INPUT)
    try:
        config = bytearray(base64.b64decode(value['tos_config_b64'], validate=True))
    except Exception:
        raise Failure(Stage.INPUT, Code.INVALID) from None
    require(0 < len(config) <= MAX_CONFIG and hashlib.sha256(config).hexdigest() == value['tos_config_sha256'], Stage.INPUT, Code.MISMATCH)
    return config


def read_envelope(stream):
    try:
        raw = stream.read(MAX_ENVELOPE + 1)
        require(len(raw) <= MAX_ENVELOPE, Stage.INPUT)
        value = json.loads(raw, object_pairs_hook=_pairs)
        config = validate_envelope(value)
        config[:] = b'\x00' * len(config)
        return value
    except Failure:
        raise
    except Exception:
        raise Failure(Stage.INPUT, Code.INVALID) from None


def _path(value):
    require(isinstance(value, str) and value and not value.startswith('/')
            and not any(char.isspace() or ord(char) < 32 or char in '\\*?[]{}' for char in value), Stage.SUBJECT)
    decoded = value
    for _ in range(4):
        require(not any(part in ('', '.', '..') for part in decoded.split('/'))
                and not any(char in '\\*?[]{}' or ord(char) < 32 for char in decoded), Stage.SUBJECT)
        next_value = unquote(decoded)
        require(next_value.count('/') == decoded.count('/'), Stage.SUBJECT)
        if next_value == decoded:
            return value
        decoded = next_value
    raise Failure(Stage.SUBJECT, Code.INVALID)


def _https(value, *, prefix=False):
    require(isinstance(value, str) and not any(char.isspace() or ord(char) < 32 for char in value), Stage.SUBJECT)
    parsed = urlsplit(value)
    host = parsed.hostname
    require(parsed.scheme == 'https' and host and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment and parsed.port in (None, 443), Stage.SUBJECT)
    host = host.lower().rstrip('.')
    require(host not in ('localhost', 'metadata.google.internal', 'metadata', 'instance-data')
            and not host.endswith(('.localhost', '.local', '.internal')), Stage.SUBJECT)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    require(address is None or address.is_global, Stage.SUBJECT)
    path = parsed.path.rstrip('/') if prefix else parsed.path
    if path:
        _path((path[1:] if path.startswith('/') else path))
    return parsed


def _tos_prefix(value):
    require(isinstance(value, str) and re.fullmatch(r'tos://[a-z0-9][a-z0-9-]{1,61}[a-z0-9]/[A-Za-z0-9/_-]+', value)
            and not value.endswith('/'), Stage.SUBJECT)
    _path(value.split('/', 3)[3])
    return value


def _package_name(kind, arch):
    return 'cnb-' + ('packages' if kind == 'dependencies' else 'images') + '-' + arch + '.tar.gz'


def _select_subject(manifest_bytes, binding, selector, source_sha256, source_size):
    require(isinstance(manifest_bytes, bytes) and 0 < len(manifest_bytes) <= MAX_MANIFEST, Stage.SUBJECT)
    require(isinstance(binding, dict) and set(binding) == BINDING_KEYS, Stage.SUBJECT)
    require(isinstance(binding['manifest_sha256'], str) and HEX.fullmatch(binding['manifest_sha256'])
            and hashlib.sha256(manifest_bytes).hexdigest() == binding['manifest_sha256'], Stage.SUBJECT, Code.MISMATCH)
    require(isinstance(binding['release'], str) and RELEASE.fullmatch(binding['release'])
            and isinstance(binding['snapshot'], str) and SNAPSHOT.fullmatch(binding['snapshot']), Stage.SUBJECT)
    _tos_prefix(binding['tos_prefix'])
    _https(binding['public_base'], prefix=True)
    require(not binding['public_base'].endswith('/'), Stage.SUBJECT)
    manifest = json.loads(manifest_bytes, object_pairs_hook=_pairs)
    require(isinstance(manifest, dict) and type(manifest.get('schema_version')) is int and manifest['schema_version'] == 1
            and manifest.get('release') == binding['release'] and manifest.get('snapshot') == binding['snapshot'], Stage.SUBJECT)
    public = binding['public_base'] + '/releases/' + binding['snapshot']
    destination = binding['tos_prefix'] + '/releases/' + binding['snapshot']
    require(manifest.get('dependency_mirror') == public + '/dependencies', Stage.SUBJECT)
    require(isinstance(manifest.get('artifacts'), list) and isinstance(manifest.get('packages', []), list)
            and isinstance(manifest.get('buildpacks'), list) and isinstance(manifest.get('languages'), dict)
            and isinstance(manifest.get('nginx_buildpack_version'), str), Stage.SUBJECT)
    require(isinstance(source_sha256, str) and HEX.fullmatch(source_sha256)
            and type(source_size) is int and 0 < source_size <= 1024 * GIB, Stage.SUBJECT)
    require(isinstance(selector, dict), Stage.SUBJECT)
    kind = selector.get('kind')
    if kind in ('dependencies', 'images'):
        require(set(selector) == {'kind', 'architecture'} and (kind, selector.get('architecture')) in PACKAGE_SELECTORS, Stage.SUBJECT)
        rows = {}
        for row in manifest.get('packages', []):
            require(isinstance(row, dict), Stage.SUBJECT)
            pair = row.get('kind'), row.get('architecture')
            require(pair in PACKAGE_SELECTORS and pair not in rows, Stage.SUBJECT)
            name = _package_name(*pair)
            checksum = row.get('sha256')
            require(row.get('name') == name and isinstance(checksum, str) and HEX.fullmatch(checksum)
                    and type(row.get('size')) is int and row['size'] > 0
                    and row.get('url') == public + '/packages/' + checksum + '/' + name, Stage.SUBJECT)
            rows[pair] = row
        row = rows.get((kind, selector['architecture']))
        require(row is not None and row['sha256'] == source_sha256 and row['size'] == source_size, Stage.SUBJECT, Code.MISMATCH)
        suffix = '/packages/' + source_sha256 + '/' + row['name']
        return {'kind': kind, 'architecture': selector['architecture'], 'name': row['name'],
                'destination': destination + suffix, 'url': public + suffix}
    if kind == 'raw':
        require(set(selector) == {'kind', 'path'}, Stage.SUBJECT)
        path = _path(selector['path'])
        rows = {}
        for row in manifest['artifacts']:
            require(isinstance(row, dict), Stage.SUBJECT)
            current = _path(row.get('path'))
            require(current not in rows, Stage.SUBJECT)
            parsed = _https(row.get('uri'))
            arches = row.get('architectures')
            require((parsed.path[1:] if parsed.path.startswith('/') else parsed.path) == current and isinstance(arches, list) and arches
                    and all(arch in ('amd64', 'arm64') for arch in arches) and len(set(arches)) == len(arches), Stage.SUBJECT)
            for field in ('id', 'version', 'buildpack'):
                require(isinstance(row.get(field), str) and row[field].strip(), Stage.SUBJECT)
            rows[current] = row
        row = rows.get(path)
        require(row is not None and row.get('sha256') == source_sha256
                and ('size' not in row or type(row['size']) is int and row['size'] == source_size), Stage.SUBJECT, Code.MISMATCH)
        suffix = '/dependencies/' + path
        return {'kind': kind, 'name': PurePosixPath(path).name, 'path': path,
                'destination': destination + suffix, 'url': public + suffix}
    if kind == 'metadata':
        require(set(selector) == {'kind', 'name'} and selector['name'] in ('cnb-release.json', 'cnb-release.json.sha256'), Stage.SUBJECT)
        # Use the existing release gate; this module cannot manufacture Ready.
        import buildkit_proof
        buildkit_proof.verify_ready(manifest)
        for artifact in manifest['artifacts']:
            require(isinstance(artifact, dict) and isinstance(artifact.get('sha256'), str)
                    and HEX.fullmatch(artifact['sha256']), Stage.SUBJECT)
        require(len(manifest.get('packages', [])) == 3
                and {(row.get('kind'), row.get('architecture')) for row in manifest['packages']} == PACKAGE_SELECTORS, Stage.SUBJECT)
        if selector['name'] == 'cnb-release.json':
            expected = manifest_bytes
        else:
            expected = (binding['manifest_sha256'] + '  cnb-release.json\n').encode('ascii')
        require(source_sha256 == hashlib.sha256(expected).hexdigest() and source_size == len(expected), Stage.SUBJECT, Code.MISMATCH)
        suffix = '/manifests/' + binding['manifest_sha256'] + '/' + selector['name']
        return {'kind': kind, 'name': selector['name'], 'destination': destination + suffix, 'url': public + suffix}
    if kind == 'resource_receipt':
        require(set(selector) == {'kind', 'name'} and selector['name'] == 'raw-resources.json'
                and source_size <= MAX_MANIFEST, Stage.SUBJECT)
        # Main validates the complete explicit resource catalog before invoking us.
        suffix = '/resources/' + source_sha256 + '/raw-resources.json'
        return {'kind': kind, 'name': 'raw-resources.json', 'destination': destination + suffix, 'url': public + suffix}
    raise Failure(Stage.SUBJECT, Code.INVALID)


def select_subject(manifest_bytes, binding, selector, *, source_sha256, source_size):
    """Derive one immutable target; no destination or wildcard input is accepted."""
    try:
        return _select_subject(manifest_bytes, binding, selector, source_sha256, source_size)
    except Failure:
        raise
    except Exception:
        raise Failure(Stage.SUBJECT, Code.INVALID) from None


def require_memory_platform():
    require(platform.system() == 'Linux' and platform.machine().lower() in ('x86_64', 'amd64', 'aarch64', 'arm64')
            and hasattr(os, 'memfd_create') and Path('/proc/self/fd').is_dir(), Stage.MEMORY, Code.UNVERIFIED)


def require_linux():
    require_memory_platform()
    require(platform.machine().lower() in ('x86_64', 'amd64'), Stage.MEMORY, Code.UNVERIFIED)


@contextlib.contextmanager
def MemoryConfig(data):
    require_memory_platform()
    descriptor = None
    try:
        descriptor = os.memfd_create('cnb-tos-config', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        os.fchmod(descriptor, 0o600)
        view = memoryview(data)
        while view:
            count = os.write(descriptor, view)
            require(count > 0, Stage.MEMORY, Code.IO)
            view = view[count:]
        os.lseek(descriptor, 0, os.SEEK_SET)
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        yield '/proc/%d/fd/%d' % (os.getpid(), descriptor)
    except Failure:
        raise
    except Exception:
        raise Failure(Stage.MEMORY, Code.IO) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextlib.contextmanager
def _session():
    # Reject nesting before changing the caller's existing deadline.
    require(not signal.getitimer(signal.ITIMER_REAL)[0], Stage.SESSION)
    old = {}
    def stop(number, frame):
        raise Failure(Stage.SESSION, Code.TIMEOUT if number == signal.SIGALRM else Code.INTERRUPTED)
    try:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
            old[number] = signal.getsignal(number)
            signal.signal(number, stop)
        signal.setitimer(signal.ITIMER_REAL, OVERALL_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for number, handler in old.items():
            signal.signal(number, handler)


_CHILD_UMASK = sys.version_info >= (3, 9)


class ProcessRunner:
    """Bounded captured output; no raw tool data is ever printed or in errors."""
    def __call__(self, argv, *, timeout, cwd, guard=None):
        child = None
        selector = selectors.DefaultSelector()
        streams = {'stdout': bytearray(), 'stderr': bytearray()}
        truncated = False
        start = time.monotonic()
        environment = {'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C',
                       'TMPDIR': str(cwd or '/proc/self/fd')}
        try:
            # Python 3.8 lacks Popen(umask=). Tighten the parent only for
            # process creation, then restore it even if spawn fails.
            previous_umask = None if _CHILD_UMASK else os.umask(0o077)
            try:
                child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, cwd=cwd, env=environment,
                                         close_fds=True, start_new_session=True,
                                         **({'umask': 0o077} if _CHILD_UMASK else {}))
            finally:
                if previous_umask is not None: os.umask(previous_umask)
            for name in streams:
                pipe = getattr(child, name)
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            while selector.get_map() or child.poll() is None:
                if time.monotonic() - start >= timeout:
                    raise Failure(Stage.SESSION, Code.TIMEOUT)
                if guard:
                    guard()
                for key, _ in selector.select(.1):
                    try:
                        data = os.read(key.fileobj.fileno(), 64 * 1024)
                    except BlockingIOError:
                        continue
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    saved = streams[key.data]
                    remaining = MAX_TOOL_OUTPUT - len(saved)
                    saved.extend(data[:remaining])
                    truncated |= len(data) > remaining
            return Completed(child.wait(timeout=1), bytes(streams['stdout']), bytes(streams['stderr']), truncated)
        except Failure:
            raise
        except Exception:
            raise Failure(Stage.SESSION, Code.TOOL) from None
        finally:
            selector.close()
            if child is not None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
                child.stdout.close()
                child.stderr.close()


# Preserves the production _tos_stat_is_missing semantics. Exit 6 alone, a URL
# containing 404, NoSuchBucket and any mixed/auth status never authorize a write.
def stat_is_missing(result):
    if result.returncode != 6 or result.truncated:
        return False
    def text(value):
        if value is None:
            return ''
        return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else str(value)
    message = text(result.stdout) + '\n' + text(result.stderr)
    statuses = re.findall(
        r'(?i)(?:^|(?<=[\s{,]))(?:http(?:\s+(?:status(?:\s*code)?|code))?|status(?:\s*code)?)'
        r'\s*(?:[:=\[]\s*|\s+)([1-5][0-9]{2})(?![0-9])', message)
    statuses += re.findall(r'(?im)^\s*HTTP/[0-9](?:\.[0-9])?\s+([1-5][0-9]{2})(?![0-9])', message)
    if not statuses or set(statuses) != {'404'}:
        return False
    codes = re.findall(
        r'(?i)(?<![\w/])["\']?(?:error\s*code|code)["\']?\s*'
        r'(?:[:=]\s*|\[\s*)["\']?([a-z][a-z0-9]+)', message)
    return all(code.lower() in ('nosuchkey', 'notfound') for code in codes)


def _regular(path, stage, *, executable=False):
    path = Path(path)
    require(not any(parent.is_symlink() for parent in (path, *path.parents)), stage)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_CLOEXEC
    descriptor = os.open(path, flags)
    info = os.fstat(descriptor)
    if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022
            and (not executable or info.st_mode & stat.S_IXUSR)):
        os.close(descriptor)
        raise Failure(stage, Code.IDENTITY)
    return descriptor


def _identity(descriptor):
    value = os.fstat(descriptor)
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _hash(descriptor):
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        chunk = os.read(descriptor, CHUNK)
        if not chunk:
            break
        digest.update(chunk)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return digest.hexdigest()


def _check_file(descriptor, path, expected, identity, stage):
    current = os.stat(path, follow_symlinks=False)
    require((current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) == identity
            and _identity(descriptor) == identity and _hash(descriptor) == expected, stage, Code.MISMATCH)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Failure(Stage.PUBLIC_READBACK, Code.IO)


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        require(addresses and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses),
                Stage.PUBLIC_READBACK, Code.IO)
        for family, socktype, protocol, _, address in addresses:
            candidate = socket.socket(family, socktype, protocol)
            try:
                candidate.settimeout(self.timeout)
                candidate.connect(address)
                self.sock = self._context.wrap_socket(candidate, server_hostname=self.host)
                return
            except OSError:
                candidate.close()
        raise Failure(Stage.PUBLIC_READBACK, Code.IO)


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_PublicHTTPSConnection, request, context=ssl.create_default_context())


def _public_open(request, *, timeout):
    return build_opener(ProxyHandler({}), _PublicHTTPSHandler(), _NoRedirect).open(request, timeout=timeout)


def _default_public_open(request,*,timeout,size):
    # The low-level _public_open remains one guarded HTTPS request, used by the
    # range transport itself. Delay this import to preserve bootstrap ordering.
    import remote_storage_ranges
    return remote_storage_ranges.open_public(request,timeout=timeout,max_bytes=size,expected_size=size)


def _stream_verify(stream, checksum, size):
    actual, count = hashlib.sha256(), 0
    while True:
        chunk = stream.read(min(CHUNK, size - count + 1))
        if not chunk:
            break
        count += len(chunk)
        require(count <= size, Stage.PUBLIC_READBACK, Code.MISMATCH)
        actual.update(chunk)
    require(count == size and actual.hexdigest() == checksum, Stage.PUBLIC_READBACK, Code.MISMATCH)


def _owned_sdk_scope(envelope, selected, namespace_dir):
    """Only a caller-leased, task-private derived SDK archive may be evicted."""
    import namespace as owned_namespace
    import server_archive
    try:
        root=Path(namespace_dir);source=Path(envelope['source_path'])
        server_archive._private_directory(root);server_archive._held_lock(root)
        require(selected['kind']=='dependencies' and source.name==selected['name']
                and source.parent.name=='dependencies-'+selected['architecture']
                and source.parent.parent.parent==root/'staging',Stage.SOURCE,Code.IDENTITY)
        server_archive._private_directory(source.parent)
        context_path=owned_namespace.regular(source.parent.parent/'context.json',65536)
        context=owned_namespace.context(json.loads(context_path.read_bytes()))
        require(source.parent.parent.name==context['run_id']+'.'+str(context['attempt'])
                and context['release']==envelope['binding']['release'] and context['snapshot']==envelope['binding']['snapshot'],Stage.SOURCE,Code.IDENTITY)
    except Failure:
        raise
    except Exception:
        raise Failure(Stage.SOURCE,Code.IDENTITY) from None


def upload(envelope, manifest_bytes, *, verified_memfd_client_sha256=None, runner=None, public_open=None, memory_factory=None,
           owned_archive_namespace=None):
    """Verify immutable bytes; optional SDK mode keeps only one full local archive.

    The owned mode closes/unlinks only a derived archive in its leased SDK scope
    after successful Put (or selecting an existing immutable target). It restores
    the exact file from the complete authenticated readback before public SHA
    verification. A missing local source can only restore an existing target.
    """
    runner=runner or ProcessRunner();public_open=public_open or (lambda request,timeout:_default_public_open(request,timeout=timeout,size=envelope['source_size']));memory_factory=memory_factory or MemoryConfig
    descriptors=[];config=None;active_stage=Stage.INPUT
    single=owned_archive_namespace is not None;source=None;source_was_present=False;released=False
    try:
        with _session():
            config=validate_envelope(envelope)
            selected=select_subject(manifest_bytes,envelope['binding'],envelope['subject'],source_sha256=envelope['source_sha256'],source_size=envelope['source_size'])
            require_linux()
            require(isinstance(verified_memfd_client_sha256,str)and HEX.fullmatch(verified_memfd_client_sha256)
                    and verified_memfd_client_sha256==envelope['client_sha256'],Stage.MEMORY,Code.UNVERIFIED)
            if single:_owned_sdk_scope(envelope,selected,owned_archive_namespace)
            active_stage=Stage.CLIENT
            client=_regular(envelope['client_path'],active_stage,executable=True);descriptors.append(client);client_identity=_identity(client)
            require(client_identity[2]<=256*1024*1024 and _hash(client)==envelope['client_sha256'],active_stage,Code.MISMATCH)
            header=os.read(client,64);os.lseek(client,0,os.SEEK_SET)
            require(len(header)==64 and header[:6]==b'\x7fELF\x02\x01'and struct.unpack_from('<H',header,18)[0]==62,active_stage,Code.IDENTITY)
            active_stage=Stage.SOURCE;path=Path(envelope['source_path']);source_mode=0o400
            if path.exists()or path.is_symlink()or not single:
                source=_regular(path,active_stage);descriptors.append(source);source_identity=_identity(source);source_was_present=True
                require(source_identity[2]==envelope['source_size']and _hash(source)==envelope['source_sha256'],active_stage,Code.MISMATCH)
                if single:require(os.fstat(source).st_nlink==1,active_stage,Code.IDENTITY)
                source_mode=stat.S_IMODE(os.fstat(source).st_mode)
            active_stage=Stage.DISK;size=envelope['source_size'];checksum=envelope['source_sha256'];parent=path.parent
            minimum=(size if single else 2*size)+GIB
            extra=GIB if single and source_was_present else size+GIB
            require(envelope['disk_budget_bytes']>=minimum and shutil.disk_usage(parent).free>=extra,active_stage)
            destination,url=selected['destination'],selected['url'];active_stage=Stage.MEMORY
            with tempfile.TemporaryDirectory(prefix='cnb-tos-readback-',dir=parent)as temporary:
                os.chmod(temporary,0o700)
                with memory_factory(config)as config_path:
                    config[:]=b'\x00'*len(config);option='-conf='+config_path
                    def call(stage,arguments,guard=None):
                        _check_file(client,envelope['client_path'],envelope['client_sha256'],client_identity,Stage.CLIENT)
                        try:return runner([envelope['client_path'],*arguments,option],timeout=COMMAND_SECONDS,cwd=temporary,guard=guard)
                        except Failure as error:raise Failure(stage,error.code)from None
                        except Exception:raise Failure(stage,Code.TOOL)from None
                    result=call(Stage.STAT,['stat',destination]);created=result.returncode!=0
                    if created:
                        require(stat_is_missing(result),Stage.STAT,Code.TOOL)
                        require(source is not None,Stage.SOURCE,Code.UNVERIFIED)
                        _check_file(source,path,checksum,source_identity,Stage.SOURCE)
                        result=call(Stage.UPLOAD,['cp',str(path),destination,'-vchecksum'])
                        require(result.returncode==0,Stage.UPLOAD,Code.TOOL)
                    active_stage=Stage.SOURCE
                    if single and source is not None:
                        # Close the last parent descriptor before unlinking. An
                        # unlinked-but-open inode would still consume its bytes.
                        _check_file(source,path,checksum,source_identity,Stage.SOURCE)
                        require(os.fstat(source).st_nlink==1,Stage.SOURCE,Code.IDENTITY)
                        os.close(source);descriptors.remove(source);source=None;path.unlink();released=True
                    readback=Path(temporary)/'readback'
                    def budget_guard():
                        require(shutil.disk_usage(parent).free>=GIB,Stage.DISK,Code.IO)
                        total=0
                        for folder,dirs,files in os.walk(temporary,followlinks=False):
                            for name in dirs:require(not(Path(folder)/name).is_symlink(),Stage.AUTH_READBACK,Code.IO)
                            for name in files:
                                item=Path(folder)/name;require(not item.is_symlink(),Stage.AUTH_READBACK,Code.IO);total+=item.stat().st_size
                                require(total<=size+16*MAX_TOOL_OUTPUT,Stage.AUTH_READBACK,Code.MISMATCH)
                    active_stage=Stage.AUTH_READBACK
                    result=call(Stage.AUTH_READBACK,['cp',destination,str(readback),'-vchecksum'],budget_guard)
                    require(result.returncode==0,Stage.AUTH_READBACK,Code.TOOL)
                    downloaded=_regular(readback,Stage.AUTH_READBACK);descriptors.append(downloaded)
                    require(os.fstat(downloaded).st_size==size and _hash(downloaded)==checksum,Stage.AUTH_READBACK,Code.MISMATCH)
                    if single:
                        require(not path.exists()and not path.is_symlink(),Stage.SOURCE,Code.IDENTITY)
                        os.fchmod(downloaded,source_mode);os.rename(readback,path)
                        source=downloaded;source_identity=_identity(source)
                    active_stage=Stage.PUBLIC_READBACK
                    with public_open(Request(url,headers={'Accept-Encoding':'identity'}),timeout=60)as response:_stream_verify(response,checksum,size)
                    _check_file(source,path,checksum,source_identity,Stage.SOURCE)
                os.close(descriptors.pop())
            result={'schema_version':1,'ok':True,'binding':dict(envelope['binding']),'subject':dict(envelope['subject']),
                    'state':'created'if created else'reused','sha256':checksum,'size':size,'destination':destination,'url':url,
                    'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
            if single:result.update(single_archive_lifecycle=True,owned_archive_restored=True,
                source_released_after_put=released and created,source_evicted_for_readback=released,restored_from_existing_object=not source_was_present)
            return result
    except Failure:
        raise
    except Exception:
        raise Failure(active_stage,Code.IO)from None
    finally:
        if config is not None:config[:]=b'\x00'*len(config)
        for descriptor in descriptors:os.close(descriptor)


def probe(envelope, manifest_bytes, *, runner=None, memory_factory=None):
    """Read-only live gate: stat known existing object; no object-byte claim."""
    runner, memory_factory = runner or ProcessRunner(), memory_factory or MemoryConfig
    descriptor, config = None, None
    stage = Stage.INPUT
    try:
        with _session():
            config = validate_envelope(envelope)
            selected = select_subject(manifest_bytes, envelope['binding'], envelope['subject'],
                                      source_sha256=envelope['source_sha256'], source_size=envelope['source_size'])
            require_linux()
            stage = Stage.CLIENT
            descriptor = _regular(envelope['client_path'], stage, executable=True)
            identity = _identity(descriptor)
            require(identity[2] <= 256 * 1024 * 1024 and _hash(descriptor) == envelope['client_sha256'], stage, Code.MISMATCH)
            header = os.read(descriptor, 64); os.lseek(descriptor, 0, os.SEEK_SET)
            require(len(header) == 64 and header[:6] == b'\x7fELF\x02\x01' and struct.unpack_from('<H', header, 18)[0] == 62, stage, Code.IDENTITY)
            stage = Stage.MEMORY
            with tempfile.TemporaryDirectory(prefix='cnb-tos-probe-') as temporary:
                os.chmod(temporary, 0o700)
                with memory_factory(config) as path:
                    config[:] = b'\x00' * len(config)
                    stage = Stage.STAT
                    try:
                        result = runner([envelope['client_path'], 'stat', selected['destination'], '-conf=' + path],
                                        timeout=60, cwd=temporary)
                    except Failure as error:
                        raise Failure(stage, error.code) from None
                    require(result.returncode == 0, stage, Code.TOOL)
                    _check_file(descriptor, envelope['client_path'], envelope['client_sha256'], identity, Stage.CLIENT)
            return {'schema_version': 1, 'ok': True, 'client_sha256': envelope['client_sha256'],
                    'memfd_config_read_accepted': True, 'stat_succeeded': True,
                    'object_integrity_verified': False}
    except Failure:
        raise
    except Exception:
        raise Failure(stage, Code.IO) from None
    finally:
        if config is not None:
            config[:] = b'\x00' * len(config)
        if descriptor is not None:
            os.close(descriptor)




def copy_verified(envelope, manifest_bytes, source_url, *, verified_memfd_client_sha256=None,
                  runner=None, public_open=None, memory_factory=None):
    """Copy an explicit old raw TOS object server-side, never re-upload its bytes.

    Official cp cloud_url cloud_url semantics:
    https://docs.volcengine.com/docs/torch-object-storage/copy-object-scp?lang=zh
    The existing immutable destination checks and complete readbacks stay in upload.
    """
    selected = select_subject(manifest_bytes, envelope['binding'], envelope['subject'],
                              source_sha256=envelope['source_sha256'], source_size=envelope['source_size'])
    require(selected['kind'] == 'raw', Stage.SUBJECT)
    public = envelope['binding']['public_base']
    _https(source_url)
    require(source_url.startswith(public + '/') and source_url != selected['url']
            and source_url.endswith('/' + selected['path']), Stage.SUBJECT)
    relative = source_url[len(public):]
    _path((relative[1:] if relative.startswith('/') else relative))
    origin = envelope['binding']['tos_prefix'] + relative
    base_runner = runner or ProcessRunner()
    copied = False
    source_verified = False
    def copy_runner(argv, **kwargs):
        nonlocal copied, source_verified
        if len(argv) >= 5 and argv[1] == 'cp' and argv[2] == envelope['source_path'] and argv[3] == selected['destination']:
            option = argv[-1]; check = Path(kwargs['cwd']) / 'copy-source-readback'
            try:
                result = base_runner([argv[0], 'cp', origin, str(check), '-vchecksum', option], **kwargs)
                require(result.returncode == 0, Stage.AUTH_READBACK, Code.TOOL)
                descriptor = _regular(check, Stage.AUTH_READBACK)
                try:
                    require(os.fstat(descriptor).st_size == envelope['source_size']
                            and _hash(descriptor) == envelope['source_sha256'], Stage.AUTH_READBACK, Code.MISMATCH)
                finally: os.close(descriptor)
                source_verified = True
            finally: check.unlink(missing_ok=True)
            # No -pipe: this is the documented provider-side object-to-object copy.
            result = base_runner([argv[0], 'cp', origin, selected['destination'], option], **kwargs)
            require(result.returncode == 0, Stage.UPLOAD, Code.TOOL)
            copied = True
            return result
        return base_runner(argv, **kwargs)
    result = upload(envelope, manifest_bytes, verified_memfd_client_sha256=verified_memfd_client_sha256,
                    runner=copy_runner, public_open=public_open, memory_factory=memory_factory)
    result['server_side_copy'] = copied
    result['authenticated_whole_source_verified'] = source_verified if copied else None
    result['source_url'] = source_url
    return result

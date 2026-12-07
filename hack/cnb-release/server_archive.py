"""Build one exact dependency SDK archive under a caller-held namespace lease.

The caller keeps pack_lock held across archive construction, verified upload and
its own final-archive cleanup. No network, bucket enumeration, source execution,
shared-cache deletion, or Ready evidence is performed here. Resource providers
receive one freshly allocated path and must return only that owned regular file.
"""
import contextlib
import copy
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile
import time

import inventory

GIB = 1024 ** 3
MAX_MANIFEST = 8 * 1024 * 1024
DISK_BUDGET = 32 * GIB
LOCK_NAME = '.cnb-pack.lock'
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
RELEASE = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+-release\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')
_LOCKS = {}


class ArchiveError(ValueError):
    def __init__(self, stage, code=1):
        self.stage, self.code = stage, code
        super().__init__('dependency archive failed (stage=%d, code=%d)' % (stage, code))


def _require(condition, stage, code=1):
    if not condition:
        raise ArchiveError(stage, code)


def _absolute(path):
    path = Path(path)
    _require(path.is_absolute() and '..' not in path.parts, 10)
    _require(not any(item.is_symlink() for item in (path, *path.parents)), 10)
    return path


def _private_directory(path):
    path = _absolute(path)
    value = path.lstat()
    _require(stat.S_ISDIR(value.st_mode) and value.st_uid == os.geteuid()
             and stat.S_IMODE(value.st_mode) == 0o700, 10)
    return path


def _identity(value):
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _disk(path, minimum=GIB):
    _require(shutil.disk_usage(path).free >= minimum, 30)


@contextlib.contextmanager
def pack_lock(namespace_dir, *, timeout_seconds=3600, minimum_free_bytes=GIB):
    """One fixed cross-process lease shared by AMD/ARM dependencies and images."""
    descriptor = None
    registered = False
    entered = False
    key = None
    try:
        namespace = _private_directory(namespace_dir)
        key = str(namespace)
        _require(key not in _LOCKS, 20)
        _require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds)
                 and 0 <= timeout_seconds <= 86400 and type(minimum_free_bytes) is int
                 and minimum_free_bytes >= GIB, 20)
        lock = namespace / LOCK_NAME
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        info = os.fstat(descriptor)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1, 20)
        start = time.monotonic()
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                _require(time.monotonic() - start < timeout_seconds, 20, 2)
                time.sleep(min(.05, max(0, timeout_seconds - (time.monotonic() - start))))
        _private_directory(namespace)
        _require(_identity(lock.lstat()) == _identity(os.fstat(descriptor)), 20)
        _disk(namespace, minimum_free_bytes)
        _LOCKS[key] = (os.getpid(), descriptor)
        registered = True
        entered = True
        yield namespace
    except ArchiveError:
        raise
    except Exception:
        if entered:
            raise
        raise ArchiveError(20) from None
    finally:
        if registered:
            _LOCKS.pop(key, None)
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)


def _held_lock(namespace):
    value = _LOCKS.get(str(namespace))
    _require(value is not None and value[0] == os.getpid(), 20)
    info = os.fstat(value[1])
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
             and _identity(info) == _identity((namespace / LOCK_NAME).lstat()), 20)


def _inside(namespace, path):
    path = _absolute(path)
    _require(path != namespace and namespace in path.parents, 10)
    return path


def _pairs(values):
    result = {}
    for key, value in values:
        _require(key not in result, 10)
        result[key] = value
    return result


def _manifest(raw, expected, architecture, public_base):
    _require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_MANIFEST
             and isinstance(expected, str) and SHA256.fullmatch(expected)
             and hashlib.sha256(raw).hexdigest() == expected, 10)
    manifest = json.loads(raw, object_pairs_hook=_pairs)
    inventory.validate_manifest(manifest)
    _require(architecture in ('amd64', 'arm64') and isinstance(manifest.get('release'), str)
             and RELEASE.fullmatch(manifest['release']) and isinstance(manifest.get('snapshot'), str)
             and SNAPSHOT.fullmatch(manifest['snapshot']), 10)
    mirror = manifest.get('dependency_mirror', '')
    inventory._uri(mirror, prefix=True)
    suffix = '/releases/' + manifest['snapshot'] + '/dependencies'
    _require(mirror.endswith(suffix), 10)
    public = mirror[:-len(suffix)]
    inventory._uri(public, prefix=True)
    _require(public_base is None or public_base == public, 10)
    selected = sorted((copy.deepcopy(row) for row in manifest['artifacts']
                       if architecture in row['architectures']), key=lambda row: row['path'])
    _require(selected, 10)
    return manifest, selected, public


def _resource_path(resources, relative):
    current = resources
    parts = inventory._path(relative).split('/')
    for component in parts[:-1]:
        current = current / component
        current.mkdir(mode=0o700, exist_ok=True)
        _private_directory(current)
    target = current / parts[-1]
    _require(not target.exists() and not target.is_symlink(), 40)
    return target


def _one_resource(resources, expected):
    allowed_directories = {resources, expected.parent, *expected.parent.parents}
    for root, directories, files in os.walk(resources, followlinks=False):
        directory = Path(root)
        _private_directory(directory)
        _require(directory in allowed_directories, 40)
        for name in directories:
            _require(not (directory / name).is_symlink(), 40)
        for name in files:
            _require(directory / name == expected, 40)
    _absolute(expected)
    descriptor = os.open(expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(descriptor)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                 and not info.st_mode & 0o022, 40)
        return descriptor, info
    except BaseException:
        os.close(descriptor)
        raise


def _completed(original, completed):
    _require(isinstance(completed, dict) and isinstance(completed.get('sha256'), str)
             and SHA256.fullmatch(completed['sha256']), 40)
    expected = copy.deepcopy(original)
    if not expected['sha256']:
        expected['sha256'] = completed['sha256']
    _require(completed == expected, 40)
    return copy.deepcopy(completed)


def _verify_stream(stream, checksums):
    hashes = {name: hashlib.new(name) for name in set(checksums) | {'sha256'}}
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        for digest in hashes.values():
            digest.update(chunk)
    _require(all(hashes[name].hexdigest() == value for name, value in checksums.items()), 50)
    stream.seek(0)
    return hashes['sha256'].hexdigest()


def _release_resource(resources, expected, identity):
    _require(_identity(expected.lstat()) == identity, 50)
    expected.unlink()
    current = expected.parent
    while current != resources:
        current.rmdir()
        current = current.parent


def _file_hash(path):
    with path.open('rb') as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def archive_dependencies(manifest_bytes, architecture, output_path, *, manifest_sha256,
                         resource_provider, namespace_dir, public_base=None, disk_budget_bytes=DISK_BUDGET):
    """Return the existing package-part schema, without publishing or Ready proof.

    Requires an already held pack_lock(namespace_dir). The caller retains that
    lease across remote_storage.upload and owned final-archive cleanup. Provider
    (artifact_copy, expected_path) returns (completedArtifact, expected_path).
    Only a pending sha256 may complete; every original checksum is rechecked.
    """
    published = None
    published_inode = None
    success = False
    try:
        namespace = _private_directory(namespace_dir)
        _held_lock(namespace)
        manifest, selected, public = _manifest(manifest_bytes, manifest_sha256, architecture, public_base)
        _require(callable(resource_provider) and type(disk_budget_bytes) is int
                 and GIB < disk_budget_bytes <= DISK_BUDGET, 10)
        output = _inside(namespace, output_path)
        _require(output.name == 'cnb-packages-' + architecture + '.tar.gz'
                 and not output.exists() and not output.is_symlink(), 10)
        _private_directory(output.parent)
        _disk(output.parent)
        verified = []
        with tempfile.TemporaryDirectory(prefix='.cnb-sdk-', dir=output.parent) as temporary:
            stage = Path(temporary); stage.chmod(0o700)
            resources = stage / 'resources'; resources.mkdir(mode=0o700)
            archive_path = stage / 'archive.tmp'
            with archive_path.open('xb') as raw:
                with gzip.GzipFile(fileobj=raw, filename='', mode='wb', mtime=0) as compressed:
                    with tarfile.open(fileobj=compressed, mode='w', format=tarfile.PAX_FORMAT) as target:
                        for original in selected:
                            _held_lock(namespace)
                            _disk(output.parent)
                            expected = _resource_path(resources, original['path'])
                            result = resource_provider(copy.deepcopy(original), expected)
                            _require(isinstance(result, (tuple, list)) and len(result) == 2, 40)
                            completed, local_path = result
                            _require(isinstance(local_path, (str, os.PathLike)) and Path(local_path) == expected, 40)
                            completed = _completed(original, completed)
                            descriptor, info = _one_resource(resources, expected)
                            identity = _identity(info)
                            with os.fdopen(descriptor, 'rb') as source:
                                # Incoming source is already on disk; leave space for its
                                # maximum compressed output expansion plus one GiB reserve.
                                overhead = 65536 + info.st_size // 1000
                                _require(info.st_size > 0 and raw.tell() + 2 * info.st_size + GIB + overhead <= disk_budget_bytes, 30)
                                _disk(output.parent, info.st_size + GIB + overhead)
                                checksums = inventory._checksums(completed, require_complete=True)
                                _require(_verify_stream(source, checksums) == completed['sha256'], 50)
                                reader = inventory._HashingReader(source)
                                member = tarfile.TarInfo(completed['path']); member.mode = 0o644; member.size = info.st_size
                                target.addfile(member, reader)
                                _require(not reader.read(1) and reader.digest.hexdigest() == completed['sha256']
                                         and _identity(os.fstat(source.fileno())) == identity, 50)
                            _release_resource(resources, expected, identity)
                            verified.append(completed)
                        bundled = copy.deepcopy(manifest)
                        bundled['artifacts'] = [{**row, 'architectures': [architecture]} for row in verified]
                        bundled['buildpacks'] = [row for row in manifest['buildpacks'] if row['arch'] == architecture]
                        inventory.validate_manifest(bundled, require_complete=True)
                        serialized = (json.dumps(bundled, sort_keys=True, separators=(',', ':')) + '\n').encode()
                        _require(len(serialized) <= MAX_MANIFEST, 60)
                        _disk(output.parent, len(serialized) + GIB)
                        member = tarfile.TarInfo('manifest.json'); member.mode = 0o644; member.size = len(serialized)
                        target.addfile(member, io.BytesIO(serialized))
                raw.flush(); os.fsync(raw.fileno())
            _held_lock(namespace)
            _disk(output.parent)
            # Atomic no-replace publication; an existing archive is never overwritten.
            source_info = archive_path.lstat()
            published_inode = source_info.st_dev, source_info.st_ino
            os.link(archive_path, output, follow_symlinks=False)
            published = output
            archive_path.unlink()
            output.chmod(0o400)
        checksum = _file_hash(output)
        success = True
        return {'base_manifest_sha256': manifest_sha256, 'artifacts': verified,
                'package': {'name': output.name, 'architecture': architecture, 'kind': 'dependencies',
                            'sha256': checksum, 'size': output.stat().st_size,
                            'url': public + '/releases/' + manifest['snapshot'] + '/packages/' + checksum + '/' + output.name}}
    except ArchiveError:
        raise
    except Exception:
        raise ArchiveError(60) from None
    finally:
        if not success and published is not None:
            try:
                info = published.lstat()
                if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                        and (info.st_dev, info.st_ino) == published_inode):
                    published.unlink()
            except OSError:
                pass

"""Receive bounded GitHub ZIP ranges under the existing live COMMON reservation.

No API credentials, redirect following, URL logging, cloud permissions, or package
publication. Only SHA-addressed public files from an exact task-bound batch enter CAS.
"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import functools
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import namespace
import ssh_receiver

MAX_BATCH = 512 * 1024**2
MAX_ZIP = MAX_BATCH + 128 * 1024
MAX_FILES = 128
MAX_BATCHES = 1024
RESERVE = 1024**3
MIN_DEADLINE = 900
MAX_DEADLINE = 2400
LAUNCH_WINDOW_MS = 45000
HEX = re.compile(r'[0-9a-f]{64}\Z')


PHASES = frozenset(('input','lease','disk','deadline','range_response','range_request','zip_sha256',
                    'zip_members','file_sha256','prefix_sha256','source','artifact_identity','upload','receipt','budget','artifact_capacity','url_window','internal'))


class Failure(ValueError):
    def __init__(self, phase):
        self.phase = phase if phase in PHASES else 'internal'
        super().__init__('artifact_handoff_failed:'+self.phase)

    def record(self):
        return {'stage':'artifact_handoff_failed','phase':self.phase,'exit_code':2}


def require(ok, phase='input'):
    if not ok:
        raise Failure(phase)


def guarded(phase):
    """Expose fixed reason labels while discarding exception text and request URLs."""
    def decorate(function):
        @functools.wraps(function)
        def call(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except Failure as error:
                if error.phase == 'input':
                    raise Failure(phase) from None
                raise
            except Exception:
                raise Failure(phase) from None
        return call
    return decorate


def sha(value):
    return hashlib.sha256(namespace.canonical(value)).hexdigest()


def validate_batch(batch):
    require(type(batch) is dict and set(batch) == {'schema_version','context','manifest_sha256',
            'transfer_plan_sha256','provenance_sha256','index','files','batch_sha256'})
    require(type(batch['schema_version']) is int and batch['schema_version'] == 1)
    namespace.context(batch['context'])
    require(all(isinstance(batch[k],str) and HEX.fullmatch(batch[k]) for k in
                ('manifest_sha256','transfer_plan_sha256','provenance_sha256','batch_sha256')))
    require(type(batch['index']) is int and 0 <= batch['index'] < MAX_BATCHES)
    require(type(batch['files']) is list and 0 < len(batch['files']) <= MAX_FILES)
    seen = set()
    for row in batch['files']:
        require(type(row) is dict and set(row) == {'path','sha256','size'})
        path, digest, size = row['path'], row['sha256'], row['size']
        require(isinstance(path,str) and path and str(PurePosixPath(path)) == path and not path.startswith('/')
                and '\\' not in path and '..' not in PurePosixPath(path).parts and len(path) <= 4096)
        require(isinstance(digest,str) and HEX.fullmatch(digest) and digest not in seen
                and type(size) is int and 0 < size <= MAX_BATCH)
        seen.add(digest)
    require(sum(r['size'] for r in batch['files']) <= MAX_BATCH)
    require(sha({k:v for k,v in batch.items() if k != 'batch_sha256'}) == batch['batch_sha256'])
    return batch


def validate(value):
    require(type(value) is dict and set(value) == {'schema_version','batch','reservation_id','url','url_issued_at_epoch_ms','zip_bytes','zip_sha256'})
    require(type(value['schema_version']) is int and value['schema_version'] == 2
            and type(value['url_issued_at_epoch_ms']) is int and value['url_issued_at_epoch_ms'] > 0)
    validate_batch(value['batch'])
    require(all(isinstance(value[k],str) and HEX.fullmatch(value[k]) for k in ('reservation_id','zip_sha256')))
    require(type(value['zip_bytes']) is int and 0 < value['zip_bytes'] <= MAX_ZIP)
    try:
        require(isinstance(value['url'],str) and len(value['url']) <= 8192 and not any(c.isspace() for c in value['url']))
        url = urllib.parse.urlsplit(value['url'])
        require(url.scheme == 'https' and url.hostname is not None and
                re.fullmatch(r'[a-z0-9][a-z0-9-]*[.]blob[.]core[.]windows[.]net',url.hostname)
                and url.port in (None,443) and not url.username and not url.password and not url.fragment and bool(url.query))
    except Exception:
        raise ValueError('bounded artifact handoff rejected') from None
    return value


def download_timeout(zip_bytes):
    require(type(zip_bytes) is int and 0 < zip_bytes <= MAX_ZIP)
    # 256 KiB/s is below the supplied 122115266-byte / 402.094s measured rate.
    return min(MAX_DEADLINE,max(MIN_DEADLINE,math.ceil(zip_bytes/(256*1024))+180))


def range_layout(size, width=4*1024**2, workers=32):
    require(type(size) is int and 0 < size <= MAX_ZIP and type(workers) is int and 1 <= workers <= 32
            and type(width) is int and 65536 <= width <= 32*1024**2)
    # Small tool ZIPs need useful connection parallelism too; keep the proven
    # 4 MiB layout for >=64 MiB payloads, and never queue a second request wave.
    preferred=65536 if width==4*1024**2 and size<64*1024**2 else width
    adaptive=max(preferred,math.ceil(size/(workers*65536))*65536)
    ranges=[(i,min(i+adaptive,size)-1) for i in range(0,size,adaptive)]
    require(0 < len(ranges) <= workers)
    return adaptive,ranges


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def lease_check(value, root):
    """Validate full context in addition to Store's live-PID/flock/file guards."""
    try:
        marker = namespace.regular(root.parent/'.cnb-transfer-reservation.json',2*1024**2)
    except OSError:
        raise Failure('lease') from None
    require(stat.S_IMODE(marker.stat().st_mode) == 0o600,'lease')
    record = json.loads(marker.read_bytes())
    batch = value['batch']
    require(record.get('reservation_id') == value['reservation_id'] and record.get('context') == batch['context']
            and record.get('manifest_sha256') == batch['manifest_sha256'] and isinstance(record.get('files'),dict)
            and type(record.get('reserve_bytes')) is int and record['reserve_bytes'] >= RESERVE,'lease')
    guard = ssh_receiver.Store(root,reservation=value['reservation_id'])
    try:
        for row in batch['files']:
            try:
                guard.reservation_allows(row['sha256'],row['size'])
            except (ValueError,OSError):
                raise Failure('lease') from None
    finally:
        guard.close()
    return record['reserve_bytes']


def fetch_ranges(value, archive, root, check, *, opener, width, workers, clock, started, wall_clock, timeout_seconds):
    size = value['zip_bytes']
    adaptive,ranges = range_layout(size,width,workers)
    last_launch_ms = 0
    def launch_check():
        nonlocal last_launch_ms
        age=round(wall_clock()*1000)-value['url_issued_at_epoch_ms']
        require(-5000 <= age < LAUNCH_WINDOW_MS,'url_window')
        with mutex:
            last_launch_ms=max(last_launch_ms,max(0,age))
    fd = os.open(archive,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
    attempts = 0
    mutex = threading.Lock()
    aborted = threading.Event()
    try:
        os.ftruncate(fd,size)
        def fetch(pair):
            nonlocal attempts
            first,last = pair
            for trial in range(3):
                require(not aborted.is_set());check()
                with mutex:
                    attempts += 1
                request = urllib.request.Request(value['url'],headers={'Accept-Encoding':'identity','Range':f'bytes={first}-{last}'})
                position = first
                launch_check()
                try:
                    with opener(request,timeout=min(45,max(.1,timeout_seconds-(clock()-started)))) as response:
                        require(response.status == 206 and response.headers.get('Content-Encoding','identity') == 'identity'
                                and response.headers.get('Content-Range') == f'bytes {first}-{last}/{size}'
                                and response.headers.get('Content-Length') == str(last-first+1),'range_response')
                        while body := response.read(min(1024**2,last-position+2)):
                            require(position+len(body) <= last+1 and not aborted.is_set(),'range_response');check()
                            view = memoryview(body)
                            while view:
                                written = os.pwrite(fd,view,position);require(written > 0)
                                position += written;view = view[written:]
                        require(position == last+1,'range_response')
                    return
                except urllib.error.HTTPError as error:
                    retry = error.code in (408,429,500,502,503,504)
                    error.close()
                    if not retry or trial == 2:
                        raise Failure('range_request') from None
                except (OSError,urllib.error.URLError):
                    if trial == 2:
                        raise Failure('range_request') from None
            raise ValueError('artifact retry limit reached')
        def guarded(pair):
            try:
                return fetch(pair)
            except BaseException:
                aborted.set();raise
        with ThreadPoolExecutor(max_workers=min(workers,len(ranges))) as pool:
            list(pool.map(guarded,ranges))
        os.fsync(fd)
    finally:
        os.close(fd)
    check()
    require(ssh_receiver.file_hash(archive) == value['zip_sha256'],'zip_sha256')
    return len(ranges), attempts, adaptive, last_launch_ms


def receive(value, root, *, opener=None, width=4*1024**2, workers=32, clock=time.monotonic, wall_clock=time.time):
    value = validate(value)
    require(type(width) is int and 65536 <= width <= 32*1024**2 and type(workers) is int and 1 <= workers <= 32)
    root = namespace.unlinked(root)
    require(root.name == 'cache' and root.parent.name == 'cnb-transfer')
    started = clock()
    timeout_seconds = download_timeout(value['zip_bytes'])
    reserve = lease_check(value,root)
    total = sum(row['size'] for row in value['batch']['files'])
    pending = total
    def check():
        require(clock()-started < timeout_seconds,'deadline')
        lease_check(value,root)
        require(shutil.disk_usage(root).free >= pending+reserve,'disk')
    check()
    require(shutil.disk_usage(root).free >= value['zip_bytes']+total+reserve,'disk')
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open
    with tempfile.TemporaryDirectory(prefix='artifact-pull-',dir=root) as work:
        archive = Path(work)/'payload.zip'
        count,attempts,adaptive,last_launch_ms = fetch_ranges(value,archive,root,check,opener=opener,width=width,workers=workers,clock=clock,started=started,wall_clock=wall_clock,timeout_seconds=timeout_seconds)
        downloaded = clock(); results = []
        expected = {row['sha256']:row['size'] for row in value['batch']['files']}
        with zipfile.ZipFile(archive) as zipped:
            members = zipped.infolist()
            require(len(members) == len(expected) and {m.filename for m in members} == set(expected),'zip_members')
            for member in members:
                mode = member.external_attr >> 16
                require(not member.is_dir() and not stat.S_ISLNK(mode) and stat.S_IFMT(mode) in (0,stat.S_IFREG)
                        and not member.flag_bits & 1 and member.compress_type == zipfile.ZIP_STORED
                        and member.file_size == expected[member.filename] and member.compress_size == member.file_size,'zip_members')
            # Verify ALL originals before installing any from this ZIP. CRC is checked by ZipFile too.
            for member in members:
                digest = hashlib.sha256()
                with zipped.open(member) as stream:
                    while body := stream.read(1024**2):
                        check();digest.update(body)
                require(digest.hexdigest() == member.filename,'file_sha256')
            for row in value['batch']['files']:
                check();store = ssh_receiver.Store(root,reserve_bytes=reserve,reservation=value['reservation_id'])
                try:
                    state = store.begin(row['sha256'],row['size'])
                    pending -= state['offset']
                    if not store.cached:
                        with zipped.open(row['sha256']) as source:
                            prefix = hashlib.sha256();remaining = store.offset
                            while remaining:
                                body = source.read(min(ssh_receiver.CHUNK,remaining));require(bool(body))
                                prefix.update(body);remaining -= len(body)
                            require(prefix.hexdigest() == state['prefix_sha256'],'prefix_sha256')
                            while body := source.read(ssh_receiver.CHUNK):
                                check();store.put(store.offset,body,hashlib.sha256(body).hexdigest());pending -= len(body)
                    result = store.finish()
                    results.append({**row,'verified':True,'resume_bytes':state['offset'],'uploaded_bytes':row['size']-state['offset']})
                finally:
                    store.close()
        check()
    return dict(schema_version=2,verified=True,batch_sha256=value['batch']['batch_sha256'],
                context=value['batch']['context'],manifest_sha256=value['batch']['manifest_sha256'],
                transfer_plan_sha256=value['batch']['transfer_plan_sha256'],provenance_sha256=value['batch']['provenance_sha256'],
                files=results,zip_sha256=value['zip_sha256'],zip_bytes=value['zip_bytes'],zip_verified=True,
                parallel_ranges=count,range_attempts=attempts,maximum_connections=workers,range_width_bytes=adaptive,
                download_timeout_seconds=timeout_seconds,url_launch_window_ms=LAUNCH_WINDOW_MS,last_request_started_after_issue_ms=last_launch_ms,
                download_ms=round((downloaded-started)*1000),server_wall_ms=round((clock()-started)*1000),signed_url_persisted=False)

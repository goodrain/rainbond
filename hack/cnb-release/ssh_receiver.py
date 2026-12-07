#!/usr/bin/env python3
"""Bounded resumable SHA256 file receiver. Stores public bytes, never credentials."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

CHUNK = 65536
MAX_FRAME = 4096
MAX_FILE = 16 * 1024**3
HEX = re.compile(r'[0-9a-f]{64}\Z')


def require(ok):
    if not ok:
        raise ValueError('bounded content-addressed transfer rejected')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def safe(path, directory=False):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    if path.exists():
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def directory(path):
    path = safe(path, True)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe(path, True)
    path.chmod(0o700)
    return path


def file_hash(path, count=None):
    path = safe(path)
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        remaining = path.stat().st_size if count is None else count
        while remaining:
            body = stream.read(min(CHUNK, remaining))
            require(bool(body))
            digest.update(body)
            remaining -= len(body)
    return digest.hexdigest()


def free_bytes(path):
    return shutil.disk_usage(path).free


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root, reserve_bytes=1024**3, reservation=None):
        require(type(reserve_bytes) is int and reserve_bytes >= 0)
        self.root = directory(root)
        self.cas = directory(self.root / 'blobs/sha256')
        self.partial = directory(self.root / 'partial')
        self.locks = directory(self.root / 'locks')
        self.reserve = reserve_bytes
        self.reservation = reservation
        self.lock = None
        self.key = None
        self.size = None
        self.offset = 0
        self.cached = False
        self.part = None
        self.final = None

    def reservation_allows(self, digest, size):
        if self.reservation is None:
            require(size <= 4 * 1024**2)
            return
        require(isinstance(self.reservation, str) and HEX.fullmatch(self.reservation))
        namespace = self.root.parent
        marker = safe(namespace / '.cnb-transfer-reservation.json')
        require(marker.stat().st_uid == os.geteuid() and stat.S_IMODE(marker.stat().st_mode) == 0o600 and marker.stat().st_size <= 2 * 1024**2)
        value = json.loads(marker.read_bytes())
        require(value.get('reservation_id') == self.reservation and value.get('files', {}).get(digest) == size
                and type(value.get('owner_pid')) is int and value['owner_pid'] > 0)
        os.kill(value['owner_pid'], 0)
        lock_path = safe(namespace / '.cnb-pack.lock')
        descriptor = os.open(lock_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                raise ValueError('active shared pack lease required')
        finally: os.close(descriptor)

    def begin(self, digest, size):
        require(self.key is None and isinstance(digest, str) and HEX.fullmatch(digest)
                and type(size) is int and 0 <= size <= MAX_FILE)
        self.reservation_allows(digest, size)
        lock_path = safe(self.locks / (digest + '.lock'))
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        self.lock = os.fdopen(fd, 'r+b')
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise ValueError('content file is already being transferred') from None
        self.key, self.size = digest, size
        self.final = safe(self.cas / digest)
        self.part = safe(self.partial / (digest + '.part'))
        if self.final.exists():
            require(self.final.stat().st_size == size and file_hash(self.final) == digest)
            self.cached, self.offset = True, size
            return {'state': 'cached', 'sha256': digest, 'size': size, 'offset': size, 'prefix_sha256': digest}
        if self.part.exists():
            current = self.part.stat().st_size
            require(current <= size)
            # A killed write can leave only an unacknowledged tail. Keep complete
            # chunks; the sender independently verifies the entire durable prefix.
            self.offset = current if current == size else current // CHUNK * CHUNK
            if self.offset != current:
                fd = os.open(self.part, os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0))
                try:
                    os.ftruncate(fd, self.offset)
                    os.fsync(fd)
                finally:
                    os.close(fd)
        else:
            fd = os.open(self.part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            os.close(fd)
        require(free_bytes(self.root) >= size - self.offset + self.reserve)
        return {'state': 'ready', 'sha256': digest, 'size': size, 'offset': self.offset,
                'prefix_sha256': file_hash(self.part, self.offset)}

    def put(self, offset, body, digest):
        require(self.key is not None and not self.cached and type(offset) is int and offset == self.offset
                and isinstance(body, bytes) and len(body) == min(CHUNK, self.size - self.offset)
                and len(body) > 0 and isinstance(digest, str) and HEX.fullmatch(digest)
                and hashlib.sha256(body).hexdigest() == digest)
        self.reservation_allows(self.key, self.size)
        require(free_bytes(self.root) >= len(body) + self.reserve)
        safe(self.part)
        require(self.part.stat().st_size == self.offset)
        fd = os.open(self.part, os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0))
        try:
            view = memoryview(body)
            while view:
                written = os.write(fd, view)
                require(written > 0)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        self.offset += len(body)
        return {'state': 'ack', 'offset': self.offset, 'chunk_sha256': digest}

    def finish(self):
        require(self.key is not None and self.offset == self.size)
        if not self.cached:
            require(file_hash(self.part) == self.key)
            require(not self.final.exists() and not self.final.is_symlink())
            self.part.chmod(0o400)
            os.replace(self.part, self.final)
            sync_directory(self.cas)
        return {'state': 'verified', 'sha256': self.key, 'size': self.size, 'offset': self.size}

    def close(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None


def frame(stream):
    raw = stream.readline(MAX_FRAME + 1)
    if not raw:
        return None
    require(len(raw) <= MAX_FRAME and raw.endswith(b'\n'))
    value = json.loads(raw)
    require(isinstance(value, dict))
    return value


def serve(root, source, target, reserve_bytes=1024**3, reservation=None):
    store = Store(root, reserve_bytes, reservation)
    def emit(value):
        target.write(canonical(value) + b'\n')
        target.flush()
    try:
        request = frame(source)
        if request is None:
            return 0
        require(set(request) == {'op', 'sha256', 'size'} and request['op'] == 'begin')
        emit(store.begin(request['sha256'], request['size']))
        while request := frame(source):
            if request.get('op') == 'chunk':
                require(set(request) == {'op', 'offset', 'size', 'sha256'}
                        and type(request['size']) is int and 0 < request['size'] <= CHUNK)
                body = bytearray()
                while len(body) < request['size']:
                    chunk = source.read(request['size'] - len(body))
                    require(bool(chunk))
                    body.extend(chunk)
                emit(store.put(request['offset'], bytes(body), request['sha256']))
            elif request == {'op': 'finish'}:
                emit(store.finish())
                return 0
            else:
                raise ValueError('fixed transfer operation required')
        return 2
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError):
        emit({'state': 'error', 'code': 'transfer_rejected'})
        return 2
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.home() / 'cnb-transfer/cache')
    parser.add_argument('--reserve-bytes', type=int, default=1024**3)
    parser.add_argument('--reservation')
    args = parser.parse_args()
    try:
        return serve(args.root, sys.stdin.buffer, sys.stdout.buffer, args.reserve_bytes, args.reservation)
    except (ValueError, OSError):
        print('{"state":"error","code":"store_unavailable"}', flush=True)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

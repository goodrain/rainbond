"""Send only missing durable content chunks over an existing private SSH process."""
import hashlib
import contextlib
import json
import os
from pathlib import Path
import selectors
import re
import stat
import time

CHUNK = 65536
MAX_FRAME = 4096


def require(ok):
    if not ok:
        raise ValueError('verified incremental file transfer failed')


def sha_prefix(stream, length):
    stream.seek(0)
    digest = hashlib.sha256()
    while length:
        body = stream.read(min(CHUNK, length))
        require(bool(body)); digest.update(body); length -= len(body)
    return digest.hexdigest()


class Channel:
    def __init__(self, process, max_frame=MAX_FRAME):
        self.process = process
        require(type(max_frame) is int and MAX_FRAME <= max_frame <= 4 * 1024**2)
        self.max_frame = max_frame
        self.buffer = bytearray()
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)

    def request(self, value, body=b'', timeout=120):
        encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode() + b'\n'
        require(len(encoded) <= self.max_frame and len(body) <= CHUNK)
        pending = memoryview(encoded + body)
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        selector.register(self.process.stdin, selectors.EVENT_WRITE, 'write')
        selector.register(self.process.stdout, selectors.EVENT_READ, 'read')
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('bounded transfer acknowledgement timed out')
                for key, _ in selector.select(min(remaining, .25)):
                    if key.data == 'write':
                        count = os.write(self.process.stdin.fileno(), pending)
                        require(count > 0); pending = pending[count:]
                        if not pending:
                            selector.unregister(self.process.stdin)
                    else:
                        data = os.read(self.process.stdout.fileno(), self.max_frame + 1)
                        require(bool(data)); self.buffer.extend(data)
                        require(len(self.buffer) <= self.max_frame)
                        if b'\n' in self.buffer:
                            raw, trailing = self.buffer.split(b'\n', 1)
                            require(not trailing and not pending)
                            self.buffer.clear()
                            response = json.loads(raw)
                            require(isinstance(response, dict) and response.get('state') != 'error')
                            return response
        finally:
            selector.close()


def send_file(process, path, digest, size, timeout=120, progress=None, timing=None):
    def phase(name,count=0):return timing.phase(name,bytes=count) if timing is not None else contextlib.nullcontext()
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and type(size) is int
            and size >= 0 and info.st_size == size and isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest))
    channel = Channel(process)
    with path.open('rb') as source:
        with phase('source_verify',size):require(sha_prefix(source,size)==digest)
        with phase('ssh_connect'):
            state=channel.request({'op':'begin','sha256':digest,'size':size},timeout=timeout)
            require(set(state)=={'state','sha256','size','offset','prefix_sha256'}
                and state['state']in('cached','ready')and state['sha256']==digest and state['size']==size
                and type(state['offset'])is int and 0<=state['offset']<=size
                and(state['offset']==size or state['offset']%CHUNK==0)
                and(state['state']!='cached'or state['offset']==size))
            offset=initial=state['offset'];require(sha_prefix(source,offset)==state['prefix_sha256']);source.seek(offset)
        with phase('ssh_data_transfer',size-initial):
            while offset<size:
                body=source.read(min(CHUNK,size-offset));require(bool(body));chunk_sha=hashlib.sha256(body).hexdigest()
                response=channel.request({'op':'chunk','offset':offset,'size':len(body),'sha256':chunk_sha},body,timeout)
                offset+=len(body);require(response=={'state':'ack','offset':offset,'chunk_sha256':chunk_sha})
                if progress:progress({'stage':'remote_durable_bytes','bytes':offset,'expected_bytes':size})
        with phase('server_verify',size):
            final=channel.request({'op':'finish'},timeout=timeout)
            require(final=={'state':'verified','sha256':digest,'size':size,'offset':size})
    return {'schema_version':1,'verified':True,'sha256':digest,'size':size,'resume_bytes':initial,
            'uploaded_bytes':size-initial,'remote_durable_bytes':size,'transport_chunk_bytes':CHUNK}

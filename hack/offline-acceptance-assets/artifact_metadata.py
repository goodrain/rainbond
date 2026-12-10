"""Read small original metadata from large GitHub co-artifact ZIPs.

Ranges verify the typed file SHA, API artifact/attempt identity and one stable
storage object. They do not claim a whole ZIP hash check: download_binary still
streams and checks that original API ZIP digest before asset closure succeeds.
"""
import hashlib
import io
import re
import stat
import struct
import unicodedata
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

import continuation_contract as c
import inventory
import offline_inputs

MAX_ARCHIVE = 80 * 1024**3
MAX_DIRECTORY = 8 * 1024**2
MAX_ENTRIES = 4096
MAX_RANGE_BYTES = 32 * 1024**2
MAX_REQUESTS = 64
MAX_READ = c.MAX_META + 65536
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e]{1,512}"\Z')


class MetadataError(ValueError):
    """Messages contain fixed diagnostics, never storage URLs or response data."""


def require(condition, message='artifact metadata ZIP rejected'):
    if not condition:
        raise MetadataError(message)


def storage_open(request, *, timeout=120):
    """Open only an API-approved signed storage URL without forwarding API auth.

    Catalog URLs deliberately reject queries. Storage SAS URLs are a separate,
    prevalidated origin: retain the existing public-DNS pinned TLS connection,
    disable proxies and redirects, and never attach credentials or log the URL.
    """
    response = None
    try:
        require(isinstance(request, Request) and request.get_method() == 'GET'
                and request.data is None, 'read-only artifact storage request required')
        offline_inputs.storage_redirect(request.full_url)
        inventory._uri(request.full_url, redirect=True)
        require(all(name.lower() in {'range', 'accept-encoding', 'if-match', 'accept', 'user-agent'}
                    for name, _ in request.header_items()), 'artifact storage authentication headers forbidden')
        opener = build_opener(ProxyHandler({}), inventory._PublicHTTPSHandler(), offline_inputs.NoRedirect())
        response = opener.open(request, timeout=timeout)
        offline_inputs.storage_redirect(response.geturl())
        require(response.status in (200, 206)
                and response.headers.get('Content-Encoding', 'identity') == 'identity',
                'original artifact storage response differs')
        return response
    except Exception:
        if response is not None:
            response.close()
        raise MetadataError('artifact storage read failed; transport diagnostics suppressed') from None


def verified(raw, ref):
    require(isinstance(raw, bytes) and len(raw) == ref['size']
            and hashlib.sha256(raw).hexdigest() == ref['sha256'],
            'original metadata bytes or size differ')
    return raw


def artifact_identity(reader, ref, item=None):
    base = '/repos/' + ref['repository'] + '/actions/artifacts/' + str(ref['artifact_id'])
    item = reader.api(base) if item is None else item
    workflow = item.get('workflow_run', {})
    size, digest = item.get('size_in_bytes'), item.get('digest')
    require(type(item.get('id')) is int and item['id'] == ref['artifact_id']
            and item.get('name') == ref['name'] and item.get('expired') is False
            and type(workflow.get('id')) is int and workflow['id'] == ref['run_id']
            and type(size) is int and 0 < size <= MAX_ARCHIVE
            and isinstance(digest, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', digest)
            and c.commit(workflow.get('head_sha')), 'original artifact identity differs')
    run = reader.api('/repos/' + ref['repository'] + '/actions/runs/' + str(ref['run_id'])
                     + '/attempts/' + str(ref['attempt']))
    require(type(run.get('id')) is int and run['id'] == ref['run_id']
            and type(run.get('run_attempt')) is int and run['run_attempt'] == ref['attempt']
            and c.commit(run.get('head_sha')) and run['head_sha'] == workflow['head_sha']
            and run.get('repository', {}).get('full_name') == ref['repository'],
            'original artifact repository or attempt differs')
    return size, (item['id'], item['name'], size, digest, workflow['id'],
                  workflow['head_sha'], run['id'], run['run_attempt'], ref['repository'])


class Ranges(io.RawIOBase):
    """Seekable, unauthenticated reads with one strong object identity and budget."""
    def __init__(self, url, size):
        super().__init__()
        self.url = offline_inputs.storage_redirect(url)
        self.size = size
        self.position = 0
        self.etag = None
        self.transferred = 0
        self.requests = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        require(type(offset) is int and whence in (io.SEEK_SET, io.SEEK_CUR, io.SEEK_END))
        position = offset + (self.position if whence == io.SEEK_CUR else self.size if whence == io.SEEK_END else 0)
        require(0 <= position <= self.size, 'ZIP seek exceeds original artifact bounds')
        self.position = position
        return position

    def read(self, size=-1):
        require(size is None or type(size) is int)
        length = self.size - self.position if size is None or size < 0 else min(size, self.size - self.position)
        raw = self.read_at(self.position, length)
        self.position += len(raw)
        return raw

    def read_at(self, start, length):
        require(not self.closed and type(start) is int and type(length) is int
                and 0 <= start <= self.size and 0 <= length <= self.size - start,
                'ZIP range exceeds original artifact bounds')
        if not length:
            return b''
        require(length <= MAX_READ and self.transferred + length <= MAX_RANGE_BYTES
                and self.requests < MAX_REQUESTS, 'ZIP metadata range budget exceeded')
        self.transferred += length
        self.requests += 1
        end = start + length - 1
        headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity'}
        if self.etag is not None:
            headers['If-Match'] = self.etag
        # Only reader.api authenticates. Redirect storage never receives API
        # headers, cookies, environment credentials or an HTTP 200 fallback.
        with storage_open(Request(self.url, headers=headers), timeout=120) as response:
            offline_inputs.storage_redirect(response.geturl())
            require(response.status == 206
                    and response.headers.get('Content-Encoding', 'identity') == 'identity'
                    and response.headers.get('Content-Range') == f'bytes {start}-{end}/{self.size}',
                    'original storage range response differs')
            declared = response.headers.get('Content-Length')
            require(declared is None or declared == str(length), 'storage range length differs')
            etag = response.headers.get('ETag')
            require(isinstance(etag, str) and STRONG_ETAG.fullmatch(etag),
                    'storage object requires a strong quoted ETag')
            require(self.etag is None or etag == self.etag, 'storage object ETag changed')
            self.etag = etag
            raw = response.read(length + 1)
            require(isinstance(raw, bytes) and len(raw) == length, 'storage range body is truncated or oversized')
            return raw


def directory_bounds(stream):
    require(stream.size >= 22, 'original ZIP end record is missing')
    start = max(0, stream.size - 65557)
    tail = stream.read_at(start, stream.size - start)
    position = tail.rfind(b'PK\x05\x06')
    require(position >= 0 and position + 22 <= len(tail), 'original ZIP end record is missing')
    end = struct.unpack_from('<4s4H2LH', tail, position)
    require(position + 22 + end[7] == len(tail), 'original ZIP end record is truncated')
    require(end[1] == end[2] == 0 and end[3] == end[4], 'multi-disk ZIP is not supported')
    count, length, offset = end[4], end[5], end[6]
    absolute = start + position
    locator = stream.read_at(absolute - 20, 20) if absolute >= 20 else b''
    if locator.startswith(b'PK\x06\x07'):
        _, disk, record_offset, disks = struct.unpack('<4sLQL', locator)
        require(disk == 0 and disks == 1 and record_offset + 56 <= absolute - 20,
                'ZIP64 locator bounds differ')
        record = struct.unpack('<4sQ2H2L4Q', stream.read_at(record_offset, 56))
        # GitHub's ZIP64 records have no extensible sector; reject unexplained
        # gaps rather than letting the standard ZIP reader reinterpret offsets.
        require(record[0] == b'PK\x06\x06' and record[1] == 44
                and record_offset + 56 == absolute - 20
                and record[4] == record[5] == 0 and record[6] == record[7], 'ZIP64 end record differs')
        count64, length64, offset64 = record[7:10]
        require((count == 0xffff or count == count64)
                and (length == 0xffffffff or length == length64)
                and (offset == 0xffffffff or offset == offset64), 'ZIP64 directory fields conflict')
        count, length, offset, absolute = count64, length64, offset64, record_offset
    else:
        require(count != 0xffff and length != 0xffffffff and offset != 0xffffffff,
                'ZIP64 locator is missing')
    require(0 < count <= MAX_ENTRIES and 46 * count <= length <= MAX_DIRECTORY
            and 0 <= offset and offset + length == absolute,
            'original ZIP central directory exceeds bounded format')
    return offset, length, count


def zip64_values(extra, file_size, compressed, offset, disk):
    position = 0
    values = None
    while position < len(extra):
        require(position + 4 <= len(extra), 'ZIP extra field is truncated')
        identifier, length = struct.unpack_from('<HH', extra, position)
        position += 4
        require(position + length <= len(extra), 'ZIP extra field is truncated')
        if identifier == 1:
            require(values is None, 'duplicate ZIP64 extra field')
            values = extra[position:position + length]
        position += length
    result = [file_size, compressed, offset, disk]
    cursor = 0
    for i, value in enumerate(result):
        sentinel, width = (0xffff, 4) if i == 3 else (0xffffffff, 8)
        if value == sentinel:
            require(values is not None and cursor + width <= len(values), 'ZIP64 member field is missing')
            result[i] = int.from_bytes(values[cursor:cursor + width], 'little')
            cursor += width
    return result


def member_name(raw, flags):
    name = raw.decode('utf-8' if flags & 0x800 else 'cp437')
    require(not any(unicodedata.category(character) in ('Cc', 'Cf', 'Cs') for character in name)
            and not re.match(r'[A-Za-z]:', name), 'unsafe ZIP member name')
    info = zipfile.ZipInfo(name)
    require(info.orig_filename == info.filename == name, 'ZIP member name was normalized')
    c.relative(name[:-1] if name.endswith('/') else name)
    return name


def bounded_directory(stream, reference):
    offset, length, count = directory_bounds(stream)
    raw = stream.read_at(offset, length)
    position = 0
    names = set()
    headers = set()
    selected = None
    total = 0
    rows = 0
    while position < len(raw):
        require(rows < count and position + 46 <= len(raw), 'ZIP directory member count differs')
        row = struct.unpack_from('<4s6H3L5H2L', raw, position)
        require(row[0] == b'PK\x01\x02', 'ZIP central directory record differs')
        flags, method = row[3:5]
        name_size, extra_size, comment_size = row[10:13]
        end = position + 46 + name_size + extra_size + comment_size
        require(name_size > 0 and end <= len(raw), 'ZIP directory member is truncated')
        name = member_name(raw[position + 46:position + 46 + name_size], flags)
        normalized = name[:-1] if name.endswith('/') else name
        mode = stat.S_IFMT(row[15] >> 16)
        require(normalized not in names and not flags & 1
                and mode in (0, stat.S_IFREG, stat.S_IFDIR)
                and (mode == 0 or (mode == stat.S_IFDIR) == name.endswith('/')),
                'duplicate, encrypted or nonregular ZIP member')
        names.add(normalized)
        extra = raw[position + 46 + name_size:position + 46 + name_size + extra_size]
        file_size, compressed, header, disk = zip64_values(extra, row[9], row[8], row[16], row[13])
        require(disk == 0 and header not in headers and 0 <= header and header + 30 + compressed <= offset,
                'ZIP member offset exceeds original data bounds')
        headers.add(header)
        total += file_size
        require(total <= MAX_ARCHIVE, 'ZIP expanded inventory exceeds artifact bound')
        if name == reference['file']:
            require(not name.endswith('/') and mode != stat.S_IFDIR
                    and file_size == reference['size'] and file_size <= c.MAX_META
                    and compressed <= MAX_READ and method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                    'selected metadata entry exceeds bounded format')
            selected = (name, file_size, compressed, header)
        position = end
        rows += 1
    require(rows == count and selected is not None, 'original metadata member is missing')
    return selected


def read(reader, reference):
    """Preserve small/fake reader behavior; range-read only genuinely large ZIPs."""
    try:
        c.validate_ref(reference)
        if reference['kind'] != 'github_artifact' or not callable(getattr(reader, 'api', None)):
            return verified(reader.read(reference), reference)
        base = '/repos/' + reference['repository'] + '/actions/artifacts/' + str(reference['artifact_id'])
        item = reader.api(base)
        size = item.get('size_in_bytes')
        require(type(size) is int and 0 < size <= MAX_ARCHIVE, 'original artifact size is invalid')
        if size <= offline_inputs.MAX_ZIP:
            return verified(reader.read(reference), reference)
        size, identity = artifact_identity(reader, reference, item)
        redirect = reader.api(base + '/zip')
        url = offline_inputs.storage_redirect(redirect['redirect'])
        with Ranges(url, size) as stream:
            selected = bounded_directory(stream, reference)
            with zipfile.ZipFile(stream) as archive:
                entries = archive.infolist()
                require(len(entries) <= MAX_ENTRIES, 'original ZIP member count differs')
                member = archive.getinfo(reference['file'])
                require(member.orig_filename == member.filename
                        and (member.filename, member.file_size, member.compress_size, member.header_offset) == selected,
                        'selected original ZIP metadata differs')
                with archive.open(member) as source:
                    raw = source.read(c.MAX_META + 1)
        require(artifact_identity(reader, reference)[1] == identity, 'original artifact identity changed during read')
        return verified(raw, reference)
    except MetadataError:
        raise
    except Exception:
        raise MetadataError('artifact metadata read failed; transport diagnostics suppressed') from None

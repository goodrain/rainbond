"""Small virtual transport fixtures; no large archive payload is allocated."""
import copy
import hashlib
import importlib
import io
import json
from pathlib import Path
import stat
import struct
import tempfile
import unittest
from unittest.mock import patch
from unittest import mock
import zlib

import assets
import offline_inputs


RAW = b'{"original":"small receipt"}\n'
STORAGE = 'https://fixture.blob.core.windows.net/archive?private-query-fixture=never-echo'


def reference(raw=RAW):
    return {'kind': 'github_artifact', 'repository': 'goodrain/rainbond', 'run_id': 10,
            'attempt': 2, 'artifact_id': 20, 'name': 'original-coartifact',
            'file': 'receipt.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}


def central(name, offset, size, compressed=None, mode=stat.S_IFREG | 0o600, method=0):
    name = name.encode(); compressed = size if compressed is None else compressed
    values = []
    for value in (size, compressed, offset):
        if value >= 0xffffffff:
            values.append(struct.pack('<Q', value))
    extra = struct.pack('<HH', 1, sum(map(len, values))) + b''.join(values) if values else b''
    return struct.pack('<4s6H3L5H2L', b'PK\x01\x02', 0x032d, 45 if extra else 20,
                       0, method, 0, 0, zlib.crc32(RAW) if name == b'receipt.json' else 0,
                       min(compressed, 0xffffffff), min(size, 0xffffffff), len(name), len(extra),
                       0, 0, 0, mode << 16, min(offset, 0xffffffff)) + name + extra


def local(name, raw, method=0):
    name = name.encode()
    compressed = zlib.compress(raw)[2:-4] if method == 8 else raw
    return struct.pack('<4s5H3L2H', b'PK\x03\x04', 20, 0, method, 0, 0,
                       zlib.crc32(raw), len(compressed), len(raw), len(name), 0) + name + compressed


class VirtualZip:
    def __init__(self, *, huge=70 * 1024**2, name='receipt.json', mode=stat.S_IFREG | 0o600,
                 duplicate=False, entry_size=None, cd_size=None, count=None, method=0, extra_names=()):
        # A stored platform member occupies virtual space only. Its bytes are
        # never requested: only its directory entry is relevant to this reader.
        big_name = b'platform.tar'
        extra = struct.pack('<HHQQ', 1, 16, huge, huge) if huge >= 0xffffffff else b''
        first = struct.pack('<4s5H3L2H', b'PK\x03\x04', 45 if extra else 20, 0, 0, 0, 0,
                            0, min(huge, 0xffffffff), min(huge, 0xffffffff), len(big_name), len(extra)) + big_name + extra
        selected_offset = len(first) + huge
        selected = local(name, RAW, method)
        payload_size = len(zlib.compress(RAW)[2:-4]) if method == 8 else len(RAW)
        entries = [central('platform.tar', 0, huge),
                   central(name, selected_offset, len(RAW) if entry_size is None else entry_size,
                           payload_size, mode, method)]
        if duplicate:
            entries.append(central(name, selected_offset, len(RAW), payload_size, mode, method))
        members = [(0, first), (selected_offset, selected)]
        next_offset = selected_offset + len(selected)
        for extra_name in extra_names:
            payload = local(extra_name, b'')
            entries.append(central(extra_name, next_offset, 0))
            members.append((next_offset, payload)); next_offset += len(payload)
        directory = b''.join(entries); self.directory_offset = next_offset
        end_offset = self.directory_offset + len(directory)
        n = len(entries) if count is None else count
        length = len(directory) if cd_size is None else cd_size
        if huge > 0xffffffff:
            record = struct.pack('<4sQ2H2L4Q', b'PK\x06\x06', 44, 45, 45, 0, 0,
                                 n, n, length, self.directory_offset)
            locator = struct.pack('<4sLQL', b'PK\x06\x07', 0, end_offset, 1)
            end = struct.pack('<4s4H2LH', b'PK\x05\x06', 0, 0, 0xffff, 0xffff,
                              0xffffffff, 0xffffffff, 0)
            trailer = record + locator + end
        else:
            trailer = struct.pack('<4s4H2LH', b'PK\x05\x06', 0, 0, n, n, length,
                                  self.directory_offset, 0)
        self.parts = members + [(self.directory_offset, directory + trailer)]
        self.size = end_offset + len(trailer)
        self.requests = []

    def bytes(self, start, end):
        self.requests.append((start, end))
        result = bytearray(end - start + 1)
        for position, body in self.parts:
            left, right = max(start, position), min(end + 1, position + len(body))
            if left < right:
                result[left - start:right - start] = body[left - position:right - position]
        return bytes(result)


class Response(io.BytesIO):
    def __init__(self, raw, headers, status=206):
        super().__init__(raw); self.headers = headers; self.status = status

    def geturl(self):
        return STORAGE


class Transport:
    def __init__(self, archive):
        self.archive = archive; self.requests = []; self.modify = None

    def __call__(self, request, **kwargs):
        self.requests.append(request)
        start, end = map(int, request.get_header('Range').removeprefix('bytes=').split('-'))
        raw = self.archive.bytes(start, end)
        headers = {'Content-Range': f'bytes {start}-{end}/{self.archive.size}',
                   'Content-Length': str(len(raw)), 'ETag': '"fixed-object"'}
        response = Response(raw, headers)
        if self.modify is not None:
            return self.modify(response, len(self.requests))
        return response


class Api:
    def __init__(self, archive):
        # A synthetic API digest binds identity in this virtual fixture. The
        # independent binary consumer, not partial metadata, checks whole ZIP SHA.
        self.item = {'id': 20, 'name': 'original-coartifact', 'expired': False,
                     'workflow_run': {'id': 10, 'head_sha': 'a' * 40},
                     'size_in_bytes': archive.size,
                     'digest': 'sha256:' + hashlib.sha256(b'virtual-zip-api-identity').hexdigest()}
        self.run = {'id': 10, 'run_attempt': 2, 'head_sha': 'a' * 40,
                    'repository': {'full_name': 'goodrain/rainbond'}}
        self.calls = []; self.change_after_read = False

    def __call__(self, path):
        self.calls.append(path)
        if path.endswith('/zip'):
            return {'redirect': STORAGE}
        if '/attempts/' in path:
            return copy.deepcopy(self.run)
        item = copy.deepcopy(self.item)
        if self.change_after_read and self.calls.count(path) > 1:
            item['digest'] = 'sha256:' + '0' * 64
        return item


class CoartifactRegressionTests(unittest.TestCase):
    # capability_id: rainbond.offline.coartifact-metadata-ranges
    def test_assets_reads_receipt_beside_original_large_platform_without_full_zip_read(self):
        archive = VirtualZip(); api = Api(archive); network = Transport(archive)
        with tempfile.TemporaryDirectory() as root:
            resolver = offline_inputs.Resolver(root, {}, api=api,
                         public=lambda *args: self.fail('whole large ZIP was fetched'))
            with patch.object(assets.artifact_metadata, 'storage_open', network):
                self.assertEqual(assets.read_json(resolver, reference()), json.loads(RAW))
            self.assertEqual(list(Path(root).iterdir()), [])
        self.assertTrue(network.requests)
        self.assertLess(sum(b - a + 1 for a, b in archive.requests), 1024**2)


class ArtifactMetadataTests(unittest.TestCase):
    def setUp(self):
        self.m = importlib.import_module('artifact_metadata')

    def read(self, archive=None, ref=None, api_change=None, transport_change=None):
        archive = archive or VirtualZip(); api = Api(archive)
        if api_change is not None:
            api_change(api)
        transport = Transport(archive); transport.modify = transport_change
        with tempfile.TemporaryDirectory() as root:
            resolver = offline_inputs.Resolver(root, {}, api=api,
                         public=lambda *args: self.fail('whole large ZIP was fetched'))
            try:
                with patch.object(self.m, 'storage_open', transport):
                    result = self.m.read(resolver, ref or reference())
            finally:
                self.assertEqual(list(Path(root).iterdir()), [])
        return result, transport

    def test_stored_deflated_and_zip64_metadata_use_bounded_ranges(self):
        for huge, method in ((70 * 1024**2, 0), (70 * 1024**2, 8), ((1 << 32) + 4096, 0)):
            with self.subTest(size=huge, method=method):
                archive = VirtualZip(huge=huge, method=method)
                raw, transport = self.read(archive)
                self.assertEqual(raw, RAW)
                self.assertLess(sum(b - a + 1 for a, b in archive.requests), 1024**2)
                self.assertLessEqual(len(transport.requests), 64)
                for i, request in enumerate(transport.requests):
                    self.assertIsNone(request.get_header('Authorization'))
                    self.assertIsNone(request.get_header('Cookie'))
                    if i:
                        self.assertEqual(request.get_header('If-match'), '"fixed-object"')

    def test_https_and_read_only_duck_reader_delegate_without_api(self):
        class Reader:
            def __init__(self): self.calls = []
            def read(self, value): self.calls.append(value); return RAW
        reader = Reader(); self.assertEqual(self.m.read(reader, reference()), RAW)
        value = dict(kind='https', url='https://buildpack.rainbond.com/receipt.json',
                     sha256=hashlib.sha256(RAW).hexdigest(), size=len(RAW))
        self.assertEqual(self.m.read(reader, value), RAW)
        self.assertEqual(reader.calls, [reference(), value])

    def test_small_zip_delegates_original_whole_zip_validation(self):
        body = io.BytesIO()
        import zipfile
        with zipfile.ZipFile(body, 'w') as output:
            output.writestr('receipt.json', RAW)
        raw = body.getvalue(); api = Api(type('Archive', (), {'size': len(raw)})())
        api.item['digest'] = 'sha256:' + hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as root:
            resolver = offline_inputs.Resolver(root, {}, api=api, public=lambda *args: raw)
            with patch.object(self.m, 'storage_open', side_effect=AssertionError('range for small ZIP')):
                self.assertEqual(self.m.read(resolver, reference()), RAW)
            api.item['digest'] = 'sha256:' + '0' * 64
            resolver.artifacts.clear()
            with self.assertRaises(ValueError): self.m.read(resolver, reference())

    def test_api_original_identity_expiry_digest_and_attempt_are_required(self):
        mutations = [('item', 'id', 21), ('item', 'name', 'different'), ('item', 'expired', True),
                     ('item', 'size_in_bytes', -1), ('item', 'digest', 'invalid'),
                     ('run', 'id', 11), ('run', 'run_attempt', 1), ('run', 'head_sha', 'b' * 40),
                     ('run', 'repository', {'full_name': 'unrelated/repository'}),
                     ('item', 'digest', 'sha256:' + 'x' * 64), ('item', 'size_in_bytes', True),
                     ('item', 'size_in_bytes', 81 * 1024**3)]
        for group, field, value in mutations:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.read(api_change=lambda api: getattr(api, group).__setitem__(field, value))
        with self.assertRaises(ValueError):
            self.read(api_change=lambda api: api.item['workflow_run'].__setitem__('id', 11))
        with self.assertRaises(ValueError):
            self.read(api_change=lambda api: setattr(api, 'change_after_read', True))
        def no_head(api):
            api.run['head_sha'] = None; api.item['workflow_run']['head_sha'] = None
        with self.assertRaises(ValueError): self.read(api_change=no_head)

    def test_metadata_raw_size_and_hash_are_verified(self):
        for ref in (dict(reference(), size=len(RAW) - 1), dict(reference(), sha256='0' * 64),
                    dict(reference(), size=8 * 1024**2 + 1)):
            with self.subTest(ref=ref), self.assertRaises(ValueError): self.read(ref=ref)

    def test_directory_members_are_bounded_unique_relative_and_not_symlinks(self):
        cases = [VirtualZip(duplicate=True), VirtualZip(name='../receipt.json'),
                 VirtualZip(name='/receipt.json'), VirtualZip(name='x\\receipt.json'),
                 VirtualZip(name='receipt.json\x00alias'), VirtualZip(name='receipt\n.json'),
                 VirtualZip(name='C:receipt.json'), VirtualZip(mode=stat.S_IFLNK | 0o777),
                 VirtualZip(mode=stat.S_IFCHR | 0o600), VirtualZip(mode=stat.S_IFIFO | 0o600),
                 VirtualZip(extra_names=('receipt.json/',)), VirtualZip(method=99),
                 VirtualZip(entry_size=8 * 1024**2 + 1),
                 VirtualZip(cd_size=8 * 1024**2 + 1), VirtualZip(count=4097)]
        for archive in cases:
            with self.subTest(archive=archive.parts[-1][1][-22:]), self.assertRaises(ValueError):
                self.read(archive)
            self.assertTrue(all(end - start + 1 <= 8 * 1024**2 + 65536 for start, end in archive.requests))

    def test_http_status_size_content_range_encoding_and_etag_are_checked(self):
        def changed(field, value):
            def modify(response, index):
                if field == 'status': response.status = value
                elif field == 'body': response = Response(value, response.headers)
                else: response.headers[field] = value
                return response
            return modify
        cases = [('status', 200), ('Content-Range', 'bytes 0-1/2'), ('Content-Length', '1'),
                 ('Content-Encoding', 'gzip'), ('ETag', 'W/"weak"'), ('ETag', ''), ('body', b'')]
        for field, value in cases:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.read(transport_change=changed(field, value))
        def etag_change(response, index):
            if index > 1: response.headers['ETag'] = '"changed"'
            return response
        with self.assertRaises(ValueError): self.read(transport_change=etag_change)


    def test_ranges_enforce_total_bytes_and_request_count_before_transport(self):
        for length, count in ((1024**2, 32), (1, 64)):
            with self.subTest(length=length):
                archive = VirtualZip(); transport = Transport(archive)
                with patch.object(self.m, 'storage_open', transport), self.m.Ranges(STORAGE, archive.size) as stream:
                    for _ in range(count): self.assertEqual(len(stream.read_at(0, length)), length)
                    with self.assertRaises(ValueError): stream.read_at(0, length)
                    self.assertEqual(len(transport.requests), count)
                    self.assertLessEqual(stream.transferred, 32 * 1024**2)
                self.assertTrue(all(request.get_header('Authorization') is None for request in transport.requests))

    def test_seek_and_whole_archive_read_are_bounded_without_transport(self):
        archive = VirtualZip(); transport = Transport(archive)
        with patch.object(self.m, 'storage_open', transport), self.m.Ranges(STORAGE, archive.size) as stream:
            self.assertEqual(stream.seek(0, io.SEEK_END), archive.size)
            self.assertEqual(stream.read(), b'')
            self.assertEqual(stream.seek(-22, io.SEEK_END), archive.size - 22)
            self.assertEqual(stream.tell(), archive.size - 22)
            self.assertEqual(stream.seek(0), 0)
            with self.assertRaises(ValueError): stream.read()
            for start, length in ((-1, 1), (archive.size, 1), (0, -1)):
                with self.assertRaises(ValueError): stream.read_at(start, length)
            with self.assertRaises(ValueError): stream.seek(1, io.SEEK_END)
        self.assertFalse(transport.requests)

    def test_truncated_zip64_and_metadata_crc_corruption_are_rejected(self):
        broken = VirtualZip(huge=(1 << 32) + 4096)
        offset, tail = broken.parts[-1]
        changed = bytearray(tail); changed[-42:-38] = b'BAD!'
        broken.parts[-1] = offset, bytes(changed)
        with self.assertRaises(ValueError): self.read(broken)
        broken = VirtualZip(); position, payload = broken.parts[1]
        broken.parts[1] = position, payload[:-1] + b'x'
        with self.assertRaises(ValueError): self.read(broken)

    def test_control_and_nul_names_are_rejected_before_zipinfo_normalization(self):
        for name in ('receipt\x00.json', 'receipt\x85.json', 'receipt\u202e.json'):
            with self.subTest(name=ascii(name)), self.assertRaises(ValueError):
                self.m.member_name(name.encode(), 0x800)

    def test_transport_errors_and_bad_redirects_never_echo_signed_url(self):
        from urllib.error import URLError
        def failure(*args): raise URLError(STORAGE)
        with self.assertRaises(ValueError) as raised: self.read(transport_change=failure)
        self.assertNotIn('private-query-fixture', str(raised.exception))
        self.assertNotIn('blob.core.windows.net', str(raised.exception))
        with self.assertRaises(ValueError):
            self.read(api_change=lambda api: setattr(api, '__unused', None),
                      transport_change=lambda response, index: type('Bad', (), {'geturl': lambda self: 'https://unapproved.invalid/object'})())


class StorageOpenerTests(unittest.TestCase):
    def setUp(self):
        self.m = importlib.import_module('artifact_metadata')

    def test_real_storage_validation_accepts_signed_query_without_relaxing_catalog_uri(self):
        request = self.m.Request(STORAGE, headers={'Accept-Encoding': 'identity'})
        with self.assertRaises(ValueError):
            self.m.inventory._uri(request.full_url)
        response = Response(b'body', {}, status=200)
        opener = mock.Mock(); opener.open.return_value = response
        with patch.object(self.m, 'build_opener', return_value=opener) as create:
            self.assertIs(self.m.storage_open(request), response)
        handlers = create.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsInstance(handlers[1], self.m.inventory._PublicHTTPSHandler)
        self.assertIsInstance(handlers[2], offline_inputs.NoRedirect)
        opener.open.assert_called_once_with(request, timeout=120)
        response.close()

    def test_api_credentials_private_origins_and_writes_never_reach_transport(self):
        cases = [self.m.Request(STORAGE, headers={name: 'blocked-test-header'})
                 for name in ('Authorization', 'Cookie', 'Proxy-Authorization', 'X-Api-Key', 'Host')]
        cases += [self.m.Request('http://fixture.blob.core.windows.net/archive'),
                  self.m.Request('https://127.0.0.1/archive'),
                  self.m.Request('https://unapproved.invalid/archive'),
                  self.m.Request(STORAGE, data=b'not-a-read')]
        for request in cases:
            with self.subTest(method=request.get_method()), patch.object(self.m, 'build_opener') as create:
                with self.assertRaises(ValueError) as error:
                    self.m.storage_open(request)
                create.assert_not_called()
                self.assertNotIn('private-query-fixture', str(error.exception))

    def test_public_dns_pinning_rejects_private_resolution_before_opening_socket(self):
        import socket
        connection = self.m.inventory._PublicHTTPSConnection('fixture.blob.core.windows.net')
        with patch.object(self.m.inventory.socket, 'getaddrinfo', return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]), \
                patch.object(self.m.inventory.socket, 'socket') as connect:
            with self.assertRaises(ValueError):
                connection.connect()
            connect.assert_not_called()

    def test_signed_redirect_errors_and_bad_response_are_closed_and_redacted(self):
        from urllib.error import URLError
        request = self.m.Request(STORAGE)
        opener = mock.Mock(); opener.open.side_effect = URLError(STORAGE)
        with patch.object(self.m, 'build_opener', return_value=opener):
            with self.assertRaises(ValueError) as error:
                self.m.storage_open(request)
        self.assertNotIn('private-query-fixture', str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        response = Response(b'wrong', {'Content-Encoding': 'gzip'}, status=200)
        opener = mock.Mock(); opener.open.return_value = response
        with patch.object(self.m, 'build_opener', return_value=opener):
            with self.assertRaises(ValueError):
                self.m.storage_open(request)
        self.assertTrue(response.closed)


if __name__ == '__main__':
    unittest.main()

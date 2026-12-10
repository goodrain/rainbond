"""Upload only three explicit artifacts from the fixed current test offline set.

Proof body/19-image/native bootstrap validation belongs to the offline-set caller.
This adapter binds those declared proof hashes, the unchanged original CNB Ready
contract and published source provenance; it cannot manufacture native acceptance.
It never uploads existing CNB SDK packages or arbitrary names/prefixes/metadata.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import tempfile

import storage_primitives as primitive
import platform_test_bundle as legacy

PRIMITIVES_SHA256 = 'c49984e2f22180beb93197daa9e4508101917692ccef9838e78bad40d620b41f'
LEGACY_SHA256 = 'a7826e74e709a56c5317889733a823917c803e716f0bc496f1c991a74c20839c'
SNAPSHOT = '6d76cd1fd77dcac7'
PREFIX = 'tos://buildpack/cnb/releases/' + SNAPSHOT + '/packages'
PUBLIC = 'https://buildpack.rainbond.com/cnb/releases/' + SNAPSHOT + '/packages'
MAX_METADATA = 8 * 1024 * 1024
MAX_BOOTSTRAP = 1024 ** 3
BINDING_KEYS = {'document_sha256', 'cnb_manifest_sha256', 'platform_provenance_sha256', 'snapshot', 'platform_tag'}
DOCUMENT_KEYS = {'schema_version', 'kind', 'test_only', 'snapshot', 'platform_tag', 'cnb_manifest_sha256', 'platform_provenance_sha256', 'artifacts'}

Failure, Stage, Code = primitive.Failure, primitive.Stage, primitive.Code
Completed, GIB, HEX = primitive.Completed, primitive.GIB, primitive.HEX
COMMAND_SECONDS, MAX_TOOL_OUTPUT = primitive.COMMAND_SECONDS, primitive.MAX_TOOL_OUTPUT
require = primitive.require
require_linux = primitive.require_linux
ProcessRunner, MemoryConfig = primitive.ProcessRunner, primitive.MemoryConfig
validate_envelope, read_envelope = primitive.validate_envelope, primitive.read_envelope
_session, _regular, _identity, _hash = primitive._session, primitive._regular, primitive._identity, primitive._hash
_check_file, stat_is_missing = primitive._check_file, primitive.stat_is_missing
_public_open, _stream_verify = primitive._public_open, primitive._stream_verify
Request = primitive.Request


def _source_sha(path):
    descriptor = _regular(Path(path), Stage.SUBJECT)
    try:
        require(os.fstat(descriptor).st_size <= 1024 * 1024, Stage.SUBJECT)
        return _hash(descriptor)
    finally:
        os.close(descriptor)


def _authority():
    require(_source_sha(primitive.__file__) == PRIMITIVES_SHA256
            and _source_sha(legacy.__file__) == LEGACY_SHA256, Stage.SUBJECT, Code.MISMATCH)


def _json(raw, expected):
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA and isinstance(expected, str)
            and HEX.fullmatch(expected) and hashlib.sha256(raw).hexdigest() == expected, Stage.SUBJECT, Code.MISMATCH)
    value = json.loads(raw, object_pairs_hook=primitive._pairs)
    require(isinstance(value, dict), Stage.SUBJECT)
    return value


def _record(value, expected_name, maximum):
    require(isinstance(value, dict) and set(value) == {'name', 'sha256', 'bytes', 'proof_sha256'}
            and value['name'] == expected_name and isinstance(value['sha256'], str) and HEX.fullmatch(value['sha256'])
            and isinstance(value['proof_sha256'], str) and HEX.fullmatch(value['proof_sha256'])
            and type(value['bytes']) is int and 0 < value['bytes'] <= maximum, Stage.SUBJECT)
    return value


def _select_subject(document_bytes, cnb_bytes, published_bytes, binding, selector, source_sha256, source_size):
    _authority()
    require(isinstance(binding, dict) and set(binding) == BINDING_KEYS and isinstance(binding['snapshot'],str)
            and re.fullmatch('[a-f0-9]{16}',binding['snapshot'])and isinstance(binding['platform_tag'], str), Stage.SUBJECT)
    snapshot=binding['snapshot']
    document = _json(document_bytes, binding['document_sha256'])
    cnb = _json(cnb_bytes, binding['cnb_manifest_sha256'])
    published = _json(published_bytes, binding['platform_provenance_sha256'])
    require(cnb.get('snapshot') == snapshot and legacy.verify_contract(published, cnb, binding['cnb_manifest_sha256']) == binding['platform_tag'], Stage.SUBJECT)
    if document.get('kind')=='rainbond-offline-roi-sdk-catalog':
        require(set(document)=={'schema_version','kind','snapshot','platform_tag','cnb_manifest_sha256','platform_provenance_sha256','sdk_plans','artifacts'}
            and document['schema_version']==1 and document['snapshot']==snapshot and document['platform_tag']==binding['platform_tag']
            and document['cnb_manifest_sha256']==binding['cnb_manifest_sha256']and document['platform_provenance_sha256']==binding['platform_provenance_sha256'],Stage.SUBJECT)
        require(isinstance(selector,dict)and set(selector)=={'kind','architecture','name'}and selector['kind']=='roi_sdk'
            and selector['architecture']in('amd64','arm64'),Stage.SUBJECT)
        arch=selector['architecture'];name=selector['name']
        require(isinstance(name,str)and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*',name)and'..'not in name and not name.startswith('cnb-'),Stage.SUBJECT)
        rows={r['Name']:r for r in document['sdk_plans'][arch]};require(name in rows,Stage.SUBJECT)
        row=document['artifacts'][arch][name]
        require(set(row)=={'sha256','bytes','upstream_uri'}and row['upstream_uri']in rows[name]['URLs']
            and row['sha256']==source_sha256 and row['bytes']==source_size and type(source_size)is int and 0<source_size<=128*GIB
            and(not rows[name].get('SHA256')or rows[name]['SHA256']==source_sha256),Stage.SUBJECT)
        return {'name':name,'destination':'tos://buildpack/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+name,
            'url':'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+name}
    if document.get('kind')=='rainbond-offline-metadata-catalog':
        require(set(document)=={'schema_version','kind','snapshot','platform_tag','cnb_manifest_sha256','platform_provenance_sha256','artifacts'}
            and document['schema_version']==1 and document['snapshot']==snapshot and document['platform_tag']==binding['platform_tag']
            and document['cnb_manifest_sha256']==binding['cnb_manifest_sha256']
            and document['platform_provenance_sha256']==binding['platform_provenance_sha256'],Stage.SUBJECT)
        allowed={'platform-view.json','cnb-offline.json','offline-continuation.json','baseline-selection.json','native-acceptance.json','continuation-result.json',
            'original-platform-parent.json','publication-receipts.json','native-amd64.json','native-arm64.json','source-materials.tar.gz','roi-sdk-amd64-proof.json','roi-sdk-arm64-proof.json'}
        rows=document['artifacts'];require(isinstance(rows,dict)and rows and set(rows)<=allowed,Stage.SUBJECT)
        require(isinstance(selector,dict)and set(selector)=={'kind','name'}and selector['kind']=='metadata'and selector['name']in rows,Stage.SUBJECT)
        selected=selector['name'];row=rows[selected]
        require(isinstance(row,dict)and set(row)=={'sha256','bytes'}and HEX.fullmatch(row.get('sha256',''))
            and type(row.get('bytes'))is int and 0<row['bytes']<=MAX_METADATA
            and row['sha256']==source_sha256 and row['bytes']==source_size,Stage.SUBJECT,Code.MISMATCH)
        if selected=='cnb-offline.json':require(source_sha256==binding['cnb_manifest_sha256']and source_size==len(cnb_bytes),Stage.SUBJECT)
        if selected=='platform-view.json':require(source_sha256==binding['platform_provenance_sha256']and source_size==len(published_bytes),Stage.SUBJECT)
        name=binding['platform_tag']+'-'+selected
        return {'name':name,'destination':'tos://buildpack/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+name,
            'url':'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+name}
    require(set(document) == DOCUMENT_KEYS and type(document['schema_version']) is int and document['schema_version'] == 1
            and document['kind']==('rainbond-platform-test-offline-set'if cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test'else'rainbond-platform-offline-set')
            and document['test_only']is(cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test')
            and document['snapshot'] == snapshot and document['platform_tag'] == binding['platform_tag']
            and document['cnb_manifest_sha256'] == binding['cnb_manifest_sha256']
            and document['platform_provenance_sha256'] == binding['platform_provenance_sha256'], Stage.SUBJECT)
    artifacts = document['artifacts']
    require(isinstance(artifacts, dict) and set(artifacts) == {'platform_images', 'bootstraps'}, Stage.SUBJECT)
    platform_images = _record(artifacts['platform_images'], 'rainbond-platform-images-all.tar.zst', 128 * GIB)
    bootstraps = artifacts['bootstraps']
    require(isinstance(bootstraps, dict) and set(bootstraps) == {'amd64', 'arm64'}, Stage.SUBJECT)
    for arch in ('amd64', 'arm64'):
        _record(bootstraps[arch], binding['platform_tag'] + '-' + arch + '-bootstrap.tar.gz', MAX_BOOTSTRAP)
    require(isinstance(selector, dict) and isinstance(source_sha256, str) and HEX.fullmatch(source_sha256)
            and type(source_size) is int and 0 < source_size <= 128 * GIB, Stage.SUBJECT)
    if selector == {'kind': 'platform_images'}:
        row = platform_images
    elif set(selector) == {'kind', 'architecture'} and selector['kind'] == 'bootstrap' and selector['architecture'] in ('amd64', 'arm64'):
        row = bootstraps[selector['architecture']]
    elif selector == {'kind': 'offline_set'}:
        row = {'name': binding['platform_tag'] + '-offline-set.json', 'sha256': binding['document_sha256'], 'bytes': len(document_bytes)}
    else:
        raise Failure(Stage.SUBJECT, Code.INVALID)
    require(source_sha256 == row['sha256'] and source_size == row['bytes'], Stage.SUBJECT, Code.MISMATCH)
    return {'name':row['name'],'destination':'tos://buildpack/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+row['name'],
            'url':'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages/'+source_sha256+'/'+row['name']}


def select_subject(document_bytes, cnb_bytes, published_bytes, binding, selector, *, source_sha256, source_size):
    try:
        return _select_subject(document_bytes, cnb_bytes, published_bytes, binding, selector, source_sha256, source_size)
    except Failure:
        raise
    except Exception:
        raise Failure(Stage.SUBJECT, Code.INVALID) from None


def upload(envelope, document_bytes, cnb_bytes, published_bytes, *, verified_memfd_client_sha256=None, runner=None, public_open=None, memory_factory=None):
    runner = runner or ProcessRunner()
    public_open = public_open or _public_open
    memory_factory = memory_factory or MemoryConfig
    descriptors = []
    config = None
    active_stage = Stage.INPUT
    try:
        with _session():
            _authority()
            config = validate_envelope(envelope)
            selected = select_subject(document_bytes, cnb_bytes, published_bytes, envelope['binding'], envelope['subject'],
                                      source_sha256=envelope['source_sha256'], source_size=envelope['source_size'])
            require_linux()
            require(isinstance(verified_memfd_client_sha256, str) and HEX.fullmatch(verified_memfd_client_sha256)
                    and verified_memfd_client_sha256 == envelope['client_sha256'], Stage.MEMORY, Code.UNVERIFIED)
            active_stage = Stage.CLIENT
            client = _regular(envelope['client_path'], active_stage, executable=True); descriptors.append(client)
            client_identity = _identity(client)
            require(client_identity[2] <= 256 * 1024 * 1024 and _hash(client) == envelope['client_sha256'], active_stage, Code.MISMATCH)
            header = os.read(client, 64); os.lseek(client, 0, os.SEEK_SET)
            require(len(header) == 64 and header[:6] == b'\x7fELF\x02\x01' and struct.unpack_from('<H', header, 18)[0] == 62, active_stage, Code.IDENTITY)
            active_stage = Stage.SOURCE
            source = _regular(envelope['source_path'], active_stage); descriptors.append(source)
            source_identity = _identity(source)
            require(source_identity[2] == envelope['source_size'] and _hash(source) == envelope['source_sha256'], active_stage, Code.MISMATCH)
            active_stage = Stage.DISK
            minimum = 2 * envelope['source_size'] + GIB
            parent = Path(envelope['source_path']).parent
            # Source already occupies disk; free space is only the extra readback.
            require(envelope['disk_budget_bytes'] >= minimum
                    and shutil.disk_usage(parent).free >= envelope['source_size'] + GIB, active_stage)
            checksum, size = envelope['source_sha256'], envelope['source_size']
            destination, url = selected['destination'], selected['url']
            active_stage = Stage.MEMORY
            with tempfile.TemporaryDirectory(prefix='cnb-tos-readback-', dir=parent) as temporary:
                os.chmod(temporary, 0o700)
                with memory_factory(config) as config_path:
                    config[:] = b'\x00' * len(config)
                    option = '-conf=' + config_path
                    def call(stage, arguments, guard=None):
                        _check_file(client, envelope['client_path'], envelope['client_sha256'], client_identity, Stage.CLIENT)
                        try:
                            return runner([envelope['client_path'], *arguments, option], timeout=COMMAND_SECONDS,
                                          cwd=temporary, guard=guard)
                        except Failure as error:
                            raise Failure(stage, error.code) from None
                        except Exception:
                            raise Failure(stage, Code.TOOL) from None
                    result = call(Stage.STAT, ['stat', destination])
                    created = result.returncode != 0
                    if created:
                        require(stat_is_missing(result), Stage.STAT, Code.TOOL)
                        _check_file(source, envelope['source_path'], checksum, source_identity, Stage.SOURCE)
                        result = call(Stage.UPLOAD, ['cp', envelope['source_path'], destination, '-vchecksum'])
                        require(result.returncode == 0, Stage.UPLOAD, Code.TOOL)
                    readback = Path(temporary) / 'readback'
                    def budget_guard():
                        require(shutil.disk_usage(parent).free >= GIB, Stage.DISK, Code.IO)
                        # Includes temporary download names and CLI logs/checkpoints.
                        total = 0
                        for root, dirs, files in os.walk(temporary, followlinks=False):
                            for name in files:
                                path = Path(root) / name
                                require(not path.is_symlink(), Stage.AUTH_READBACK, Code.IO)
                                total += path.stat().st_size
                                require(total <= size + 16 * MAX_TOOL_OUTPUT, Stage.AUTH_READBACK, Code.MISMATCH)
                    result = call(Stage.AUTH_READBACK, ['cp', destination, str(readback), '-vchecksum'], budget_guard)
                    require(result.returncode == 0, Stage.AUTH_READBACK, Code.TOOL)
                    downloaded = _regular(readback, Stage.AUTH_READBACK); descriptors.append(downloaded)
                    require(os.fstat(downloaded).st_size == size and _hash(downloaded) == checksum, Stage.AUTH_READBACK, Code.MISMATCH)
                    active_stage = Stage.PUBLIC_READBACK
                    with public_open(Request(url, headers={'Accept-Encoding': 'identity'}), timeout=60) as response:
                        _stream_verify(response, checksum, size)
                    _check_file(source, envelope['source_path'], checksum, source_identity, Stage.SOURCE)
                # Close readback before deleting our private directory.
                os.close(descriptors.pop())
            return {'schema_version': 1, 'ok': True, 'test_only': True,'execution_test_only':True,
                    'input_contract_mode':json.loads(cnb_bytes).get('offline_continuation',{}).get('input_contract_mode','test'),
                    'binding': dict(envelope['binding']), 'subject': dict(envelope['subject']),
                    'state': 'created' if created else 'reused',
                    'sha256': checksum, 'size': size, 'destination': destination, 'url': url,
                    'authenticated_whole_object_verified': True, 'public_whole_object_verified': True}
    except Failure:
        raise
    except Exception:
        raise Failure(active_stage, Code.IO) from None
    finally:
        if config is not None:
            config[:] = b'\x00' * len(config)
        for descriptor in descriptors:
            os.close(descriptor)

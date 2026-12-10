#!/usr/bin/env python3
"""Prepare the signed-package publisher input from completed current CNB delivery.

No keys are generated, no images are rebuilt, and original release/SDK evidence
is retained. Signing is performed separately by cmd/offline-package.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import tempfile
from urllib.request import Request

import continuation_contract as contract
import offline_continuation as continuation
import offline_inputs
import offline_wire
import oci_archive
import remote_storage_ranges

RESERVE = 1024 ** 3
MAX_PACKAGE = 40 * 1024 ** 3
MAX_EXPANDED = 80 * 1024 ** 3
MAX_BUNDLE_METADATA = 16 * 1024 ** 2


def require(ok, reason='current signed offline source rejected'):
    if not ok:
        raise ValueError(reason)


def regular(path, directory=False):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)), 'linked source path rejected')
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def name(value):
    require(isinstance(value, str) and value and '\\' not in value and not any(ord(c) < 32 for c in value))
    path = PurePosixPath(value)
    require(value != '.' and not path.is_absolute() and '..' not in path.parts and str(path) == value)
    return value


def decode(raw, max_bytes=contract.MAX_META):
    def unique(rows):
        result = {}
        for key, value in rows:
            require(key not in result, 'duplicate metadata key rejected')
            result[key] = value
        return result
    require(isinstance(raw, bytes) and 0 < len(raw) <= max_bytes)
    result = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(result, dict))
    return result


def read(resolver, reference):
    contract.validate_ref(reference)
    raw = resolver.read(reference)
    require(isinstance(raw, bytes) and len(raw) == reference['size']
            and hashlib.sha256(raw).hexdigest() == reference['sha256'], 'immutable public metadata differs')
    return raw


def accepted(result_ref, release, online_sha256, lock_sha256, resolver, online_validator):
    """Recheck the completed result against exact current inputs and real jobs."""
    require(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', release)
            and contract.digest(online_sha256) and contract.digest(lock_sha256))
    require(result_ref.get('kind') == 'https', 'completed public result reference required')
    result_raw = read(resolver, result_ref); result = decode(result_raw)
    require(result.get('schema_version') == 2 and result.get('kind') == 'rainbond-offline-continuation-result'
            and result.get('state') == 'verified' and result.get('ready') is True
            and result.get('customer_deployed') is False and result.get('fixture_only') is not True)
    require(result['original_online_manifest']['sha256'] == online_sha256
            and result['original_lock']['sha256'] == lock_sha256, 'completed delivery uses different current inputs')
    lock_raw = read(resolver, result['original_lock']); lock = decode(lock_raw)
    require(hashlib.sha256(lock_raw).hexdigest() == lock_sha256 and lock.get('release') == release,
            'original lock bytes or release differ')
    online_validator = offline_inputs.bind_online_validator(lock_raw, online_validator)
    online_raw = read(resolver, result['original_online_manifest']); online = decode(online_raw)
    require(online.get('release') == release and online.get('lock_sha256') == lock_sha256)
    cnb_raw = read(resolver, result['offline_cnb']); cnb = decode(cnb_raw)
    require(continuation.verify_projection(cnb) == online_raw, 'offline packages use a different online inventory')
    require(cnb['offline_continuation'].get('input_contract_mode') == 'production'
            and cnb.get('fixture_only') is not True and cnb.get('test_only') is not True,
            'test-only inputs cannot produce a release package')
    require(set(cnb['images']) == set(oci_archive.ROLES)
            and set(cnb['image_architectures']) == set(oci_archive.ROLES), 'all five current image roles are required')
    for role in oci_archive.ROLES:
        require(oci_archive.IMAGE.fullmatch(cnb['images'][role]) is not None)
        require(cnb['image_architectures'][role] == (['amd64'] if role == 'php_builder' else list(oci_archive.ARCHES)),
                'current complete image architectures differ')
    descriptor_raw = read(resolver, result['offline_descriptor']); descriptor = decode(descriptor_raw)
    require(descriptor.get('original_online_manifest_sha256') == online_sha256
            and descriptor.get('original_lock_sha256') == lock_sha256
            and descriptor.get('offline_cnb') == {k: v for k, v in result['offline_cnb'].items() if k != 'kind'})
    require(set(result['native_consumers']) == set(oci_archive.ARCHES))
    receipts, records, expectations = {}, {}, {}
    for arch in oci_archive.ARCHES:
        item = result['native_consumers'][arch]
        require(item['receipt'].get('kind') == 'https', 'public native receipt required')
        receipts[arch] = read(resolver, item['receipt']); receipt = decode(receipts[arch])
        require(receipt.get('fixture_only') is not True and receipt.get('original_roi_binary_help_executed') is True
                and receipt.get('platform19_graph_verified') is True, 'actual native consumption evidence required')
        expectations[arch] = {**item['producer'], 'jobs': {arch: item['job_id']}}
        records[arch] = resolver.records(item['producer'])
    continuation.finalize_acceptance(descriptor_raw, receipts, records, expectations,
        original_platform_records=resolver.records({k: v for k, v in descriptor['original_platform_producer'].items() if k != 'jobs'}),
        original_online_bytes=online_raw, online_validator=online_validator, original_lock_bytes=lock_raw)
    for row in cnb['packages']:
        require(row['name'] == 'cnb-' + ('packages' if row['kind'] == 'dependencies' else 'images')
                + '-' + row['architecture'] + '.tar.gz')
        require(type(row['size']) is int and 0 < row['size'] <= MAX_PACKAGE and contract.digest(row['sha256']))
        contract.https(row['url'])
    return cnb_raw, cnb


def download_package(row, destination):
    """Read every anonymous public byte; a successful range probe grants no reuse."""
    count = 0; digest = hashlib.sha256()
    with remote_storage_ranges.open_public(Request(row['url']), max_bytes=row['size'], expected_size=row['size']) as source:
        with destination.open('xb') as output:
            while body := source.read(1024 ** 2):
                count += len(body); require(count <= row['size'])
                require(shutil.disk_usage(destination.parent).free >= len(body) + RESERVE, 'insufficient download disk')
                output.write(body); digest.update(body)
    require(count == row['size'] and digest.hexdigest() == row['sha256'], 'public package size or SHA256 differs')


def verified_package(path, row):
    path = regular(path)
    require(path.stat().st_size == row['size'] and oci_archive.sha(path) == row['sha256'],
            'downloaded current package size or SHA256 differs')


def verify_sdk(path, cnb, arch):
    """Retain original SDK archive bytes, checking every active raw dependency."""
    seen = set(); files = {}; manifest = None; total = 0
    with tarfile.open(path, 'r|gz') as archive:
        for member in archive:
            relative = name(member.name)
            require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None and member.size >= 0 and relative not in seen and len(seen) < 50000,
                    'unsafe SDK archive member')
            seen.add(relative); total += member.size; require(total <= MAX_EXPANDED, 'SDK expansion exceeds bound')
            source = archive.extractfile(member); require(source is not None)
            if relative == 'manifest.json':
                require(member.size <= contract.MAX_META); manifest = decode(source.read(contract.MAX_META + 1))
            else:
                digest = hashlib.sha256(); count = 0
                while body := source.read(1024 ** 2): count += len(body); digest.update(body)
                require(count == member.size); files[relative] = digest.hexdigest()
    require(manifest is not None and isinstance(manifest.get('artifacts'), list))
    archived = {}
    for item in manifest['artifacts']:
        relative = name(item['path'])
        require(relative not in archived and item.get('architectures') == [arch]
                and contract.digest(item.get('sha256')), 'SDK architecture or inventory differs')
        archived[relative] = item['sha256']
    require(archived and files == archived, 'SDK original inventory or raw bytes differ')
    required = {item['path']: item['sha256'] for item in cnb['artifacts'] if arch in item['architectures']}
    require(required and all(archived.get(path) == digest and contract.digest(digest) for path, digest in required.items()),
            'SDK does not cover every current raw dependency')


def extract_images(path, destination):
    destination.mkdir(mode=0o700); seen = set(); total = 0
    with tarfile.open(path, 'r|gz') as archive:
        for member in archive:
            relative = name(member.name)
            require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None and member.size >= 0 and relative not in seen and len(seen) < 50000
                    and (relative in ('index.json', 'oci-layout') or re.fullmatch(r'blobs/sha256/[a-f0-9]{64}', relative)),
                    'unsafe OCI archive member')
            seen.add(relative); total += member.size; require(total <= MAX_EXPANDED, 'OCI expansion exceeds bound')
            require(shutil.disk_usage(destination).free >= member.size + RESERVE, 'insufficient OCI expansion disk')
            target = destination / relative; target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = archive.extractfile(member); require(source is not None)
            with target.open('xb') as output: shutil.copyfileobj(source, output, 1024 ** 2)
            require(target.stat().st_size == member.size); target.chmod(0o644)


def require_transportable_graph(layout):
    # go-containerregistry's index writer currently omits the old RC artifact
    # media type. Refuse it before signing, preserving the complete source graph.
    seen = set()
    def walk(descriptor, depth=0):
        require(depth <= 16)
        require(descriptor['mediaType'] != oci_archive.ARTIFACT_TYPE,
                'legacy OCI artifact manifest transport is unsupported')
        digest = descriptor['digest']
        if digest in seen: return
        seen.add(digest)
        if descriptor['mediaType'] in oci_archive.INDEX_TYPES | oci_archive.IMAGE_TYPES:
            document = oci_archive.metadata(layout / 'blobs/sha256' / digest.split(':', 1)[1])
            for child in document.get('manifests', []): walk(child, depth + 1)
            if document.get('subject'): walk(document['subject'], depth + 1)
    for descriptor in oci_archive.metadata(layout / 'index.json')['manifests']: walk(descriptor)


def prepare(result_ref, release, online_sha256, lock_sha256, key_id, platform_range, work, *,
            resolver=None, downloader=None, online_validator=None):
    work = Path(work).absolute(); regular(work.parent, directory=True)
    require(not work.exists() and not work.is_symlink(), 'destination already exists')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', key_id)
            and isinstance(platform_range, str) and platform_range.strip() and len(platform_range) <= 256
            and not any(ord(c) < 32 for c in platform_range))
    owned = False
    try:
        with tempfile.TemporaryDirectory(prefix='.offline-bundle-', dir=work.parent) as metadata:
            resolver = resolver or offline_inputs.Resolver(metadata, dict(os.environ))
            if online_validator is None:
                import online, inventory, buildkit_proof
                online_validator = lambda value: online.verify(value, inventory, buildkit_proof)
            cnb_raw, cnb = accepted(result_ref, release, online_sha256, lock_sha256, resolver, online_validator)
            required = 2 * sum(row['size'] for row in cnb['packages']) + RESERVE
            require(shutil.disk_usage(work.parent).free >= required, 'insufficient package preparation disk')
            work.mkdir(mode=0o700); owned = True
            source = work / 'payload'; source.mkdir(mode=0o700)
            packages = source / 'packages'; packages.mkdir(mode=0o700)
            for row in cnb['packages']:
                destination = work / row['name']; (downloader or download_package)(row, destination)
                verified_package(destination, row)
                if row['kind'] == 'dependencies':
                    verify_sdk(destination, cnb, row['architecture']); destination.rename(packages / row['name'])
                else:
                    extract_images(destination, source / 'images')
                    oci_archive.verify_layout(source / 'images', cnb['images'], cnb['image_architectures'])
                    require_transportable_graph(source / 'images')
                    destination.unlink()
            (source / 'cnb-release.json').write_bytes(cnb_raw)
            (source / 'cnb-release.json.sha256').write_text(hashlib.sha256(cnb_raw).hexdigest() + '  cnb-release.json\n')
            payload_paths = [p for p in source.rglob('*') if p.is_file()]
            payload_bytes = sum(p.stat().st_size for p in payload_paths)
            # Build retains its complete output while Inspect extracts another
            # payload copy. Include tar headers/padding plus both copies of the
            # bounded signed manifest; source bytes already occupy the disk.
            tar_overhead = (len(payload_paths) + 3) * 1024
            archive_bound = payload_bytes + MAX_BUNDLE_METADATA + tar_overhead
            require(archive_bound <= MAX_PACKAGE, 'signed archive exceeds upload ceiling')
            signing_space = archive_bound + payload_bytes + MAX_BUNDLE_METADATA + RESERVE
            require(shutil.disk_usage(work).free >= signing_space, 'insufficient signing and verification disk')
            manifest = {'schema_version': 1, 'protocol': 1, 'kind': 'build-environment', 'version': release,
                'platform_range': platform_range, 'key_id': key_id, 'architectures': list(oci_archive.ARCHES),
                'cnb_manifest': 'cnb-release.json', 'images_path': 'images', 'dependencies_path': 'packages', 'files': {}}
            config = work / 'bundle-config.json'; config.write_bytes(continuation.canonical(manifest) + b'\n')
            result = {'schema_version': 1, 'kind': 'rainbond-signed-offline-source', 'source': str(source),
                'manifest': str(config), 'release': release, 'key_id': key_id, 'platform_range': platform_range,
                'online_manifest_sha256': online_sha256,
                'lock_sha256': lock_sha256, 'offline_cnb_sha256': hashlib.sha256(cnb_raw).hexdigest(),
                'continuation_result_sha256': result_ref['sha256'], 'images': cnb['images'], 'packages': cnb['packages'],
                'public_downloads_verified': True, 'signed': False, 'platform_deployed': False}
            (work / 'source-receipt.json').write_bytes(continuation.canonical(result) + b'\n')
            return result
    except BaseException:
        if owned: shutil.rmtree(work)
        raise



def metadata_file(path, max_bytes):
    path = regular(path)
    require(0 < path.stat().st_size <= max_bytes, 'receipt metadata exceeds its bound')
    raw = path.read_bytes()
    return raw, decode(raw, max_bytes)


def current_job(environment, job_name, resolver):
    repository = environment.get('GITHUB_REPOSITORY')
    require(isinstance(repository, str) and contract.REPOSITORY.fullmatch(repository) is not None)
    numbers = [environment.get(key, '') for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')]
    require(all(isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) for value in numbers))
    run_id, attempt = (int(value) for value in numbers)
    source_sha, runner = environment.get('GITHUB_SHA'), environment.get('RUNNER_NAME')
    require(contract.commit(source_sha) and isinstance(runner, str) and 0 < len(runner) <= 500
            and isinstance(job_name, str) and 0 < len(job_name) <= 500
            and not any(c in runner + job_name for c in ('\r', '\n', '\x00'))
            and (job_name == 'signed-offline-bundle' or job_name.endswith(' / signed-offline-bundle')))
    path = '/repos/' + repository + '/actions/runs/' + str(run_id) + '/attempts/' + str(attempt)
    run = resolver.api(path)
    require(isinstance(run, dict))
    identity = {'repository': repository, 'run_id': run_id, 'attempt': attempt,
                'source_sha': source_sha, 'workflow_path': run.get('path')}
    contract.validate_identity(identity)
    require(identity['workflow_path'] == environment.get('EXPECTED_PRODUCER_WORKFLOW_PATH'),
            'current publisher caller workflow path differs from configured identity')
    records = resolver.records(identity)
    require(isinstance(records, dict) and isinstance(records.get('run'), dict)
            and isinstance(records.get('jobs'), list) and len(records['jobs']) <= 500)
    observed = records['run']
    require(observed.get('id') == run_id and observed.get('run_attempt') == attempt
            and observed.get('head_sha') == source_sha and observed.get('repository', {}).get('full_name') == repository
            and observed.get('path') == identity['workflow_path'] and observed.get('status') == 'in_progress'
            and observed.get('conclusion') is None, 'current publisher run identity or state differs')
    rows = records['jobs']
    require(all(isinstance(row, dict) and contract.positive(row.get('id')) for row in rows)
            and len({row['id'] for row in rows}) == len(rows), 'publisher job records are invalid')
    selected = [row for row in rows if row.get('name') == job_name]
    require(len(selected) == 1, 'exact current publisher job name is missing or ambiguous')
    job = selected[0]
    require(job.get('run_id') == run_id and job.get('run_attempt') == attempt
            and job.get('status') == 'in_progress' and job.get('conclusion') is None
            and job.get('runner_name') == runner, 'current publisher job identity or runner differs')
    return identity, job['id']


def finalize_receipt(archive, publisher_result, source_receipt, job_name, environment, *, resolver=None):
    """Bind an already successful Go publisher result to exact bytes and live provenance.

    The producing job is still in progress. Consumers must independently require
    its final completed-success state; this receipt does not certify that future.
    """
    archive = regular(archive)
    _, published = metadata_file(publisher_result, 65536)
    require(set(published) == {'sha256', 'size', 'files'} and contract.digest(published['sha256'])
            and type(published['size']) is int and 0 < published['size'] <= MAX_PACKAGE
            and type(published['files']) is int and 0 < published['files'] <= 100000)
    require(archive.stat().st_size == published['size'] and oci_archive.sha(archive) == published['sha256'],
            'signed publisher archive bytes or size differ')
    with tarfile.open(archive, 'r|') as stream:
        first = stream.next()
        require(first is not None and first.name == 'bundle.json' and first.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                and first.sparse is None and 0 < first.size <= MAX_BUNDLE_METADATA, 'signed bundle manifest is unavailable')
        source = stream.extractfile(first); require(source is not None)
        manifest_raw = source.read(MAX_BUNDLE_METADATA + 1); manifest = decode(manifest_raw, MAX_BUNDLE_METADATA)
        second = stream.next()
        require(second is not None and second.name == 'bundle.sig' and second.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                and second.sparse is None and 0 < second.size <= 1024, 'signed bundle signature is unavailable')
        source = stream.extractfile(second); require(source is not None)
        signature = base64.b64decode(source.read(1025).strip(), validate=True)
        require(len(signature) == 64, 'signed bundle signature format differs')
    source_raw, prepared = metadata_file(source_receipt, contract.MAX_META)
    fields = ('online_manifest_sha256', 'lock_sha256', 'offline_cnb_sha256', 'continuation_result_sha256')
    require(prepared.get('schema_version') == 1 and prepared.get('kind') == 'rainbond-signed-offline-source'
            and prepared.get('public_downloads_verified') is True and prepared.get('signed') is False
            and prepared.get('platform_deployed') is False and all(contract.digest(prepared.get(key)) for key in fields)
            and isinstance(prepared.get('release'), str)
            and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', prepared['release']), 'verified production source receipt differs')
    require(manifest.get('schema_version') == 1 and manifest.get('protocol') == 1
            and manifest.get('kind') == 'build-environment' and manifest.get('version') == prepared['release']
            and manifest.get('key_id') == prepared.get('key_id') and isinstance(manifest.get('key_id'), str)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', manifest['key_id'])
            and manifest.get('platform_range') == prepared.get('platform_range')
            and isinstance(manifest.get('platform_range'), str) and manifest['platform_range']
            and isinstance(manifest.get('files'), dict) and len(manifest['files']) == published['files'],
            'signed bundle and verified source identities differ')
    cnb_path = manifest.get('cnb_manifest') or 'cnb-release.json'
    require(isinstance(cnb_path, str) and manifest['files'].get(cnb_path, {}).get('sha256') == prepared['offline_cnb_sha256'],
            'signed CNB descriptor differs from verified source')
    if resolver is None:
        with tempfile.TemporaryDirectory(prefix='offline-receipt-') as directory:
            producer, job_id = current_job(environment, job_name, offline_inputs.Resolver(directory, dict(environment)))
    else:
        producer, job_id = current_job(environment, job_name, resolver)
    return {'schema_version': 1, 'kind': 'rainbond-signed-offline-bundle-receipt',
        'bundle_kind': manifest['kind'], 'version': manifest['version'], 'key_id': manifest['key_id'],
        'archive': {'file': archive.name, **published, 'bundle_manifest_sha256': hashlib.sha256(manifest_raw).hexdigest()},
        'source_receipt_sha256': hashlib.sha256(source_raw).hexdigest(),
        'source': {key: prepared[key] for key in ('release', *fields)}, 'producer': producer, 'job_id': job_id,
        'job_name': job_name, 'publisher_workflow_path': '.github/workflows/cnb-offline-bundle.yml',
        'producer_final_success_verified': False, 'signed': True, 'signature_verified': True,
        'public_downloads_verified': True, 'platform_deployed': False}


def artifact_reference(archive, artifact_id, artifact_name, environment, *, max_bytes=MAX_PACKAGE):
    archive = regular(archive)
    require(0 < archive.stat().st_size <= max_bytes, 'artifact file exceeds its bound')
    reference = {'kind': 'github_artifact', 'repository': environment['GITHUB_REPOSITORY'],
        'run_id': int(environment['GITHUB_RUN_ID']), 'attempt': int(environment['GITHUB_RUN_ATTEMPT']),
        'artifact_id': int(artifact_id), 'name': artifact_name, 'file': archive.name,
        'sha256': oci_archive.sha(archive), 'size': archive.stat().st_size}
    contract.validate_ref(reference, max_bytes=max_bytes)
    return reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_parser = commands.add_parser('prepare')
    for field in ('result-ref', 'release', 'online-sha256', 'lock-sha256', 'key-id', 'platform-range', 'work-dir'):
        prepare_parser.add_argument('--' + field, required=True)
    reference_parser = commands.add_parser('artifact-ref')
    for field in ('archive', 'artifact-id', 'artifact-name', 'source-receipt', 'archive-receipt'):
        reference_parser.add_argument('--' + field, required=True)
    receipt_parser = commands.add_parser('finalize-receipt')
    for field in ('archive', 'publisher-result', 'source-receipt', 'job-name', 'output'):
        receipt_parser.add_argument('--' + field, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'artifact-ref':
            reference = artifact_reference(args.archive, args.artifact_id, args.artifact_name, os.environ)
            source_ref = artifact_reference(args.source_receipt, args.artifact_id, args.artifact_name, os.environ, max_bytes=contract.MAX_META)
            receipt_ref = artifact_reference(args.archive_receipt, args.artifact_id, args.artifact_name, os.environ, max_bytes=contract.MAX_META)
            _, receipt = metadata_file(args.archive_receipt, contract.MAX_META)
            require(receipt.get('kind') == 'rainbond-signed-offline-bundle-receipt'
                    and isinstance(receipt.get('archive'), dict)
                    and all(receipt['archive'].get(key) == reference[key] for key in ('sha256', 'size', 'file'))
                    and receipt.get('source_receipt_sha256') == source_ref['sha256'],
                    'artifact references differ from finalized archive/source receipt')
            output = os.environ.get('GITHUB_OUTPUT')
            require(output is not None)
            with open(output, 'a') as stream:
                stream.write('bundle_ref=' + offline_wire.encode_ref(reference) + '\n')
                stream.write('source_receipt_ref=' + offline_wire.encode_ref(source_ref) + '\n')
                stream.write('archive_receipt_ref=' + offline_wire.encode_ref(receipt_ref) + '\n')
                stream.write('archive_sha256=' + reference['sha256'] + '\n')
                stream.write('archive_size=' + str(reference['size']) + '\n')
        elif args.command == 'finalize-receipt':
            receipt = finalize_receipt(args.archive, args.publisher_result, args.source_receipt, args.job_name, os.environ)
            destination = Path(args.output).absolute(); regular(destination.parent, directory=True)
            with destination.open('xb') as output:
                output.write(continuation.canonical(receipt) + b'\n')
        else:
            result = prepare(offline_wire.decode_ref(args.result_ref), args.release, args.online_sha256,
                args.lock_sha256, args.key_id, args.platform_range, args.work_dir)
            print(json.dumps({'stage': 'offline_bundle_source_verified', 'offline_cnb_sha256': result['offline_cnb_sha256'],
                              'signed': False, 'platform_deployed': False}))
        return 0
    except Exception:
        print(json.dumps({'stage': 'offline_bundle_failed', 'phase': args.command, 'platform_deployed': False}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

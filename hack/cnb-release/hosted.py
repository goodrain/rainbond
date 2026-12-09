#!/usr/bin/env python3
"""Split CNB preparation into bounded-disk standard hosted-runner jobs."""
import argparse
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.request import Request

import inventory
import buildkit_proof
import release

SELECTORS = {('dependencies', 'amd64'), ('dependencies', 'arm64'), ('images', 'all')}


def _load(path):
    with Path(path).open(encoding='utf-8') as stream:
        return json.load(stream)


def _base(path):
    manifest = _load(path)
    inventory.validate_manifest(manifest)
    if not re.fullmatch(r'[a-f0-9]{16}', manifest.get('snapshot', '')) or not release.RELEASE.fullmatch(manifest.get('release', '')):
        raise ValueError('invalid base release snapshot')
    mirror = manifest.get('dependency_mirror', '')
    inventory._uri(mirror, prefix=True)
    suffix = '/releases/' + manifest['snapshot'] + '/dependencies'
    if not mirror.endswith(suffix):
        raise ValueError('dependency mirror does not match base snapshot')
    return manifest, release.sha256(path)


def _tos(prefix, snapshot):
    result = prefix.rstrip('/') + '/releases/' + snapshot
    if not re.fullmatch(r'tos://[a-z0-9-]+/[A-Za-z0-9/_-]+', result):
        raise ValueError('invalid immutable TOS prefix')
    return result


def _package_url(manifest, checksum, name):
    return manifest['dependency_mirror'].removesuffix('/dependencies') + '/packages/' + checksum + '/' + name


def _name(kind, arch):
    return 'cnb-' + ('packages' if kind == 'dependencies' else 'images') + '-' + arch + '.tar.gz'


def _bundle_dependencies(manifest, arch, work, output, destination, tosutil):
    selected = sorted((copy.deepcopy(item) for item in manifest['artifacts'] if arch in item['architectures']), key=lambda item: item['path'])
    if not selected:
        raise ValueError('base manifest has no dependencies for this architecture')
    resources = work / 'resources'
    resources.mkdir()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.cnb-stream-', delete=False) as raw:
            temporary = Path(raw.name)
            with gzip.GzipFile(fileobj=raw, filename='', mode='wb', mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode='w', format=tarfile.PAX_FORMAT) as archive:
                    for artifact in selected:
                        # The downloader validates the original upstream SHA256/SHA512
                        # before exposing the one resource that occupies local disk.
                        single = copy.deepcopy(manifest)
                        single['artifacts'] = [artifact]
                        inventory.download_artifacts(single, resources)
                        path = inventory._safe_local(resources, artifact['path'])
                        try:
                            if inventory._verify_file(path, inventory._checksums(artifact, require_complete=True)) != artifact['sha256']:
                                raise ValueError('dependency checksum differs before upload')
                            release.upload_verified(path, destination + '/dependencies/' + artifact['path'], tosutil)
                            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                            with os.fdopen(descriptor, 'rb') as stream:
                                reader = inventory._HashingReader(stream)
                                member = tarfile.TarInfo(artifact['path'])
                                member.mode = 0o644
                                member.size = os.fstat(stream.fileno()).st_size
                                archive.addfile(member, reader)
                                if reader.read(1) or reader.digest.hexdigest() != artifact['sha256']:
                                    raise ValueError('dependency checksum changed while packaging')
                        finally:
                            path.unlink(missing_ok=True)
                    bundled = copy.deepcopy(manifest)
                    bundled['artifacts'] = [{**item, 'architectures': [arch]} for item in selected]
                    bundled['buildpacks'] = [item for item in manifest['buildpacks'] if item['arch'] == arch]
                    serialized = release.canonical(bundled) + b'\n'
                    member = tarfile.TarInfo('manifest.json')
                    member.mode = 0o644
                    member.size = len(serialized)
                    archive.addfile(member, io.BytesIO(serialized))
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return selected


def package(args):
    manifest, base_hash = _base(args.manifest)
    if (args.kind, args.architecture) not in SELECTORS:
        raise ValueError('invalid kind/architecture selector')
    destination = _tos(args.tos_prefix, manifest['snapshot'])
    work = Path(args.work_dir).absolute()
    if work.is_symlink() or (work.exists() and any(work.iterdir())):
        raise ValueError('work-dir must be a fresh empty directory')
    work.mkdir(parents=True, exist_ok=True)
    packages = work / 'packages'
    packages.mkdir()
    name = _name(args.kind, args.architecture)
    output = packages / name
    if args.kind == 'dependencies':
        verified = _bundle_dependencies(manifest, args.architecture, work, output, destination, args.tosutil)
    else:
        for reference in manifest.get('images', {}).values():
            if not isinstance(reference, str) or not release.IMAGE.fullmatch(reference):
                raise ValueError('all image archive references must be digest pinned')
        if not {'builder', 'run', 'php_builder', 'php_run', 'buildkit'} <= manifest.get('images', {}).keys():
            raise ValueError('missing image archive references')
        release.archive_images(manifest['images'], output)
        verified = []
    checksum = release.sha256(output)
    url = _package_url(manifest, checksum, name)
    inventory._uri(url)
    release.upload_verified(output, destination + '/packages/' + checksum + '/' + name, args.tosutil)
    with inventory._safe_open(Request(url), timeout=120) as response:
        if hashlib.file_digest(response, 'sha256').hexdigest() != checksum:
            raise ValueError('public package checksum differs after TOS upload')
    part = {'base_manifest_sha256': base_hash, 'artifacts': verified,
            'package': {'name': name, 'architecture': args.architecture, 'kind': args.kind,
                        'sha256': checksum, 'size': output.stat().st_size, 'url': url}}
    release.write_json(args.output, part)
    return part


def _json_files(directory):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('result directory must exist and not be a symlink')
    paths = sorted(directory.rglob('*.json'))
    if any(path.is_symlink() for path in paths):
        raise ValueError('result JSON must not be a symlink')
    return paths


def assemble(args):
    manifest, base_hash = _base(args.manifest)
    paths = _json_files(args.parts_dir)
    if len(paths) != 3:
        raise ValueError('exactly three package parts are required')
    base_artifacts = {item['path']: item for item in manifest['artifacts']}
    seen, verified, packages, raw_receipts = set(), {}, [], []
    for path in paths:
        part = _load(path)
        if part.get('base_manifest_sha256') != base_hash:
            raise ValueError('package part has a different base manifest snapshot')
        record = part.get('package', {})
        selector = (record.get('kind'), record.get('architecture'))
        if selector not in SELECTORS or selector in seen:
            raise ValueError('invalid or duplicate kind/architecture selector')
        seen.add(selector)
        kind, arch = selector
        checksum = record.get('sha256', '')
        if not isinstance(checksum, str) or not re.fullmatch(r'[a-f0-9]{64}', checksum):
            raise ValueError('invalid package checksum')
        name = _name(kind, arch)
        if (record.get('name') != name or type(record.get('size')) is not int or record['size'] <= 0
                or record.get('url') != _package_url(manifest, checksum, name)):
            raise ValueError('package metadata does not match base snapshot selector')
        inventory._uri(record['url'])
        artifacts = part.get('artifacts')
        if not isinstance(artifacts, list):
            raise ValueError('invalid verified artifact list')
        expected = {item['path'] for item in manifest['artifacts'] if kind == 'dependencies' and arch in item['architectures']}
        supplied = [item.get('path') for item in artifacts if isinstance(item, dict)]
        if len(supplied) != len(artifacts) or len(set(supplied)) != len(supplied) or set(supplied) != expected:
            raise ValueError('package part has missing or extra dependency artifacts')
        validation = copy.deepcopy(manifest)
        validation['artifacts'] = artifacts
        inventory.validate_manifest(validation, require_complete=True)
        for artifact in artifacts:
            original = base_artifacts[artifact['path']]
            if ({key: value for key, value in artifact.items() if key != 'sha256'} !=
                    {key: value for key, value in original.items() if key != 'sha256'}):
                raise ValueError('verified artifact metadata differs from base manifest')
            checksum = artifact['sha256']
            if original['sha256'] and checksum != original['sha256']:
                raise ValueError('verified artifact checksum differs from base manifest')
            previous = verified.get(artifact['path'])
            if previous is not None and previous != artifact:
                raise ValueError('conflicting verified artifact checksums between architectures')
            verified[artifact['path']] = artifact
        if part.get('raw_resource_receipt') is not None:
            catalog=part['raw_resource_receipt']
            if kind!='dependencies' or set(catalog)!={'sha256','size','url','architecture'} or catalog['architecture']!=arch or not re.fullmatch('[0-9a-f]{64}',str(catalog['sha256'])) or type(catalog['size']) is not int or catalog['size']<=0 or catalog['url']!=manifest['dependency_mirror'].removesuffix('/dependencies')+'/resources/'+catalog['sha256']+'/raw-resources.json':
                raise ValueError('raw resource receipt does not match its current native part')
            raw_receipts.append(copy.deepcopy(catalog))
        packages.append(record)
    if seen != SELECTORS or set(verified) != set(base_artifacts):
        raise ValueError('package parts do not cover all base manifest resources')
    result = copy.deepcopy(manifest)
    result['artifacts'] = [verified[path] for path in sorted(verified)]
    if raw_receipts:
        if {row['architecture']for row in raw_receipts}!={'amd64','arm64'}:raise ValueError('both raw resource receipts are required')
        result['raw_resource_receipts']=sorted(raw_receipts,key=lambda row:row['architecture'])
    result['packages'] = sorted(packages, key=lambda package: (package['kind'] != 'dependencies', package['architecture']))
    inventory.validate_manifest(result, require_complete=True)
    release.write_json(args.output, result)
    return result


def _public_resource(artifact, url):
    digests = {name: hashlib.new(name) for name in set(inventory._checksums(artifact)) | {'sha256'}}
    size = 0
    with inventory._safe_open(Request(url), timeout=120) as response:
        for chunk in iter(lambda: response.read(1024 * 1024), b''):
            size += len(chunk)
            for digest in digests.values(): digest.update(chunk)
    if not size or any(digests[name].hexdigest() != checksum for name, checksum in inventory._checksums(artifact).items()):
        raise ValueError('published online resource checksum differs: ' + artifact['path'])
    return digests['sha256'].hexdigest(), size


def resources(args):
    """Read-only legacy mirror inspector; missing files require the leased raw-only relay."""
    manifest, base_hash = _base(args.manifest)
    if args.architecture not in ('amd64', 'arm64'): raise ValueError('native resource architecture required')
    verified, checks = [], []
    for artifact in manifest['artifacts']:
        if args.architecture not in artifact['architectures']: continue
        item = copy.deepcopy(artifact)
        url = manifest['dependency_mirror'].rstrip('/') + '/' + item['path']
        checksum, size = _public_resource(item, url)
        item['sha256'] = checksum
        verified.append(item)
        checks.append({'path': item['path'], 'sha256': checksum, 'bytes': size, 'url': url, 'reused': True})
    if not verified: raise ValueError('no dependencies for native resource architecture')
    result = {'schema_version': 1, 'base_manifest_sha256': base_hash, 'kind': 'resources',
              'architecture': args.architecture, 'artifacts': verified, 'resource_checks': checks}
    release.write_json(args.output, result)
    return result


def _online_lock(args):
    path = getattr(args, 'lock', None)
    if path is None:
        raise ValueError('online release candidate requires an explicit dependency lock')
    path = Path(path)
    if not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('online candidate lock must be an unlinked regular file')
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def assemble_online(args):
    import online
    manifest, base_hash = _base(args.manifest)
    lock, lock_hash = _online_lock(args)
    online.candidate_inputs(manifest, lock, lock_hash)
    original = {item['path']: item for item in manifest['artifacts']}
    verified, arches = {}, set()
    paths = _json_files(args.parts_dir)
    if len(paths) != 2: raise ValueError('both native raw resource parts required')
    for path in paths:
        part = _load(path); arch = part.get('architecture')
        if (part.get('schema_version') != 1 or part.get('kind') != 'resources' or part.get('base_manifest_sha256') != base_hash
            or arch not in ('amd64', 'arm64') or arch in arches): raise ValueError('online resource part identity differs')
        arches.add(arch)
        expected = {p for p, a in original.items() if arch in a['architectures']}
        artifacts, checks = part.get('artifacts', []), part.get('resource_checks', [])
        if len(artifacts) != len(expected) or {a.get('path') for a in artifacts} != expected:
            raise ValueError('online part must cover every native dependency')
        if len(checks) != len(expected) or {a.get('path') for a in checks} != expected:
            raise ValueError('whole raw dependency availability evidence required')
        rows = {row['path']: row for row in checks}
        validation = copy.deepcopy(manifest); validation['artifacts'] = artifacts
        inventory.validate_manifest(validation, require_complete=True)
        for artifact in artifacts:
            name = artifact['path']; old = original[name]; row = rows[name]
            if {k:v for k,v in old.items() if k != 'sha256'} != {k:v for k,v in artifact.items() if k != 'sha256'}:
                raise ValueError('online resource metadata changed')
            if old['sha256'] and old['sha256'] != artifact['sha256']: raise ValueError('online checksum changed')
            if name in verified and verified[name] != artifact: raise ValueError('conflicting native dependency checksums')
            if (row.get('sha256') != artifact['sha256'] or type(row.get('bytes')) is not int or row['bytes'] <= 0
                or row.get('url') != manifest['dependency_mirror'].rstrip('/') + '/' + name): raise ValueError('online readback differs')
            verified[name] = artifact
    if arches != {'amd64', 'arm64'} or set(verified) != set(original): raise ValueError('full online dependency set required')
    result = copy.deepcopy(manifest); result['artifacts'] = [verified[p] for p in sorted(verified)]
    result['packages'] = []
    result['offline_evidence'] = {'status': 'pending', 'current_images_archived': False, 'original_packages': []}
    def query(*values):
        return subprocess.run(['crane', *values], check=True, capture_output=True, timeout=120).stdout
    # This repeats real public availability at the assembly boundary and records all native manifests/configs.
    result = online.capture_candidate(result, base_hash, inventory, query, lock, lock_hash)
    online.verify_candidate(result, inventory, buildkit_proof, lock, lock_hash, require_native=False)
    release.write_json(args.output, result)
    return result


def merge_smoke(args):
    base = _load(args.manifest)
    if not isinstance(base, dict):
        raise ValueError('smoke base manifest must be an object')
    paths = _json_files(args.results_dir)
    if len(paths) != 2:
        raise ValueError('both architecture smoke results are required')
    native_fields = {'smoke_architectures', 'buildkit_smoke', 'all_version_smoke'}
    expected = {key: value for key, value in base.items() if key not in native_fields}
    architectures = set()
    proofs = {}
    version_proofs = {}
    for path in paths:
        result = _load(path)
        if not isinstance(result, dict) or {key: value for key, value in result.items() if key not in native_fields} != expected:
            raise ValueError('smoke result changed the base manifest')
        arches = result.get('smoke_architectures')
        if not isinstance(arches, list) or len(arches) != 1 or arches[0] not in ('amd64', 'arm64') or arches[0] in architectures:
            raise ValueError('invalid or duplicate smoke architecture')
        arch = arches[0]
        supplied = result.get('buildkit_smoke')
        if not isinstance(supplied, dict) or set(supplied) != {arch}:
            raise ValueError('smoke result must contain exactly its own architecture BuildKit proof')
        buildkit_proof.validate_result(base, supplied[arch], arch)
        proofs[arch] = copy.deepcopy(supplied[arch])
        if 'all_version_smoke' in result:
            import selectable_smoke
            versioned = result['all_version_smoke']
            if not isinstance(versioned, dict) or set(versioned) != {arch}:
                raise ValueError('all-version receipt must contain exactly its native architecture')
            selectable_smoke.validate_receipt(base, arch, versioned[arch])
            version_proofs[arch] = copy.deepcopy(versioned[arch])
        architectures.add(arch)
    if architectures != {'amd64', 'arm64'}:
        raise ValueError('both smoke architectures must pass')
    if version_proofs and set(version_proofs) != architectures:
        raise ValueError('both all-version architecture receipts must pass')
    result = copy.deepcopy(base)
    result['smoke_architectures'] = sorted(architectures)
    result['buildkit_smoke'] = proofs
    if version_proofs:
        result['all_version_smoke'] = version_proofs
    else:
        result.pop('all_version_smoke', None)
    buildkit_proof.verify_ready(result)
    if result.get('online_readiness'):
        result['online_readiness']['state'] = 'native_verified'
        if result['online_readiness'].get('schema_version') == 2:
            import online
            lock, lock_hash = _online_lock(args)
            online.verify_candidate(result, inventory, buildkit_proof, lock, lock_hash)
    release.write_json(args.output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('package')
    for name in ('manifest', 'kind', 'architecture', 'work-dir', 'output', 'tos-prefix', 'tosutil'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=package)
    command = commands.add_parser('resources')
    for name in ('manifest', 'architecture', 'work-dir', 'output', 'tos-prefix', 'tosutil'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=resources)
    command = commands.add_parser('assemble-online')
    for name in ('manifest', 'parts-dir', 'output', 'lock'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=assemble_online)
    command = commands.add_parser('assemble')
    for name in ('manifest', 'parts-dir', 'output'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=assemble)
    command = commands.add_parser('merge-smoke')
    for name in ('manifest', 'results-dir', 'output'):
        command.add_argument('--' + name, required=True)
    command.add_argument('--lock', help='exact dependency lock; required for online release candidates')
    command.set_defaults(func=merge_smoke)
    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f'{Path(error.cmd[0]).name} failed (exit {error.returncode}); no readiness record published\n')
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()

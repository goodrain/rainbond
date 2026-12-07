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
    seen, verified, packages = set(), {}, []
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
        packages.append(record)
    if seen != SELECTORS or set(verified) != set(base_artifacts):
        raise ValueError('package parts do not cover all base manifest resources')
    result = copy.deepcopy(manifest)
    result['artifacts'] = [verified[path] for path in sorted(verified)]
    result['packages'] = sorted(packages, key=lambda package: (package['kind'] != 'dependencies', package['architecture']))
    inventory.validate_manifest(result, require_complete=True)
    release.write_json(args.output, result)
    return result


def merge_smoke(args):
    base = _load(args.manifest)
    if not isinstance(base, dict):
        raise ValueError('smoke base manifest must be an object')
    paths = _json_files(args.results_dir)
    if len(paths) != 2:
        raise ValueError('both architecture smoke results are required')
    native_fields = {'smoke_architectures', 'buildkit_smoke'}
    expected = {key: value for key, value in base.items() if key not in native_fields}
    architectures = set()
    proofs = {}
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
        architectures.add(arch)
    if architectures != {'amd64', 'arm64'}:
        raise ValueError('both smoke architectures must pass')
    result = copy.deepcopy(base)
    result['smoke_architectures'] = sorted(architectures)
    result['buildkit_smoke'] = proofs
    buildkit_proof.verify_ready(result)
    release.write_json(args.output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('package')
    for name in ('manifest', 'kind', 'architecture', 'work-dir', 'output', 'tos-prefix', 'tosutil'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=package)
    command = commands.add_parser('assemble')
    for name in ('manifest', 'parts-dir', 'output'):
        command.add_argument('--' + name, required=True)
    command.set_defaults(func=assemble)
    command = commands.add_parser('merge-smoke')
    for name in ('manifest', 'results-dir', 'output'):
        command.add_argument('--' + name, required=True)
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

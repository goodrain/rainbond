#!/usr/bin/env python3
"""Reference original verified online candidate files without replacing native proof."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re

import buildkit_proof
import continuation_contract as contract
import inventory
import offline_wire
import online

KIND = 'rainbond-cnb-online-candidate/v1'
WORKFLOWS = frozenset(('.github/workflows/prepare-cnb-release.yml', '.github/workflows/release.yml'))
REFERENCES = ('manifest_ref', 'lock_ref', 'checksum_ref')


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _positive(environment, name):
    value = environment.get(name)
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*', value):
        raise ValueError('positive workflow or Artifact identity required: ' + name)
    return int(value)


def producer(environment):
    repository = environment.get('GITHUB_REPOSITORY')
    contract.require(isinstance(repository, str) and contract.REPOSITORY.fullmatch(repository)
                     and all(part not in ('.', '..') for part in repository.split('/')),
                     'invalid candidate producer repository')
    reference = environment.get('GITHUB_WORKFLOW_REF')
    match = re.fullmatch(re.escape(repository) + r'/(\.github/workflows/(?:prepare-cnb-release|release)\.yml)@([^@\s]+)',
                         reference) if isinstance(reference, str) else None
    contract.require(match is not None, 'candidate requires an exact allowed workflow reference in its own repository')
    ref = match[2]
    contract.require(re.fullmatch(r'(?:refs/(?:heads|tags)/[A-Za-z0-9_./+-]+|[a-f0-9]{40})', ref)
                     and not any(part in ('', '.', '..') for part in ref.split('/')) and not ref.endswith('.'),
                     'invalid candidate workflow Git reference')
    identity = {'repository': repository, 'run_id': _positive(environment, 'GITHUB_RUN_ID'),
                'attempt': _positive(environment, 'GITHUB_RUN_ATTEMPT'),
                'source_sha': environment.get('GITHUB_SHA'), 'workflow_path': match[1]}
    contract.validate_identity(identity)
    return identity


def _unlinked(path):
    path = Path(path).absolute()
    if any(part == '..' for part in path.parts) or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('candidate receipt paths must not be linked')
    return path


def _read(path):
    path = _unlinked(path)
    if (not path.is_file() or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', path.name)
            or not 0 < path.stat().st_size <= contract.MAX_META):
        raise ValueError('bounded regular candidate metadata file required')
    with path.open('rb') as stream:
        raw = stream.read(contract.MAX_META + 1)
    if not 0 < len(raw) <= contract.MAX_META:
        raise ValueError('candidate metadata exceeds its bounded format')
    return path, raw


def _artifact(environment, api, identity):
    artifact_id = _positive(environment, 'READY_ARTIFACT_ID')
    name = environment.get('READY_ARTIFACT_NAME')
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', name):
        raise ValueError('actual uploaded candidate Artifact name required')
    base = 'repos/' + identity['repository'] + '/actions/'
    run = api('GET', base + 'runs/' + str(identity['run_id']) + '/attempts/' + str(identity['attempt']))
    contract.require(isinstance(run, dict) and type(run.get('id')) is int and run['id'] == identity['run_id']
                     and type(run.get('run_attempt')) is int and run['run_attempt'] == identity['attempt']
                     and run.get('head_sha') == identity['source_sha'] and run.get('path') == identity['workflow_path']
                     and isinstance(run.get('repository'), dict) and run['repository'].get('full_name') == identity['repository']
                     and run.get('event') == 'workflow_dispatch',
                     'actual candidate workflow source, event or attempt differs from its producer')
    row = api('GET', base + 'artifacts/' + str(artifact_id))
    contract.require(isinstance(row, dict) and type(row.get('id')) is int and row['id'] == artifact_id and row.get('name') == name
                     and row.get('expired') is False and isinstance(row.get('workflow_run'), dict)
                     and type(row['workflow_run'].get('id')) is int and row['workflow_run']['id'] == identity['run_id']
                     and row['workflow_run'].get('head_sha') == identity['source_sha'],
                     'actual candidate Artifact identity differs from its producer')
    return {'kind': 'github_artifact', 'repository': identity['repository'], 'run_id': identity['run_id'],
            'attempt': identity['attempt'], 'artifact_id': artifact_id, 'name': name}


def _reference(artifact, path, raw):
    result = {**artifact, 'file': path.name, 'sha256': _sha(raw), 'size': len(raw)}
    contract.validate_ref(result)
    return result


def validate_receipt(value):
    contract.exact(value, ('schema_version', 'kind', 'version', 'snapshot', 'producer', *REFERENCES))
    contract.require(type(value['schema_version']) is int and value['schema_version'] == 1
                     and value['kind'] == KIND and isinstance(value['version'], str)
                     and re.fullmatch(r'v\d+\.\d+\.\d+-release', value['version'])
                     and value['version'] != 'v0.0.0-release'
                     and isinstance(value['snapshot'], str) and re.fullmatch(r'[a-f0-9]{16}', value['snapshot']),
                     'unsupported online candidate receipt identity')
    identity = value['producer']; contract.validate_identity(identity)
    contract.require(identity['workflow_path'] in WORKFLOWS, 'candidate receipt requires its actual allowed caller workflow')
    original = value['manifest_ref']
    for key in REFERENCES:
        reference = value[key]; contract.validate_ref(reference)
        contract.require(reference['kind'] == 'github_artifact'
                         and all(reference[k] == identity[k] for k in ('repository', 'run_id', 'attempt'))
                         and all(reference[k] == original[k] for k in ('artifact_id', 'name')),
                         'candidate original files must share their actual producer Artifact')
    contract.require(len({value[key]['file'] for key in REFERENCES}) == 3,
                     'candidate original file references must remain distinct')
    return True


def build_receipt(manifest_path, lock_path, environment, api):
    manifest_path, manifest_raw = _read(manifest_path)
    lock_path, lock_raw = _read(lock_path)
    checksum_path, checksum_raw = _read(Path(str(manifest_path) + '.sha256'))
    manifest = json.loads(manifest_raw); lock = json.loads(lock_raw)
    if checksum_raw != (_sha(manifest_raw) + '  ' + manifest_path.name + '\n').encode():
        raise ValueError('candidate checksum file does not verify the original manifest bytes')
    # Repeat the complete candidate gate. This receipt locates its original
    # files; it does not assert that transport itself performed native tests.
    online.verify_candidate(manifest, inventory, buildkit_proof, lock, _sha(lock_raw))
    identity = producer(environment); artifact = _artifact(environment, api, identity)
    result = {'schema_version': 1, 'kind': KIND, 'version': manifest['release'], 'snapshot': manifest['snapshot'],
              'producer': identity, 'manifest_ref': _reference(artifact, manifest_path, manifest_raw),
              'lock_ref': _reference(artifact, lock_path, lock_raw),
              'checksum_ref': _reference(artifact, checksum_path, checksum_raw)}
    validate_receipt(result)
    return result


def receipt_reference(path, environment, api):
    path, raw = _read(path); value = json.loads(raw); validate_receipt(value)
    identity = producer(environment)
    contract.require(value['producer'] == identity, 'receipt belongs to another original candidate producer')
    return _reference(_artifact(environment, api, identity), path, raw)


def github_api(environment):
    from release_entry import API
    return API(environment.get('GH_TOKEN'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('create')
    for name in ('manifest', 'lock', 'output'):
        command.add_argument('--' + name, required=True)
    command = commands.add_parser('emit-ref'); command.add_argument('--file', required=True)
    args = parser.parse_args(); api = github_api(os.environ)
    if args.command == 'create':
        value = build_receipt(args.manifest, args.lock, os.environ, api)
        target = _unlinked(args.output)
        with target.open('x', encoding='utf-8') as stream:
            stream.write(json.dumps(value, sort_keys=True, indent=2) + '\n')
    else:
        print(offline_wire.encode_ref(receipt_reference(args.file, os.environ, api)))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
        raise SystemExit('candidate receipt rejected: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None

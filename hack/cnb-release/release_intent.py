#!/usr/bin/env python3
"""Immutable release request and byte identities; no network or publication."""
import copy
import hashlib
import json
import re


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True) + '\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value, width=64):
    require(isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(width) + '}', value),
            'invalid SHA identity')
    return value


def record(data):
    require(isinstance(data, bytes) and len(data) <= 4 * 1024 * 1024, 'record size or type')
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'duplicate JSON field')
            result[key] = value
        return result
    value = json.loads(data, object_pairs_hook=pairs)
    require(isinstance(value, dict), 'record must be an object')
    return value


def create(version, repository, run_id, *, mode='production', notes='', source=None):
    require(isinstance(version, str) and re.fullmatch(r'v\d+\.\d+\.\d+-release', version), 'invalid release version')
    require(isinstance(repository, str) and re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', repository)
            and '..' not in repository, 'invalid repository')
    require(isinstance(run_id, str) and re.fullmatch('[1-9][0-9]*', run_id), 'invalid origin run')
    require(mode in ('test', 'production'), 'invalid release mode')
    require(isinstance(notes, str) and len(notes.encode()) <= 65536, 'notes too large')
    if source is not None:
        digest(source, 40)
    return {'schema_version': 1, 'id': sha(canonical([repository, version])),
            'repository': repository, 'version': version, 'mode': mode,
            'origin_run_id': run_id, 'origin_source': source, 'notes': notes, 'phase': 'requested',
            'lock': None, 'candidate': None, 'sources': None, 'binding_sha256': None,
            'e2e': None, 'effect': None}


def resume(state, version, repository, mode):
    require(state['schema_version'] == 1 and
            (state['version'], state['repository'], state['mode']) == (version, repository, mode),
            'release request cannot change version, repository or mode')
    require(state['id'] == sha(canonical([repository, version])), 'intent identity mismatch')
    return copy.deepcopy(state)


def pin_lock(state, lock_bytes):
    lock = record(lock_bytes)
    require(lock.get('release') == state['version'], 'lock release mismatch')
    require(isinstance(lock.get('snapshot'), str) and re.fullmatch('[0-9a-f]{16,64}', lock['snapshot']),
            'invalid snapshot')
    pinned = {'sha256': sha(lock_bytes), 'snapshot': lock['snapshot']}
    require(state['lock'] in (None, pinned), 'same version must reuse its immutable lock')
    result = copy.deepcopy(state)
    result['lock'] = pinned
    return result


def file_map(files, *, allow_empty=False):
    require(isinstance(files, dict) and ((0 <= len(files)) if allow_empty else (0 < len(files))) and len(files) < 1024,
            'missing generated files')
    for path, checksum in files.items():
        require(isinstance(path, str) and len(path) < 512 and '\\' not in path and
                not path.startswith('/') and all(p not in ('', '.', '..') for p in path.split('/')),
                'unsafe generated file path')
        digest(checksum)
    return dict(files)


def prepared(state, lock_bytes, manifest_bytes, reviews, producer):
    result = pin_lock(state, lock_bytes)
    manifest = record(manifest_bytes)
    require(manifest.get('release') == state['version'] and
            manifest.get('lock_sha256') == result['lock']['sha256'] and
            manifest.get('snapshot') == result['lock']['snapshot'], 'candidate lock or release mismatch')
    require(set(reviews) == {'rainbond', 'console'} and
            all(type(v) is int and v >= 0 for v in reviews.values()), 'invalid review references')
    require(isinstance(producer.get('id'), str) and re.fullmatch('[1-9][0-9]*', producer['id']) and
            type(producer.get('attempt')) is int and producer['attempt'] > 0, 'invalid preparation run')
    digest(producer.get('source'), 40)
    platform = file_map(manifest.get('generated_files'))
    platform.update({'hack/cnb-release/cnb-release.json': sha(manifest_bytes),
                     'hack/cnb-release/lock.json': result['lock']['sha256']})
    candidate = {'manifest_sha256': sha(manifest_bytes), 'reviews': copy.deepcopy(reviews),
                 'producer': copy.deepcopy(producer), 'files': {
                     'rainbond': platform, 'console': file_map(manifest.get('console_generated_files'), allow_empty=True)}}
    if state['candidate'] is not None:
        require(all(state['candidate'][key] == candidate[key] for key in ('manifest_sha256', 'reviews', 'files')),
                'finalized candidate bytes are immutable')
        # A repeated finalizer may have a new run attempt. Preserve the first
        # producer and any E2E/outbox progress already recorded for these bytes.
        return copy.deepcopy(state)
    result.update(candidate=candidate, phase='review', effect=None)
    return result

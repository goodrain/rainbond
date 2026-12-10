"""Combine measured independent scenarios; no scope may supply another's missing work."""
import copy
import base64
import hashlib
import json
import os
from pathlib import Path
import stat

BINDINGS = ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
            'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256')

CHECKS = ('network_isolated', 'cold_cache', 'install_passed', 'upgrade_passed',
          'source_build_push_pull_http_passed', 'rollback_passed', 'negative_cases_passed',
          'active_environment_persisted', 'frozen_requests_preserved', 'environment_switch_verified')
CURRENT_CHECKS = tuple(name for name in CHECKS if name not in ('upgrade_passed', 'rollback_passed'))
LEGACY_CHECKS = ('network_isolated', 'cold_cache', 'upgrade_passed', 'rollback_passed',
                 'old_work_completed', 'old_mq_new_business_compatible', 'mq_process_retained')
LEGACY_CLAIMS = ('unknown_queues_observed', 'legacy_mq_empty_claimed', 'old_messages_new_freeze_claimed')


def require(value, reason):
    if not value:
        raise ValueError(reason)


def equal(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def validate_scope(value, name, checks, expected, architecture, producer):
    kinds = {'current-candidate': 'rainbond-disconnected-runtime-evidence',
             'controlled-official612': 'rainbond-controlled612-first-migration'}
    require(isinstance(value, dict) and type(value.get('schema_version')) is int and value['schema_version'] == 1
            and value.get('kind') == kinds[name] and value.get('scenario') == name and value.get('scenario_ready') is True
            and type(value.get('child_exit_code')) is int and value['child_exit_code'] == 0
            and value.get('platform_deployed') is True,
            'a genuinely successful declared scenario execution is required')
    require(all(value.get(flag, False) is False for flag in ('test_only', 'fixture_only', 'execution_test_only')),
            'fixture or tool-only execution cannot supply a platform scenario')
    require(value.get('architecture') == architecture and equal(value.get('producer'), producer),
            'scenario architecture or actual workflow identity differs')
    for key, item in expected.items():
        require(equal(value.get(key), item), 'scenario candidate binding differs: '+key)
    require(all(value.get(check) is True for check in checks), 'a required scenario observation is missing or failed')
    if name == 'current-candidate':
        from online_negative_scenarios import REQUIRED_CASES
        cases = value.get('online_negative_required_cases')
        require(value.get('online_negative_cases_passed') is True and isinstance(cases, dict)
                and set(cases) == set(REQUIRED_CASES) and all(cases[key] is True for key in REQUIRED_CASES),
                'original current runtime must contain both measured bounded online cases')
    for key in ('container_id', 'cluster_uid', 'rbd_system_uid'):
        require(isinstance(value.get(key), str) and value[key], 'actual independent scenario identity required')


def compose(current, legacy, expected, architecture, producer):
    validate_scope(current, 'current-candidate', CURRENT_CHECKS, expected, architecture, producer)
    validate_scope(legacy, 'controlled-official612', LEGACY_CHECKS, expected, architecture, producer)
    online = current.get('online_negative_required_cases')
    require(all(current[key] != legacy[key] for key in ('container_id', 'cluster_uid', 'rbd_system_uid')),
            'current installation and controlled official612 journey require separate actual instances')
    claims = legacy.get('legacy_claims')
    require(isinstance(claims, dict) and set(claims) == set(LEGACY_CLAIMS)
            and all(claims[key] is False for key in LEGACY_CLAIMS),
            'unknown old queues and new freeze semantics must not be claimed')
    measured = {name: current[name] for name in CURRENT_CHECKS}
    measured.update(upgrade_passed=legacy['upgrade_passed'], rollback_passed=legacy['rollback_passed'],
                    network_isolated=current['network_isolated'] and legacy['network_isolated'],
                    cold_cache=current['cold_cache'] and legacy['cold_cache'])
    require(all(measured.get(name) is True for name in CHECKS), 'all formal checks require measured support')
    return {'schema_version': 1, 'kind': 'rainbond-disconnected-runtime-evidence', **copy.deepcopy(expected),
            'producer': copy.deepcopy(producer), 'architecture': architecture, 'test_only': False,
            'platform_deployed': True, 'ready': True, **measured,
            'scenario_evidence_required': ['current-candidate', 'controlled-official612'],
            'actual_instances': {'current-candidate': {key: current[key] for key in ('container_id', 'cluster_uid', 'rbd_system_uid')},
                                 'controlled-official612': {key: legacy[key] for key in ('container_id', 'cluster_uid', 'rbd_system_uid')}},
            'legacy_claims': copy.deepcopy(claims), 'online_negative_required_cases': copy.deepcopy(online),
            'online_negative_cases_passed': True,
            'coverage_layers': {'patch_forbidden': {'layer': 'unit', 'native_executed': False},
                                'ui_transport_502': {'layer': 'browser', 'native_executed': False}}}


def write_combined(current, legacy, expected, architecture, producer, output):
    """Keep bounded exact scope originals; only the combined document is formal evidence."""
    import acceptance_receipt
    result = compose(current, legacy, expected, architecture, producer)
    output = Path(output).absolute()
    require(output.name == 'evidence' and not output.exists()
            and not any(path.is_symlink() for path in (output, *output.parents)),
            'new independent final evidence directory required')
    documents, records = [], []
    def flush():
        if records:
            documents.append({'schema_version': 1, 'kind': 'rainbond-acceptance-scenario-originals',
                              'records': list(records)})
            records.clear()
    for scope in (current, legacy):
        name = scope['scenario']
        base = output.parent/'scenarios'/name
        main_name = 'runtime-result.json' if name == 'current-candidate' else 'legacy-journey-result.json'
        main_count = 0
        paths = scope.get('evidence_paths')
        require(isinstance(paths, list) and 0 < len(paths) <= 63 and len(set(paths)) == len(paths),
                'each executed scope must list its actual public observations')
        for item in paths:
            path = Path(item).absolute()
            require(path.is_absolute() and '..' not in path.parts and base in path.parents
                    and path.suffix == '.json' and not any(part.is_symlink() for part in (path, *path.parents))
                    and not any(part.lower() in ('private', 'sessions', 'session') for part in path.relative_to(base).parts)
                    and path.name not in ('context.json', 'session.json', 'storage-state.json'),
                    'only this scope\'s original public JSON may enter evidence')
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as source:
                before = os.fstat(source.fileno())
                require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and 0 < before.st_size <= 4*1024**2,
                        'bounded independent original observation required')
                raw = source.read(4*1024**2+1)
                after = os.fstat(source.fileno())
                require(len(raw) == before.st_size and (before.st_ino, before.st_mtime_ns, before.st_size) ==
                        (after.st_ino, after.st_mtime_ns, after.st_size), 'original observation changed while reading')
            document = acceptance_receipt._json(raw)
            acceptance_receipt._not_fixture(document)
            if path == base/main_name:
                main_count += 1
                # The process result is not a replacement for original runtime
                # observations. Only its actual outer exec status is appended.
                observed = {**document, 'child_exit_code': scope['child_exit_code']}
                checks = CURRENT_CHECKS if name == 'current-candidate' else LEGACY_CHECKS
                validate_scope(observed, name, checks, expected, architecture, producer)
                require(all(equal(scope.get(key), item) for key, item in document.items()
                            if key not in ('evidence_paths', 'child_exit_code')),
                        'original runtime and execution result disagree')
                require('child_exit_code' not in document or document['child_exit_code'] == scope['child_exit_code'],
                        'original runtime execution status disagrees')
            else:
                require(document.get('kind') not in ('rainbond-disconnected-runtime-evidence',
                                                    'rainbond-controlled612-first-migration'),
                        'one canonical original main result per scope is required')
            fragments = [raw[index:index+2*1024**2] for index in range(0, len(raw), 2*1024**2)]
            for index, fragment in enumerate(fragments):
                record = {'scenario': name, 'file': path.relative_to(base).as_posix(),
                          'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                          'part_index': index, 'part_count': len(fragments),
                          'fragment_sha256': hashlib.sha256(fragment).hexdigest(),
                          'raw_base64': base64.b64encode(fragment).decode()}
                if len(json.dumps(records+[record]).encode()) > 3*1024**2:
                    flush()
                records.append(record)
        require(main_count == 1, 'each successful scope must provide its unique original main result')
        flush()
        documents.append({'schema_version': 1, 'kind': 'rainbond-acceptance-scenario-execution',
                          'scenario': name, 'execution': {key: copy.deepcopy(value) for key, value in scope.items()
                                                        if key != 'evidence_paths'}})
    require(len(documents) < 63, 'bounded final evidence reference count exceeded')
    result['packages'] = copy.deepcopy(current.get('packages', []))
    output.mkdir(mode=0o700)
    paths = []
    for index, document in enumerate([*documents, {key: value for key, value in result.items() if key != 'evidence_paths'}]):
        name = 'runtime-result.json' if index == len(documents) else 'scenario-originals-'+str(index)+'.json'
        path = output/name
        raw = (json.dumps(document, sort_keys=True, indent=2, allow_nan=False)+'\n').encode()
        require(len(raw) <= 4*1024**2, 'final original evidence exceeded its metadata bound')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as target:
            target.write(raw)
        paths.append(str(path))
    result['evidence_paths'] = paths
    return result

#!/usr/bin/env python3
"""Keep bounded public resource identities and numeric budgets, never raw input bodies."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

LIMIT = 4 * 1024**2
MAX_RESOURCE = 8 * 1024**3
BUDGET_NUMBERS = {
    'incoming_unique_CAS_bytes', 'maximum_resource_bytes', 'maximum_transient_bytes',
    'required_transfer_live_bytes', 'required_package_live_bytes',
    'required_publication_live_bytes', 'required_free_bytes', 'available_bytes',
    'metadata_live_bytes', 'reserve_bytes',
}


def require(condition):
    if not condition:
        raise ValueError('receipt_projection_rejected')


def read(path):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    require(path.is_file() and 0 < path.stat().st_size <= LIMIT)
    raw = path.read_bytes()
    return raw, json.loads(raw)


def public_path(value):
    require(type(value) is str and 0 < len(value) <= 2048)
    require(re.fullmatch(r'[A-Za-z0-9_./@+%=-]+', value) is not None)
    path = PurePosixPath(value)
    require(not path.is_absolute() and all(p not in ('.', '..') for p in value.split('/')))
    return value


def budget_projection(value):
    keys = {'kind', 'schema_version', 'architecture', 'target_free_state', *BUDGET_NUMBERS}
    require(type(value) is dict and set(value) == keys)
    require(value['kind'] == 'original_reserve_budget' and value['schema_version'] == 1)
    require(value['architecture'] in ('amd64', 'arm64'))
    require(all(type(value[k]) is int and 0 <= value[k] < 2**50 for k in BUDGET_NUMBERS))
    require(value['reserve_bytes'] == 1024**3)
    required = max(value[k] for k in ('required_transfer_live_bytes',
                                     'required_package_live_bytes', 'required_publication_live_bytes'))
    require(value['required_free_bytes'] == required)
    expected = 'sufficient' if value['available_bytes'] >= required else 'insufficient'
    require(value['target_free_state'] == expected)
    return {k: value[k] for k in sorted(keys)}


def project(manifest_raw, plan_raw, receipt):
    manifest, plan = json.loads(manifest_raw), json.loads(plan_raw)
    require(type(receipt) is dict and receipt.get('complete') is True)
    require(receipt.get('current_manifest_sha256') == hashlib.sha256(manifest_raw).hexdigest())
    require(receipt.get('plan_sha256') == hashlib.sha256(plan_raw).hexdigest())
    require(plan.get('manifest_sha256') == hashlib.sha256(manifest_raw).hexdigest())
    require(plan.get('architecture') in ('amd64', 'arm64'))
    expected = {row['artifact']['path']: row['artifact'] for row in plan['resources']
                if row.get('disposition') == 'missing'}
    require(len(expected) == plan['missing_count'])
    rows, seen, unique = [], set(), {}
    for row in receipt['resources']:
        artifact = row['artifact']
        path = public_path(artifact['path'])
        require(expected.get(path) == artifact and path not in seen)
        require(artifact in manifest['artifacts'])
        seen.add(path)
        sha, size, cas = row['sha256'], row['bytes'], row['cas_path']
        require(type(sha) is str and re.fullmatch('[0-9a-f]{64}', sha) is not None)
        require(type(size) is int and 0 < size <= MAX_RESOURCE)
        require(cas == 'blobs/sha256/' + sha)
        require(sha not in unique or unique[sha] == size)
        unique[sha] = size
        rows.append({'resource_path': path, 'sha256': sha, 'bytes': size, 'cas_path': cas})
    require(seen == set(expected))
    declared = receipt['transfer_manifest']
    require(declared == {'schema_version': 1, 'files': [
        {'path': 'blobs/sha256/' + sha, 'sha256': sha, 'size': unique[sha]} for sha in sorted(unique)]})
    require(hashlib.sha256((json.dumps(declared, sort_keys=True, separators=(',', ':')) + '\n').encode()).hexdigest()
            == receipt['transfer_manifest_sha256'])
    reuse_sizes = [r['bytes'] for r in plan['resources'] if r.get('disposition') == 'reuse']
    require(all(type(n) is int and 0 < n <= MAX_RESOURCE for n in reuse_sizes))
    largest = max([0, *unique.values()])
    transient = max([0, *unique.values(), *[2 * n for n in reuse_sizes]])
    return {
        'schema_version': 1, 'kind': 'public_missing_fetch_receipt_projection', 'status': 'complete',
        'architecture': plan['architecture'], 'manifest_sha256': receipt['current_manifest_sha256'],
        'plan_sha256': receipt['plan_sha256'], 'resources': sorted(rows, key=lambda r: r['resource_path']),
        'resource_count': len(rows), 'unique_CAS_count': len(unique),
        'total_resource_bytes': sum(r['bytes'] for r in rows), 'unique_CAS_bytes': sum(unique.values()),
        'maximum_resource_bytes': max([largest, *reuse_sizes]), 'maximum_fetched_resource_bytes': largest,
        'maximum_reuse_resource_bytes': max([0, *reuse_sizes]),
        'maximum_transient_bytes': transient,
        'fetched_unique_plus_transient_and_reserve_bytes': sum(unique.values()) + transient + 1024**3,
        'incoming_unique_bytes_need_server_existing_CAS_check': True,
        'budget_guard_unchanged': True, 'ready': False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--temp', required=True)
    args = parser.parse_args()
    temp = Path(args.temp).absolute()
    require(temp == Path(os.environ['RUNNER_TEMP']).absolute())
    require(not any(p.is_symlink() for p in (temp, *temp.parents)))
    output = temp / 'normal-receipt-diagnostics'
    output.mkdir(mode=0o700, exist_ok=True)
    require(not output.is_symlink())
    record = {'schema_version': 1, 'kind': 'public_missing_fetch_receipt_projection',
              'status': 'receipt_not_created', 'ready': False}
    invalid = False
    try:
        receipt = temp / 'cnb-server-package/missing/raw-receipt.json'
        if receipt.exists():
            manifest_raw, _ = read(temp / 'base-manifest.json')
            plan_raw, _ = read(temp / 'cnb-server-package/raw-plan.json')
            _, value = read(receipt)
            record = project(manifest_raw, plan_raw, value)
        budget = temp / 'normal-server-budget.json'
        record['server_budget'] = budget_projection(read(budget)[1]) if budget.exists() else None
        record['target_free_state'] = (record['server_budget']['target_free_state']
                                       if record['server_budget'] else 'not_reported')
    except (ValueError, KeyError, TypeError, OSError):
        record = {'schema_version': 1, 'kind': 'public_missing_fetch_receipt_projection',
                  'status': 'receipt_projection_rejected', 'ready': False}
        invalid = True
    run = os.environ.get('GITHUB_RUN_ID')
    if run:
        attempt, source = os.environ.get('GITHUB_RUN_ATTEMPT', ''), os.environ.get('GITHUB_SHA', '')
        require(run.isdigit() and attempt.isdigit() and re.fullmatch('[0-9a-f]{40}', source) is not None)
        require(os.environ.get('GITHUB_REPOSITORY') == 'goodrain/rainbond')
        record['consumer'] = {'repository': 'goodrain/rainbond', 'run_id': int(run),
                              'attempt': int(attempt), 'source_sha': source}
    (output / 'missing-fetch-receipt.json').write_text(json.dumps(record, sort_keys=True, indent=2) + '\n')
    summary = {k: v for k, v in record.items() if k != 'resources'}
    print(('::error' if invalid else '::notice') + ' title=CNB public fetch receipt::' + json.dumps(summary, sort_keys=True))
    return int(invalid)


if __name__ == '__main__':
    raise SystemExit(main())

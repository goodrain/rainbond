"""Replay one actual public receipt with its recorded free bytes; never run a server transfer."""
import ast
import copy
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
from unittest import mock
import urllib.request
import zipfile

RUN = 47873047527
SOURCE = 'b6c3c591ead5eba733d028204d116c3c2ac23547'
MANIFEST = '604116b4f70992e5a208f9bea49510bce7bb63065dd959951159434ad6c46a2e'
PLAN = 'af7a35b9b76fa0ebbaccb2dacc4c6cc0cae538a55d09ffc73371b911a4002af4'
ARTIFACTS = {
    'receipt': (16085656192, 'new124-missing-receipt-dependencies-amd64-47873047527-1', 12206,
                '2a832160fd6a8443067d8972e8c1d259fd32b877c6ced2acddc1e7447db50271', 'missing-fetch-receipt.json'),
    'plan': (16085372282, 'new124-continuation-dependencies-amd64-47873047527-1', 24092,
             '7a4a9999160f266ed2c64f7a42ccaa8eaccfcde7ec9bf05595200667f3c8cce1', 'raw-plan.json'),
}


def require(condition):
    if not condition:
        raise ValueError('fixed_actual_receipt_replay_rejected')


def read_member(archive, basename):
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        require(len(z.infolist()) <= 20 and sum(x.file_size for x in z.infolist()) <= 4 * 1024**2)
        rows = [x for x in z.infolist() if PurePosixPath(x.filename).name == basename]
        require(len(rows) == 1)
        row = rows[0]
        require(not row.is_dir() and not row.filename.startswith('/') and '..' not in PurePosixPath(row.filename).parts)
        require((row.external_attr >> 16) & 0o170000 != 0o120000)
        return z.read(row)


def fetch_artifact(kind, token, transport, authenticated, anonymous):
    ident, name, size, digest, member = ARTIFACTS[kind]
    meta = transport.api_json('/actions/artifacts/' + str(ident), token, authenticated)
    require(meta.get('id') == ident and meta.get('name') == name and meta.get('expired') is False)
    require(meta.get('size_in_bytes') == size and meta.get('digest') == 'sha256:' + digest)
    require(meta.get('workflow_run', {}).get('id') == RUN and meta['workflow_run'].get('head_sha') == SOURCE)
    with transport.api('/actions/artifacts/' + str(ident) + '/zip', token, authenticated) as response:
        require(response.status == 302)
        location = response.headers.get('Location', '')
        require(transport.safe_redirect(location))
    with anonymous.open(urllib.request.Request(location), timeout=30) as response:
        require(response.status == 200)
        body = response.read(size + 1)
    require(len(body) == size and hashlib.sha256(body).hexdigest() == digest)
    if kind == 'plan':
        return read_member(body, member), json.loads(read_member(body, 'continuation-binding.json'))
    return read_member(body, member)


def reconstruct(manifest_raw, plan_raw, projection, source):
    sys.path.insert(0, str(source / 'hack/cnb-release'))
    import inventory
    import raw_plan
    import server_resources
    require(hashlib.sha256(manifest_raw).hexdigest() == MANIFEST and hashlib.sha256(plan_raw).hexdigest() == PLAN)
    plan = json.loads(plan_raw)
    require(plan['mirrors'][0] == json.loads(manifest_raw)['dependency_mirror'])
    missing = server_resources.validate_plan(manifest_raw, 'amd64', plan, mirrors=plan['mirrors'][1:])
    require(projection['status'] == 'complete' and projection['consumer'] == {
        'repository': 'goodrain/rainbond', 'run_id': RUN, 'attempt': 1, 'source_sha': SOURCE})
    require(projection['manifest_sha256'] == MANIFEST and projection['plan_sha256'] == PLAN)
    rows = {r['resource_path']: r for r in projection['resources']}
    require(len(rows) == len(missing) == 165)
    resources, files = [], {}
    for artifact in missing:
        actual = rows[artifact['path']]
        require(set(actual) == {'resource_path', 'sha256', 'bytes', 'cas_path'})
        require(actual['cas_path'] == 'blobs/sha256/' + actual['sha256'])
        size, digest = actual['bytes'], actual['sha256']
        require(type(size) is int and 0 < size <= 8 * 1024**3 and len(digest) == 64)
        require(digest not in files or files[digest]['size'] == size)
        files[digest] = {'path': actual['cas_path'], 'sha256': digest, 'size': size}
        resources.append({'artifact': copy.deepcopy(artifact), 'upstream_uri': artifact['uri'],
                          'upstream_checksums': inventory._checksums(artifact), 'sha256': digest,
                          'bytes': size, 'cas_path': actual['cas_path'],
                          'validation': 'whole_file_all_original_checksums_and_computed_sha256'})
    transfer = {'schema_version': 1, 'files': [files[h] for h in sorted(files)]}
    receipt = {'schema_version': 1, 'purpose': 'missing_raw_resource_handoff', 'complete': True,
               'current_manifest_sha256': MANIFEST, 'plan_sha256': PLAN,
               'plan_reader_sha256': hashlib.sha256(Path(raw_plan.__file__).read_bytes()).hexdigest(),
               'inventory_sha256': hashlib.sha256(Path(inventory.__file__).read_bytes()).hexdigest(),
               'fetch_module_sha256': hashlib.sha256((source / 'hack/cnb-release/raw_fetch.py').read_bytes()).hexdigest(),
               'resources': resources, 'transfer_manifest': transfer,
               'transfer_manifest_sha256': hashlib.sha256(raw_plan.canonical(transfer) + b'\n').hexdigest(),
               'reuse_entries_fetched': 0, 'sdk_packages_rebuilt': False, 'ready': False}
    return plan, receipt


def replay(source, manifest_raw, plan_raw, projection):
    plan, receipt = reconstruct(manifest_raw, plan_raw, projection, source)
    import server_archive
    import server_driver as driver
    observed = projection['server_budget']
    unique = {r['sha256']: r['bytes'] for r in receipt['resources']}
    require(sum(unique.values()) == projection['unique_CAS_bytes'] == observed['incoming_unique_CAS_bytes'])
    require(observed['target_free_state'] == 'insufficient')
    context = {'release': json.loads(manifest_raw)['release'], 'snapshot': json.loads(manifest_raw)['snapshot'],
               'run_id': str(RUN), 'attempt': 1, 'source': SOURCE}
    driver_ast = ast.parse((source / 'hack/cnb-release/server_driver.py').read_text())
    cls = next(n for n in driver_ast.body if isinstance(n, ast.ClassDef) and n.name == 'Dependencies')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'preflight')
    expected_line = next(n.lineno for n in ast.walk(method) if isinstance(n, ast.Compare)
                         and isinstance(n.left, ast.Name) and n.left.id == 'free')
    with tempfile.TemporaryDirectory(prefix='fixed-reserve-replay-') as directory:
        transaction = driver.Resources(manifest_raw, 'amd64', context, home=Path(directory), mirrors=plan['mirrors'][1:])
        transaction.plan_value = plan
        free = observed['available_bytes']
        original_usage = driver.shutil.disk_usage(transaction.root)
        usage = type(original_usage)(original_usage.used + free, original_usage.used, free)
        captured = None
        with server_archive.pack_lock(transaction.root, timeout_seconds=5):
            # This is an explicitly labelled replay of the recorded environment, not a live-server check.
            with mock.patch.object(driver.shutil, 'disk_usage', return_value=usage):
                try:
                    transaction.preflight(receipt)
                except Exception as error:
                    frames, tb = [], error.__traceback__
                    while tb:
                        filename, function = Path(tb.tb_frame.f_code.co_filename).name, tb.tb_frame.f_code.co_name
                        if filename in ('server_driver.py', 'server_resources.py', 'namespace.py', 'inventory.py'):
                            frames.append({'file': filename, 'function': function, 'line': tb.tb_lineno})
                        tb = tb.tb_next
                    captured = {'error_type': type(error).__name__, 'source_functions': frames}
        require(captured is not None)
        require(any(f['function'] == 'preflight' and f['line'] == expected_line for f in captured['source_functions']))
        require(not (transaction.root / '.cnb-transfer-reservation.json').exists())
        return {'kind': 'task_local_original_driver_recorded_environment_replay', 'status': 'exact_assertion_reproduced',
                'original_run': RUN, 'original_attempt': 1, 'original_source': SOURCE,
                'actual_receipt_artifact': ARTIFACTS['receipt'][0], 'actual_plan_sha256': PLAN,
                'recorded_budget': observed, 'expected_capacity_guard_line': expected_line,
                **captured, 'actual_server_free_checked': False, 'recorded_free_replayed': True,
                'original_driver_bytes_modified': False, 'network_resource_downloads': 0,
                'reservation_created': False, 'production_or_147_access': False, 'ready': False}


def main():
    out = Path(os.environ['RUNNER_TEMP']) / 'fixed-reserve-replay-result.json'
    stage = 'identity'
    try:
        require(os.environ.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
                and os.environ.get('GITHUB_REF') == 'refs/heads/codex/cnb-reserve-replay-a-20261208')
        source = Path.cwd()
        transport_path = source / '.github/diagnostics/fixed_reader_transport.py'
        require(hashlib.sha256(transport_path.read_bytes()).hexdigest() == 'f70e56cdb09e794e1d6fef53fb082c48689291c5e29e9bd6bb026e3b1b097d42')
        spec = importlib.util.spec_from_file_location('transport', transport_path)
        transport = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(transport)
        token = os.environ['TASK_REPLAY_TOKEN']
        authenticated = urllib.request.build_opener(transport.NoRedirect())
        anonymous = urllib.request.build_opener(urllib.request.ProxyHandler({}), transport.NoRedirect())
        run = transport.api_json('/actions/runs/' + str(RUN), token, authenticated)
        require(run.get('id') == RUN and run.get('run_attempt') == 1 and run.get('head_sha') == SOURCE
                and run.get('path') == '.github/workflows/cnb-new124-continuation.yml'
                and run.get('repository', {}).get('full_name') == 'goodrain/rainbond'
                and run.get('status') == 'completed' and run.get('conclusion') == 'failure')
        stage = 'small_artifact_read'
        projection = json.loads(fetch_artifact('receipt', token, transport, authenticated, anonymous))
        plan_raw, binding = fetch_artifact('plan', token, transport, authenticated, anonymous)
        require(binding['actual_consumer_source'] == SOURCE and binding['actual_consumer_run'] == str(RUN)
                and binding['actual_consumer_attempt'] == '1'
                and binding['original_source'] == 'b15796504c515cbbfa5c78e2f299923fbab3f3a8'
                and binding['original_cohort'] == '47767758334.1'
                and binding['lock_sha256'] == '570a32173f27443288ac95abf872a035032cc9c713b2e70c2abd6a30091643ed')
        sys.path.insert(0, str(source / 'hack/cnb-release'))
        import release
        require(len(binding['preparer_sha256']) == 124 and binding['preparer_sha256'] == release.preparer_hashes())
        manifest_raw = gzip.decompress((source / '.github/cnb-test-data/reserve-replay-604116.json.gz').read_bytes())
        stage = 'original_driver_replay'
        result = replay(source, manifest_raw, plan_raw, projection)
        result['original_preparer_count_verified'] = 124
    except Exception as error:
        result = {'kind': 'fixed_public_receipt_replay', 'status': 'failed', 'stage': stage,
                  'error_type': type(error).__name__, 'ready': False}
        out.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
        print('::error title=Fixed reserve replay::' + json.dumps(result, sort_keys=True))
        return 1
    out.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print('::notice title=Exact original reserve assertion::' + json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

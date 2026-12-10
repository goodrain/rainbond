"""Real isolated rejection/resume scenarios; no invented bridge or database rollback.

Current signed assets support same-candidate rejection and process-restart
recovery. A different-image self-upgrade and rollback require a separately
reviewed signed bridge and recoverable source schema; neither is inferred here.
"""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import disconnected_runtime as runtime

MAX_BODY = 4 * 1024**2
MAX_ARCHIVE = 40 * 1024**3
CHUNK = 20 * 1024**2
SHA = re.compile('[a-f0-9]{64}\\Z')
ID = re.compile('[A-Za-z0-9_-]{1,128}\\Z')
# Ordinary signed packages update these four roles. MQ is retained as its
# original live process, independently of the new-install candidate image graph.
ROLES = {'rbd-api': 'rbd-api', 'rbd-chaos': 'rbd-chaos',
         'rbd-worker': 'rbd-worker', 'rbd-app-ui': 'rainbond'}
MQ_SCOPE = 'ordinary-four-role-recovery'
command = runtime.command


def require(ok, message):
    if not ok:
        raise ValueError(message)


def identifier(value):
    require(isinstance(value, str) and ID.fullmatch(value), 'actual package or operation identity required')
    return value


def support_boundaries(materials, negative_assets=None):
    require('reviewed_recovery_bridge' not in materials,
            'no reviewed different-image bridge input protocol exists in this harness')
    row = (negative_assets or {}).get('wrong_architecture', {})
    available = isinstance(row, dict) and row.get('status') == 'materialized' and row.get('complete') is True
    return {'genuine_self_upgrade_supported': False, 'rollback_supported': False,
            'wrong_architecture_supported': available,
            'missing_inputs': ['signed_different_image_bridge', 'recoverable_source_schema_backup',
                               *([] if available else ['signed_wrong_architecture_negative_archive'])],
            'legacy_612_status': 'unsupported_without_exact_reviewed_legacy_queue_observation'}


def _official_scenario(context):
    owner = runtime.host_identity(context.get('environment', {}), context.get('architecture'))
    require(context['environment'].get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and re.fullmatch('[a-f0-9]{40}', context['environment'].get('GITHUB_SHA', ''))
            and context['environment']['GITHUB_SHA'] == context.get('expected', {}).get('source_commits', {}).get('rainbond'),
            'recovery code must belong to the reviewed candidate dispatch')
    return owner


def validate_context(context):
    owner = _official_scenario(context)
    require(all(callable(context.get(name)) for name in ('kc', 'client_factory'))
            and context.get('host') is not None and isinstance(context.get('materials'), dict), 'actual runtime context required')
    output = Path(context['output']).absolute()
    temporary = Path(context['environment']['RUNNER_TEMP']).absolute()
    require(output.is_dir() and temporary in output.parents
            and not any(path.is_symlink() for path in (output, *output.parents)), 'safe existing runtime evidence directory required')
    nodes = json.loads(context['kc']('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1 and nodes[0]['status']['nodeInfo']['architecture'] == context['architecture'],
            'one native dedicated node required for reversible dependency faults')
    require(not (output/'recovery-scenarios.json').exists(), 'refusing existing recovery evidence')
    support_boundaries(context['materials'])
    return owner


def request_status(client, method, path, value=None, *, body=None, headers=None):
    """Keep a real HTTP rejection distinct from a timeout; never emit its body."""
    parsed = urllib.parse.urlsplit(client.base)
    try:
        local = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname == 'localhost'
    require(local and parsed.scheme in ('http', 'https') and parsed.path.rstrip('/') == '/v2/cluster/offline'
            and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment,
            'only the isolated loopback Region port-forward is permitted')
    require(method in ('GET', 'POST', 'PUT') and re.fullmatch(r'/(?:packages|operations)(?:/[A-Za-z0-9_-]+)*', path),
            'fixed recovery API route required')
    require(value is None or body is None, 'ambiguous request body')
    request_headers = {'Authorization': client.authorization, 'Accept': 'application/json',
                       'Content-Type': 'application/octet-stream' if body is not None else 'application/json'}
    if headers:
        require(set(headers) <= {'Upload-Offset', 'Idempotency-Key'}, 'unsupported request headers')
        request_headers.update(headers)
    payload = json.dumps(value).encode() if value is not None else body
    request = urllib.request.Request(client.base+path, data=payload, method=method, headers=request_headers)
    try:
        with client.opener(request, timeout=30) as response:
            status = response.status
            raw = response.read(MAX_BODY+1)
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            raw = error.read(MAX_BODY+1)
        finally:
            error.close()
    except (OSError, urllib.error.URLError):
        raise ValueError('recovery API transport failed; no rejection proven') from None
    require(status in (200, 202) or 400 <= status <= 599, 'unexpected recovery response or redirect')
    require(len(raw) <= MAX_BODY, 'recovery response exceeded its bound')
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ValueError('recovery response was not bounded JSON') from None
    require(isinstance(result, dict), 'recovery API envelope missing')
    return status, result


def require_rejection(status, value, expected_status, reason):
    text = ' '.join(str(value.get(key, '')) for key in ('msg', 'msg_show', 'message', 'error'))
    require(status == expected_status and re.search(reason, text, re.I), 'expected semantic rejection was not observed')


def space_request_size(available):
    require(type(available) is int and available >= 0, 'actual available byte count required')
    wanted = max(1, available//2 + 1)
    return wanted if wanted <= MAX_ARCHIVE else None


def wait_terminal(context, operation_id, package_id, action, *, expected_failure):
    identifier(operation_id); identifier(package_id)
    clock, sleep = context.get('clock', time.monotonic), context.get('sleep', time.sleep)
    until = clock()+context.get('operation_timeout', 5400)
    while clock() < until:
        try:
            with context['client_factory']() as client:
                operation = client.request('GET', '/operations/'+operation_id)
        except (ValueError, OSError):
            sleep(2)
            continue
        require(isinstance(operation, dict) and operation.get('id') == operation_id
                and operation.get('package_id') == package_id and operation.get('action') == action, 'durable operation identity differs')
        status = operation.get('status')
        if status in ('succeeded', 'failed', 'partial_failed'):
            require((status != 'succeeded') is expected_failure, 'operation result differs from the expected real outcome')
            return operation
        require(status in ('pending', 'running'), 'unknown operation status')
        sleep(2)
    raise ValueError('durable operation did not reach the required terminal state')


VERIFIER_LABEL = 'rainbond.io/offline-preflight=true'
MAX_VERIFIER_LOG = 16 * 1024
MARKER_FAILURE = 'dependency readiness marker is missing, empty or differs from the signed archive'


def _failed_before_components(operation):
    require(operation.get('status') in ('failed', 'partial_failed')
            and isinstance(operation.get('steps'), list)
            and not any(str(step.get('name', '')).startswith('component_') for step in operation['steps']),
            'dependency failure must precede every component replacement')


def dependency_failure(operation, verifier=None):
    """A broad operation error prefix never proves why its verifier failed."""
    _failed_before_components(operation)
    require(isinstance(verifier, dict) and verifier.get('actual_verifier_executed') is True
            and verifier.get('reason') in ('readiness-marker-invalid', 'sdk-files-missing', 'sdk-file-hash-size-mismatch')
            and type(verifier.get('exit_code')) is int and verifier['exit_code'] != 0,
            'a fresh bound verifier and explicit target failure are required')


def _digest(value):
    match = re.search(r'(sha256:[a-f0-9]{64})\Z', value) if isinstance(value, str) else None
    return match.group(1) if match else ''


def _instant(value):
    require(isinstance(value, str), 'actual verifier timestamps required')
    try:
        observed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        require(observed.tzinfo is not None, 'timezone-aware verifier timestamp required')
        return observed.timestamp()
    except (ValueError, OverflowError):
        raise ValueError('actual verifier timestamps required') from None


def _operation_rows(context):
    with context['client_factory']() as client:
        status, value = request_status(client, 'GET', '/operations')
    rows = value.get('bean')
    require(status == 200 and isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
            'actual operation inventory required for verifier attribution')
    ids = [identifier(row.get('id')) for row in rows]
    require(len(ids) == len(set(ids)), 'duplicate operation identities rejected')
    return rows


def _verifier_jobs(context):
    value = json.loads(context['kc']('-n', 'rbd-system', 'get', 'jobs', '-l', VERIFIER_LABEL, '-o', 'json'))
    rows = value.get('items')
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows), 'actual preflight Job inventory required')
    identities = [identifier(row.get('metadata', {}).get('uid')) for row in rows]
    require(len(identities) == len(set(identities)), 'duplicate verifier Job UIDs rejected')
    return rows


def capture_verifier_baseline(context, state):
    """No operation or Job may compete before the fault and UID snapshot."""
    _idle(context)
    rows = _operation_rows(context)
    require(all(row.get('status') in ('succeeded', 'failed', 'partial_failed') for row in rows),
            'another operation is active before dependency injection')
    expected = context['expected']['platform_images'].get('rbd-api', {})
    architecture = context['architecture']
    manifests = {_digest(expected.get('image')), _digest(expected.get('children', {}).get(architecture))} - {''}
    runtime_ids = manifests | ({_digest(expected.get('configs', {}).get(architecture))} - {''})
    observed = [row for row in state.get('pods', []) if row.get('role') == 'rbd-api']
    require(manifests and observed and all(_digest(row.get('imageID')) in runtime_ids for row in observed),
            'the current API runner must match the expected native image graph')
    all_jobs = json.loads(context['kc']('-n', 'rbd-system', 'get', 'jobs', '-o', 'json'))['items']
    all_job_uids = {identifier(row.get('metadata', {}).get('uid')) for row in all_jobs}
    return {'job_uids': {row['metadata']['uid'] for row in _verifier_jobs(context)}, 'all_job_uids': all_job_uids,
            'operation_ids': {row['id'] for row in rows},
            'operation_states': {row['id']: (row.get('attempt'), row.get('status')) for row in rows}, 'observed_at': time.time(),
            'api_manifests': manifests, 'api_runtime_ids': runtime_ids}


def _same_operation_window(context, operation, before):
    current = _operation_rows(context)
    require({row['id'] for row in current} - before['operation_ids'] == {operation['id']}
            and all(row['id'] == operation['id'] or (
                row.get('status') in ('succeeded', 'failed', 'partial_failed')
                and (row.get('attempt'), row.get('status')) == before['operation_states'].get(row['id'])) for row in current),
            'concurrent or unlocatable operation prevents verifier attribution')


def wait_failed_executor(context, operation, before):
    """Keep the fault applied through the original executor's automatic backoff."""
    operation_id = identifier(operation.get('id'))
    attempt = operation.get('attempt')
    require(type(attempt) is int and attempt > 0, 'actual operation attempt required')
    name = 'rbd-offline-'+operation_id+'-'+str(attempt)
    clock, sleep = context.get('clock', time.monotonic), context.get('sleep', time.sleep)
    until, job_uid = clock()+context.get('operation_timeout', 5400), None
    while clock() < until:
        _same_operation_window(context, operation, before)
        job = json.loads(context['kc']('-n', 'rbd-system', 'get', 'job', name, '-o', 'json'))
        metadata = job.get('metadata', {})
        require(metadata.get('name') == name and metadata.get('namespace') == 'rbd-system'
                and metadata.get('labels', {}).get('rainbond.io/offline-operation') == operation_id
                and identifier(metadata.get('uid')) not in before['all_job_uids']
                and not metadata.get('deletionTimestamp') and _instant(metadata.get('creationTimestamp')) >= before['observed_at']-2,
                'new exact operation executor Job required')
        if job_uid is None: job_uid = metadata['uid']
        require(metadata['uid'] == job_uid, 'operation executor Job identity changed during backoff')
        containers = job.get('spec', {}).get('template', {}).get('spec', {}).get('containers', [])
        require(job.get('spec', {}).get('backoffLimit') == 2 and len(containers) == 1
                and containers[0].get('name') == 'upgrade' and containers[0].get('command') == ['/run/rainbond-api']
                and containers[0].get('args') == ['offline-upgrade', '--operation', operation_id, '--attempt', str(attempt)]
                and '@sha256:' in containers[0].get('image', '') and _digest(containers[0]['image']) in before['api_manifests'],
                'exact original executor command, API image and retry policy required')
        conditions = job.get('status', {}).get('conditions', [])
        require(not any(row.get('type') == 'Complete' and row.get('status') == 'True' for row in conditions),
                'the executor unexpectedly completed while the dependency fault was held')
        terminal = [row for row in conditions if row.get('type') == 'Failed' and row.get('status') == 'True']
        if terminal:
            failed_runs = job.get('status', {}).get('failed')
            require(len(terminal) == 1 and terminal[0].get('reason') == 'BackoffLimitExceeded'
                    and type(failed_runs) is int and 0 < failed_runs <= 3,
                    'only an exhausted original executor may proceed to explicit retry')
            with context['client_factory']() as client:
                latest = client.request('GET', '/operations/'+operation_id)
            require(all(latest.get(key) == operation.get(key) for key in ('id', 'package_id', 'action', 'attempt')),
                    'operation identity changed during its original executor backoff')
            _failed_before_components(latest)
            return {'terminal_failure_verified': True, 'automatic_retry_limit': 2, 'failed_runs': failed_runs,
                    'job_uid_sha256': hashlib.sha256(job_uid.encode()).hexdigest()}
        sleep(2)
    raise ValueError('original executor did not exhaust its retries while the fault remained applied')


def _semantic_failure(raw, mode, relative_path):
    """Inspect only in memory; expose an enum, never a log or identity value."""
    require(isinstance(raw, str) and len(raw.encode()) <= MAX_VERIFIER_LOG, 'bounded verifier diagnostics required')
    found = set()
    for line in raw.splitlines():
        message = line
        try:
            value = json.loads(line)
            if isinstance(value, dict): message = value.get('msg', '')
        except ValueError:
            quoted = re.search(r'(?:^|\s)msg=("(?:[^"\\]|\\.)*")', line)
            if quoted:
                try: message = json.loads(quoted.group(1))
                except ValueError: continue
        if not isinstance(message, str): continue
        if message.startswith('offline update failed: '): message = message[len('offline update failed: '):]
        if mode in ('missing-marker', 'empty-marker') and message == MARKER_FAILURE:
            found.add('readiness-marker-invalid')
        elif mode == 'missing-sdk' and message == 'dependency files are missing':
            found.add('sdk-files-missing')
        elif mode == 'missing-sdk' and message == 'dependency file hash or size mismatch: ' + relative_path:
            found.add('sdk-file-hash-size-mismatch')
    require(len(found) <= 1, 'ambiguous verifier failure semantics rejected')
    return next(iter(found), None)


def observe_dependency_verifier(context, operation, before, *, snapshot_id, archive_sha256, mode,
                                dependency_root, relative_path):
    """Attribute one real failed verify process to this isolated operation window."""
    _failed_before_components(operation)
    require(mode in ('missing-sdk', 'missing-marker', 'empty-marker') and SHA.fullmatch(snapshot_id)
            and SHA.fullmatch(archive_sha256), 'exact dependency verification inputs required')
    _same_operation_window(context, operation, before)
    jobs = [row for row in _verifier_jobs(context) if row['metadata']['uid'] not in before['job_uids']]
    require(1 <= len(jobs) <= 3, 'the original bounded executor must create one to three attributable verifier Jobs')
    proofs = [_observe_verifier_job(context, operation, before, job, snapshot_id=snapshot_id,
        archive_sha256=archive_sha256, mode=mode, dependency_root=dependency_root, relative_path=relative_path) for job in jobs]
    require(len({proof['reason'] for proof in proofs}) == 1, 'automatic retries did not consistently reject the injected dependency fault')
    return {**proofs[0], 'verifier_count': len(proofs), 'verifiers': proofs}


def _observe_verifier_job(context, operation, before, job, *, snapshot_id, archive_sha256, mode,
                          dependency_root, relative_path):
    metadata = job['metadata']
    name = metadata.get('name', '')
    require(re.fullmatch('[a-z0-9][a-z0-9-]{0,62}', name) and metadata.get('namespace') == 'rbd-system'
            and not metadata.get('deletionTimestamp') and metadata.get('labels', {}).get('rainbond.io/offline-preflight') == 'true'
            and _instant(metadata.get('creationTimestamp')) >= before['observed_at'] - 2,
            'actual newly created preflight Job identity required')
    conditions = job.get('status', {}).get('conditions', [])
    require(job.get('spec', {}).get('backoffLimit') == 0
            and type(job.get('status', {}).get('failed')) is int and job['status']['failed'] > 0
            and not any(row.get('reason') in ('DeadlineExceeded', 'PodFailurePolicy') for row in conditions),
            'verifier must fail by executing its check, not a Job deadline or policy')
    arguments = ['offline-upgrade-node', '--verify', snapshot_id, '--arch', context['architecture'], '--sha256', archive_sha256]
    job_spec = job['spec']['template']['spec']
    nodes = json.loads(context['kc']('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1 and nodes[0].get('status', {}).get('nodeInfo', {}).get('architecture') == context['architecture']
            and nodes[0].get('metadata', {}).get('name') == job_spec.get('nodeName'), 'verifier must run on the isolated native dependency node')
    def verified_spec(spec):
        containers = spec.get('containers', [])
        require(len(containers) == 1 and not spec.get('initContainers') and spec.get('restartPolicy') == 'Never'
                and spec.get('automountServiceAccountToken') is False and spec.get('nodeName') == job_spec.get('nodeName'),
                'the original single verify process must execute')
        container = containers[0]
        require(container.get('name') == 'verify' and container.get('command') == ['/run/rainbond-api']
                and container.get('args') == arguments and '@sha256:' in container.get('image', '')
                and _digest(container['image']) in before['api_manifests'], 'verify arguments or expected API runner image differs')
        mounts = container.get('volumeMounts', [])
        require(len(mounts) == 1 and mounts[0].get('mountPath') == '/node-cnb' and mounts[0].get('readOnly') is True,
                'the dependency check must use its read-only original mount')
        volumes = [row for row in spec.get('volumes', []) if row.get('name') == mounts[0].get('name')]
        require(len(volumes) == 1 and volumes[0].get('hostPath', {}).get('path') == str(dependency_root)
                and volumes[0]['hostPath'].get('type') == 'Directory', 'verify node dependency mount differs from the injected location')
        return container['image']
    reference = verified_spec(job_spec)
    pods = json.loads(context['kc']('-n', 'rbd-system', 'get', 'pods', '-l', 'job-name='+name, '-o', 'json'))['items']
    require(len(pods) == 1, 'one actual new verifier Pod required')
    pod = pods[0]
    pod_meta = pod.get('metadata', {})
    require(pod_meta.get('namespace') == 'rbd-system' and not pod_meta.get('deletionTimestamp')
            and pod_meta.get('uid') and pod_meta.get('labels', {}).get('job-name') == name
            and _instant(pod_meta.get('creationTimestamp')) >= before['observed_at'] - 2
            and any(owner.get('kind') == 'Job' and owner.get('name') == name and owner.get('uid') == metadata['uid']
                    and owner.get('controller') is True for owner in pod_meta.get('ownerReferences', []))
            and verified_spec(pod['spec']) == reference, 'actual verifier Pod ownership or source differs')
    statuses = pod.get('status', {}).get('containerStatuses', [])
    require(pod.get('status', {}).get('phase') == 'Failed' and len(statuses) == 1 and statuses[0].get('name') == 'verify'
            and _digest(statuses[0].get('imageID')) in before['api_runtime_ids'], 'the actual verifier must run the trusted API image')
    terminated = statuses[0].get('state', {}).get('terminated', {})
    require(type(terminated.get('exitCode')) is int and 0 < terminated['exitCode'] < 256 and terminated.get('reason') == 'Error'
            and not terminated.get('signal') and _instant(terminated.get('startedAt')) >= before['observed_at'] - 2
            and _instant(terminated.get('finishedAt')) >= _instant(terminated.get('startedAt')),
            'an executed nonzero verify exit is required; waiting or OOM is not target rejection')
    message = terminated.get('message', '')
    require(isinstance(message, str) and len(message.encode()) <= 4096, 'bounded termination metadata required')
    reason = _semantic_failure(message, mode, relative_path)
    source = 'termination-message'
    if reason is None:
        try:
            raw = context['kc']('-n', 'rbd-system', 'logs', pod_meta['name'], '-c', 'verify', '--limit-bytes=16384', '--tail=100', '--timestamps=false')
        except Exception:
            raise ValueError('bounded verifier diagnostic unavailable; no target rejection proven') from None
        reason = _semantic_failure(raw, mode, relative_path)
        source = 'bounded-verifier-log'
    require(reason is not None, 'the verifier did not report the exact injected dependency failure')
    proof = {'actual_verifier_executed': True, 'reason': reason, 'exit_code': terminated['exitCode'],
             'image_id': _digest(statuses[0]['imageID']), 'snapshot_id': snapshot_id, 'archive_sha256': archive_sha256,
             'architecture': context['architecture'], 'semantic_source': source,
             'job_uid_sha256': hashlib.sha256(metadata['uid'].encode()).hexdigest(),
             'pod_uid_sha256': hashlib.sha256(pod_meta['uid'].encode()).hexdigest()}
    dependency_failure(operation, proof)
    return proof


def require_retry(previous, submitted):
    require(all(submitted.get(key) == previous.get(key) for key in ('id', 'package_id', 'action'))
            and type(previous.get('attempt')) is int and type(submitted.get('attempt')) is int
            and submitted['attempt'] > previous['attempt']
            and submitted.get('status') in ('pending', 'running'), 'retry must resume the same operation in a new accepted attempt')


FAULT_CODE = r'''
import hashlib,json,os,pathlib,re,stat,sys
action,root_text,path_text,owner,mode,checksum,nonce=sys.argv[1:]
root=pathlib.Path(root_text);path=pathlib.Path(path_text)
assert root.is_absolute() and path.is_absolute() and root in path.parents
assert re.fullmatch(r'rbacc[0-9]+a[0-9]+',owner) and re.fullmatch('[a-f0-9]{32}',nonce)
assert mode in ('missing','empty') and re.fullmatch('[a-f0-9]{64}',checksum)
assert all(not p.is_symlink() for p in (root,path,*path.parents))
relative=path.relative_to(root).parts
assert (len(relative)>=4 and relative[0]=='releases' and re.fullmatch('[a-f0-9]{64}',relative[1]) and relative[2] in ('amd64','arm64')) or (len(relative)==1 and re.fullmatch(r'\.ready-[a-f0-9]{64}-(?:amd64|arm64)',relative[0]))
private=root/('.recovery-'+owner);record=private/'record.json';payload=private/'payload'
def digest(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for body in iter(lambda:f.read(1024**2),b''):h.update(body)
 return h.hexdigest()
def regular(p):
 s=p.lstat();assert stat.S_ISREG(s.st_mode) and s.st_nlink==1;return s
if action=='begin':
 info=regular(path);assert digest(path)==checksum
 private.mkdir(mode=0o700)
 data={'nonce':nonce,'path':str(path),'checksum':checksum,'inode':info.st_ino,'device':info.st_dev,'mode':info.st_mode,'fault_inode':None}
 with record.open('x') as f:json.dump(data,f)
 record.chmod(0o600)
 path.rename(payload)
 if mode=='empty':
  fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
  data['fault_inode']=path.lstat().st_ino
  record.write_text(json.dumps(data))
 print(json.dumps({'injected':True,'original_sha256':checksum,'original_inode':info.st_ino}))
elif action=='restore':
 if not private.exists():
  print(json.dumps({'restored':True,'mutation_found':False}));sys.exit(0)
 assert private.is_dir() and not private.is_symlink() and not record.is_symlink()
 data=json.loads(record.read_text());assert data['nonce']==nonce and data['path']==str(path) and data['checksum']==checksum
 if payload.exists():
  info=regular(payload);assert info.st_ino==data['inode'] and info.st_dev==data['device'] and info.st_mode==data['mode'] and digest(payload)==checksum
  if path.exists():
   assert mode=='empty' and regular(path).st_ino==data['fault_inode'] and path.stat().st_size==0
   path.unlink()
  payload.rename(path)
 else:
  assert regular(path).st_ino==data['inode'] and digest(path)==checksum
 assert digest(path)==checksum
 record.unlink();private.rmdir()
 print(json.dumps({'restored':True,'mutation_found':True,'restored_sha256':checksum}))
else:raise ValueError('unsupported fault action')
'''


@contextmanager
def file_fault(root, path, owner, mode, checksum, *, commander=command):
    root, path = Path(root).absolute(), Path(path).absolute()
    require(root in path.parents and '..' not in path.parts and mode in ('missing', 'empty')
            and re.fullmatch('rbacc[0-9]+a[0-9]+', owner) and SHA.fullmatch(checksum), 'bounded own dependency fault required')
    nonce = secrets.token_hex(16)
    arguments = [root, path, owner, mode, checksum, nonce]
    try:
        observed = json.loads(commander(['sudo', '-n', sys.executable, '-c', FAULT_CODE, 'begin', *arguments], timeout=180))
        require(observed.get('injected') is True, 'dependency fault did not occur')
        yield observed
    finally:
        restored = json.loads(commander(['sudo', '-n', sys.executable, '-c', FAULT_CODE, 'restore', *arguments], timeout=180))
        require(restored.get('restored') is True, 'own dependency file was not restored')


def _state(context):
    kc = context['kc']
    with context['client_factory']() as client:
        active = runtime.public_snapshot(runtime.snapshot_state(client, kc))
    rows = json.loads(kc('-n', 'rbd-system', 'get', 'rbdcomponents', '-o', 'json'))['items']
    components = {row['metadata']['name']: {'uid': row['metadata']['uid'], 'generation': row['metadata'].get('generation'),
                  'image': row.get('spec', {}).get('image')} for row in rows if row['metadata']['name'] in ROLES}
    require(set(components) == set(ROLES), 'all original platform components required')
    document = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-o', 'json'))
    # Executor/verifier Jobs deliberately reuse the API image; they are not the
    # platform API workload and their completed Pods must not certify or break it.
    document['items'] = [pod for pod in document['items'] if not any(
        owner.get('kind') == 'Job' for owner in pod.get('metadata', {}).get('ownerReferences', []))]
    pods = runtime.pod_evidence(document, context['expected']['platform_images'], context['architecture'],
                                required_roles=frozenset(ROLES.values()))
    import mq_retention
    mq = mq_retention.capture(kc, MQ_SCOPE)
    return {'active': active, 'components': components, 'pods': sorted(pods, key=lambda value: (value['role'], value['pod_uid'])), 'mq': mq}


def _mq_evidence(before, after):
    import mq_retention
    proof = mq_retention.verify(before['mq'], after['mq'])
    return {'before': before['mq'], 'after': after['mq'], 'proof': proof}


def _idle(context):
    clock, sleep = context.get('clock', time.monotonic), context.get('sleep', time.sleep)
    until = clock()+120
    while True:
        with context['client_factory']() as client:
            status, value = request_status(client, 'GET', '/operations')
        require(status == 200 and isinstance(value.get('bean'), list), 'actual durable operation list required')
        jobs = json.loads(context['kc']('-n', 'rbd-system', 'get', 'jobs', '-o', 'json'))['items']
        if (all(row.get('status') in ('succeeded', 'failed', 'partial_failed') for row in value['bean'])
                and not any(row.get('status', {}).get('active', 0) for row in jobs)):
            return
        require(clock() < until, 'previous operation or node/build executor is still active')
        sleep(2)


def _archive(context, platform=False):
    if platform:
        path = context['materials']['platform']
        checksum = context.get('platform_archive_sha256')
        if checksum is None:
            checksum = context.get('assets', {}).get('original_inputs', {}).get('platform', {}).get('archive_ref', {}).get('sha256')
    else:
        row = context['materials']['environment_a']
        path, checksum = row['archive'], row['archive_ref']['sha256']
    require(isinstance(checksum, str) and SHA.fullmatch(checksum), 'externally verified signed archive SHA256 required')
    return runtime.independent_file(path, checksum), checksum


def bad_hash(context):
    _official_scenario(context)
    archive, checksum = _archive(context, platform=True)
    wrong = ('0' if checksum[0] != '0' else '1')+checksum[1:]
    before = _state(context)
    with context['client_factory']() as client:
        package = client.request('POST', '/packages', {'name': archive.name, 'size': archive.stat().st_size, 'sha256': wrong})
        package_id = identifier(package.get('id'))
        offset = 0
        with archive.open('rb') as stream:
            while body := stream.read(CHUNK):
                package = client.request('PUT', '/packages/'+package_id+'/content', body=body, headers={'Upload-Offset': str(offset)})
                offset += len(body)
                require(package.get('id') == package_id and package.get('offset') == offset, 'actual bad-hash upload offset differs')
        client.request('POST', '/packages/'+package_id+'/complete', {})
    until = time.monotonic()+context.get('operation_timeout', 5400)
    while time.monotonic() < until:
        with context['client_factory']() as client:
            package = client.request('GET', '/packages/'+package_id)
        require(package.get('id') == package_id and package.get('sha256') == wrong, 'bad-hash package identity differs')
        if package.get('status') == 'invalid':
            require(re.search(r'archive SHA256|archive.*hash|sha256.*mismatch', package.get('error', ''), re.I), 'package failed for an unrelated reason')
            after = _state(context)
            require(after == before, 'bad-hash rejection changed active environment or platform')
            mq = _mq_evidence(before, after)
            return {'passed': True, 'package_id': package_id, 'archive_sha256_rejected': True,
                    'active_and_platform_unchanged': True, 'mq_retention': mq, 'package_record_retained_on_disposable_fixture': True}
        require(package.get('status') == 'parsing', 'wrong checksum was accepted or verification did not run')
        time.sleep(2)
    raise ValueError('actual bad-hash verification did not terminate')


def _architecture_reason(message, architecture, node_name):
    """Recognize the receiver's exact architecture errors, not the word itself."""
    messages = {'bundle does not cover target architecture "'+architecture+'"',
                'package is missing node '+node_name+' architecture '+architecture}
    for component in ROLES:
        messages.add('component '+component+' is missing node architecture '+architecture)
        messages.add('component '+component+' does not cover architecture '+architecture)
    return isinstance(message, str) and message in messages


def wrong_architecture_rejection(context):
    """Consume an outer-verified original signed variant; never rewrite or execute it."""
    _official_scenario(context)
    supplement = context.get('negative_assets') or {}
    require(isinstance(supplement, dict), 'verified negative-input supplement required')
    row = supplement.get('wrong_architecture')
    if row is None or (isinstance(row, dict) and row.get('status') in ('pending', 'unsupported') and row.get('complete') is False):
        return {'passed': False, 'unsupported': 'signed_wrong_architecture_negative_archive_missing', 'operation_submitted': False}
    require(isinstance(row, dict) and row.get('status') == 'materialized' and row.get('complete') is True
            and isinstance(row.get('materialized'), dict), 'completed outer-verified architecture input required')
    material = row['materialized']
    architecture = context['architecture']
    require(architecture in ('amd64', 'arm64'), 'native target architecture required')
    other = 'arm64' if architecture == 'amd64' else 'amd64'
    manifest, reference = material.get('manifest'), material.get('archive_ref')
    require(isinstance(manifest, dict) and manifest.get('kind') == 'platform'
            and manifest.get('version') == context['expected']['version'] and manifest.get('architectures') == [other]
            and material.get('architecture', other) == other and isinstance(reference, dict)
            and isinstance(reference.get('sha256'), str) and SHA.fullmatch(reference['sha256']),
            'the original current platform archive must declare exactly the other architecture')
    _ordinary_platform_manifest(manifest)
    archive, checksum = runtime.independent_file(material['archive'], reference['sha256']), reference['sha256']
    size = archive.stat().st_size
    require(0 < size <= MAX_ARCHIVE and ('size' not in reference or reference['size'] == size),
            'original negative archive size differs')
    _idle(context)
    nodes = json.loads(context['kc']('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1 and nodes[0].get('status', {}).get('nodeInfo', {}).get('architecture') == architecture
            and isinstance(nodes[0].get('metadata', {}).get('name'), str) and nodes[0]['metadata']['name'],
            'one actual native architecture target required')
    node_name = nodes[0]['metadata']['name']
    before = _state(context)
    result = None
    try:
        with context['client_factory']() as client:
            package = client.request('POST', '/packages', {'name': archive.name, 'size': size, 'sha256': checksum})
            package_id = identifier(package.get('id'))
            offset = 0
            with archive.open('rb') as source:
                while body := source.read(CHUNK):
                    package = client.request('PUT', '/packages/'+package_id+'/content', body=body, headers={'Upload-Offset': str(offset)})
                    offset += len(body)
                    require(package.get('id') == package_id and package.get('offset') == offset,
                            'negative archive upload did not preserve the exact original bytes')
            client.request('POST', '/packages/'+package_id+'/complete', {})
        clock, sleep = context.get('clock', time.monotonic), context.get('sleep', time.sleep)
        until = clock()+context.get('operation_timeout', 5400)
        while clock() < until:
            with context['client_factory']() as client:
                package = client.request('GET', '/packages/'+package_id)
            require(package.get('id') == package_id and package.get('sha256') == checksum
                    and package.get('size') == size and package.get('offset') == size,
                    'negative package identity differs from the verified original archive')
            if package.get('status') == 'invalid':
                require(_architecture_reason(package.get('error'), architecture, node_name),
                        'package was rejected for something other than its missing native architecture')
                stage = 'package-verification'
                break
            if package.get('status') == 'ready':
                _ordinary_platform_manifest(package.get('manifest'))
                require(package.get('kind') == 'platform' and package.get('manifest', {}).get('architectures') == [other],
                        'receiver verified a different architecture package')
                with context['client_factory']() as client:
                    status, response = request_status(client, 'POST', '/packages/'+package_id+'/plans', {'action': 'platform'})
                plan = response.get('bean')
                require(status == 200 and isinstance(plan, dict) and plan.get('package_id') == package_id
                        and plan.get('action') == 'platform' and plan.get('can_execute') is False,
                        'a verified other-architecture package must be blocked before execution')
                checks = plan.get('checks', [])
                matches = [check for check in checks if isinstance(check, dict) and check.get('name') == 'target_architectures']
                require(len(matches) == 1 and matches[0].get('status') == 'failed'
                        and _architecture_reason(matches[0].get('message'), architecture, node_name),
                        'the original target_architectures check did not prove the missing native architecture')
                stage = 'architecture-preflight'
                break
            require(package.get('status') == 'parsing', 'negative package verification did not execute')
            sleep(2)
        else:
            raise ValueError('negative package verification did not finish')
        result = {'passed': True, 'package_id': package_id, 'archive_sha256': checksum, 'archive_architecture': other,
                'native_architecture': architecture, 'rejection_stage': stage, 'operation_submitted': False,
                'active_and_platform_unchanged': True, 'original_signed_archive_reused_unchanged': True,
                'package_record_retained_on_disposable_fixture': True}
        return result
    finally:
        after = _state(context)
        require(after == before, 'architecture rejection changed platform targets, imageIDs or active environment')
        if result is not None: result['mq_retention'] = _mq_evidence(before, after)


def insufficient_space(context):
    _official_scenario(context)
    # Declared size alone exercises CreatePackage's two-copy space check; no fill file is allocated.
    text = context['kc']('-n', 'rbd-system', 'exec', 'deployment/rbd-api', '--', 'sh', '-c',
                         'df -Pk "${OFFLINE_UPGRADE_ROOT:-/offline-upgrades}"')
    fields = text.strip().splitlines()[-1].split()
    require(len(fields) >= 6 and fields[-3].isdigit(), 'actual package-volume available blocks required')
    available = int(fields[-3])*1024
    size = space_request_size(available)
    if size is None:
        return {'passed': False, 'unsupported': 'package_limit_cannot_exceed_actual_free_space_without_filling_disk'}
    before = _state(context)
    with context['client_factory']() as client:
        status, body = request_status(client, 'POST', '/packages', {'name': 'recovery-space-probe.tar', 'size': size, 'sha256': '0'*64})
    require_rejection(status, body, 503, r'insufficient space')
    after = _state(context)
    require(after == before, 'space rejection changed active environment or platform')
    mq = _mq_evidence(before, after)
    return {'passed': True, 'available_bytes': available, 'declared_bytes': size, 'http_status': status,
            'no_fill_file_allocated': True, 'active_and_platform_unchanged': True, 'mq_retention': mq}


def _ordinary_platform_manifest(manifest):
    require(isinstance(manifest, dict) and manifest.get('kind') == 'platform'
            and isinstance(manifest.get('components'), dict) and set(manifest['components']) == set(ROLES),
            'ordinary signed platform packages must contain exactly the four updated components and retain MQ')


def _submit_same_candidate(context, package_id):
    with context['client_factory']() as client:
        package = client.request('GET', '/packages/'+identifier(package_id))
        require(package.get('id') == package_id and package.get('kind') == 'platform' and package.get('status') == 'ready',
                'the original verified ordinary platform package is required')
        _ordinary_platform_manifest(package.get('manifest'))
        plan = client.request('POST', '/packages/'+identifier(package_id)+'/plans', {'action': 'platform'})
        require(plan.get('package_id') == package_id and plan.get('action') == 'platform' and plan.get('can_execute') is True
                and plan.get('checks') and all(row.get('status') == 'passed' for row in plan['checks']), 'same-candidate preflight must really pass before injection')
        changes = plan.get('changes', [])
        require(isinstance(changes, list) and len(changes) == len(ROLES) and all(isinstance(row, dict) for row in changes)
            and {row.get('component') for row in changes} == set(ROLES) and all(row.get('component') in ROLES and any(
            ref.get('role') == ROLES[row['component']] and ref.get('reference', '').rsplit('@', 1)[-1] == row.get('target', '').rsplit('@', 1)[-1]
            for ref in context['expected']['registry_refs']) for row in changes), 'different-image upgrade requires an explicit reviewed bridge')
        plan_id = identifier(plan.get('id'))
        operation = client.request('POST', '/operations', {'plan_id': plan_id},
                                   headers={'Idempotency-Key': hashlib.sha256(plan_id.encode()).hexdigest()})
    require(operation.get('package_id') == package_id and operation.get('action') == 'platform'
            and operation.get('status') in ('pending', 'running'), 'Accepted is not a completed operation')
    identifier(operation.get('id'))
    return operation


def _dependency_target(context, active, missing_sdk):
    pods = json.loads(context['kc']('-n', 'rbd-system', 'get', 'pods', '-l', 'name=rbd-chaos', '-o', 'json'))['items']
    roots = set()
    for pod in pods:
        if pod.get('metadata', {}).get('deletionTimestamp'):
            continue
        volumes = {row['name']: row for row in pod['spec']['volumes']}
        for container in pod['spec']['containers']:
            for mount in container.get('volumeMounts', []):
                volume = volumes.get(mount['name'], {})
                if mount.get('mountPath') == '/grdata' and not mount.get('subPath') and volume.get('hostPath', {}).get('path'):
                    roots.add(volume['hostPath']['path'].rstrip('/')+'/cnb')
    require(len(roots) == 1, 'one observed native chaos host mount required')
    root = Path(roots.pop())
    snapshot_id, architecture = active['id'], context['architecture']
    require(root.is_absolute() and SHA.fullmatch(snapshot_id), 'actual native dependency identity required')
    target = root/'releases'/snapshot_id/architecture
    read = "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); assert p.is_file() and not any(x.is_symlink() for x in (p,*p.parents)) and p.stat().st_size<=8*1024**2; print(p.read_text())"
    inventory = json.loads(command(['sudo', '-n', sys.executable, '-c', read, target/'.offline-files.json']))
    require(inventory.get('schema_version') == 1 and SHA.fullmatch(inventory.get('archive_sha256', ''))
            and isinstance(inventory.get('files'), dict) and 0 < len(inventory['files']) <= 100000, 'actual retained signed dependency inventory required')
    if not missing_sdk:
        path = root/('.ready-'+snapshot_id+'-'+architecture)
        return root, path, hashlib.sha256(inventory['archive_sha256'].encode()).hexdigest(), inventory['archive_sha256']
    files = [(name, row) for name, row in sorted(inventory['files'].items()) if type(row.get('size')) is int and row['size'] > 0]
    require(files, 'retained SDK payload inventory is empty')
    name, metadata = files[0]
    relative = PurePosixPath(name)
    require(not relative.is_absolute() and '..' not in relative.parts and str(relative) == name
            and SHA.fullmatch(metadata.get('sha256', '')), 'signed dependency file path or checksum invalid')
    return root, target/name, metadata['sha256'], inventory['archive_sha256']


def dependency_rejection_and_retry(context, mode):
    _official_scenario(context)
    require(mode in ('missing-sdk', 'missing-marker', 'empty-marker'), 'bounded dependency scenario required')
    _idle(context)
    archive, checksum = _archive(context, platform=True)
    with context['client_factory']() as client:
        package = context['host'].upload(client, archive, checksum)
    require(package.get('kind') == 'platform', 'verified signed current platform package required')
    _ordinary_platform_manifest(package.get('manifest'))
    before = _state(context)
    root, path, original_sha, dependency_sha = _dependency_target(context, before['active'], mode == 'missing-sdk')
    owner = runtime.host_identity(context['environment'], context['architecture'])
    baseline = capture_verifier_baseline(context, before)
    target = root/'releases'/before['active']['id']/context['architecture']
    relative_path = path.relative_to(target).as_posix() if mode == 'missing-sdk' else ''
    failed = None
    verifier = None
    with file_fault(root, path, owner, 'empty' if mode == 'empty-marker' else 'missing', original_sha):
        submitted = _submit_same_candidate(context, package['id'])
        failed = wait_terminal(context, submitted['id'], package['id'], 'platform', expected_failure=True)
        executor = wait_failed_executor(context, failed, baseline)
        verifier = observe_dependency_verifier(context, failed, baseline,
            snapshot_id=before['active']['id'], archive_sha256=dependency_sha, mode=mode,
            dependency_root=root, relative_path=relative_path)
        require(verifier['verifier_count'] == executor['failed_runs'],
                'every exhausted executor run must have its own exact dependency verifier evidence')
        verifier['executor'] = executor
        require(_state(context) == before, 'dependency rejection changed a platform component or active environment')
    require(failed is not None and _state(context) == before, 'restored dependency or pre-retry state differs')
    # Failure is persisted just before the old executor exits. Observe its actual
    # termination instead of racing Retry's fencing check or deleting its Job.
    _idle(context)
    with context['client_factory']() as client:
        retried = client.request('POST', '/operations/'+failed['id']+'/retry', {})
    require_retry(failed, retried)
    finished = wait_terminal(context, failed['id'], package['id'], 'platform', expected_failure=False)
    require(finished.get('attempt') == retried['attempt'], 'retry completed another executor attempt')
    after = _state(context)
    require(after['active'] == before['active'], 'retry replaced the active build environment')
    mq = _mq_evidence(before, after)
    return {'passed': True, 'scenario': mode, 'package_id': package['id'], 'operation_id': failed['id'],
            'failed_attempt': failed['attempt'], 'successful_attempt': finished['attempt'],
            'failed_before_component_replacement': True, 'verifier': verifier, 'fault_restored': True, 'active_unchanged': True, 'mq_retention': mq,
            'same_candidate_retry_completed': True, 'genuine_self_upgrade_passed': False,
            'package_record_retained_on_disposable_fixture': True}


def upload_resume_after_process_restart(context, role):
    _official_scenario(context)
    require(role in ('rbd-api', 'rbd-chaos'), 'only the isolated API/chaos process is restartable here')
    _idle(context)
    archive, checksum = _archive(context)
    before = _state(context)
    with context['client_factory']() as client:
        package = client.request('POST', '/packages', {'name': archive.name, 'size': archive.stat().st_size, 'sha256': checksum})
        package_id = identifier(package.get('id'))
        with archive.open('rb') as source:
            first = source.read(min(CHUNK, max(1, archive.stat().st_size//2)))
        require(0 < len(first) < archive.stat().st_size, 'a genuinely partial upload is required before restart')
        partial = client.request('PUT', '/packages/'+package_id+'/content', body=first, headers={'Upload-Offset': '0'})
        require(partial.get('id') == package_id and partial.get('offset') == len(first), 'partial upload was not committed')
    kind = 'deployment' if role == 'rbd-api' else 'daemonset'
    old = {row['pod_uid'] for row in before['pods'] if row['role'] == role}
    require(old, 'original process Pod identity missing')
    context['kc']('-n', 'rbd-system', 'rollout', 'restart', kind+'/'+role)
    context['kc']('-n', 'rbd-system', 'rollout', 'status', kind+'/'+role, '--timeout=900s')
    with context['client_factory']() as client:
        observed = client.request('GET', '/packages/'+package_id)
        require(observed.get('offset') == len(first) and observed.get('id') == package_id, 'durable upload offset changed after process restart')
        verified = context['host'].upload(client, archive, checksum, package_id=package_id)
        require(verified.get('id') == package_id and verified.get('status') == 'ready' and verified.get('kind') == 'build-environment',
                'resumed exact signed package did not verify')
    after = _state(context)
    new = {row['pod_uid'] for row in after['pods'] if row['role'] == role}
    require(new and old.isdisjoint(new) and before['active'] == after['active'], 'process restart or active identity retention not observed')
    mq = _mq_evidence(before, after)
    return {'passed': True, 'role': role, 'package_id': package_id, 'committed_offset': len(first),
            'same_upload_resumed': True, 'new_process_pod_observed': True, 'active_environment_preserved': True,
            'same_candidate_images_verified': True, 'genuine_self_upgrade_passed': False, 'mq_retention': mq}


def run(context):
    """Execute safe cases serially; incomplete signed-input scenarios stay false."""
    validate_context(context)
    boundaries = support_boundaries(context['materials'], context.get('negative_assets'))
    result = {'schema_version': 1, 'kind': 'rainbond-release-recovery-evidence', 'architecture': context['architecture'],
              'test_only': False, 'ready': False, 'negative_cases_passed': False, 'same_image_process_retry_passed': False,
              'genuine_self_upgrade_passed': False, 'rollback_passed': False, 'support': boundaries, 'cases': {},
              **{key: context['expected'][key] for key in ('version', 'entrypoints_sha256', 'candidate_producer') if key in context['expected']}}
    operations = [('bad-hash', lambda: bad_hash(context)), ('insufficient-space', lambda: insufficient_space(context)),
                  *((mode, lambda mode=mode: dependency_rejection_and_retry(context, mode))
                    for mode in ('missing-sdk', 'missing-marker', 'empty-marker')),
                  ('wrong-architecture', lambda: wrong_architecture_rejection(context)),
                  *((role+'-process-resume', lambda role=role: upload_resume_after_process_restart(context, role))
                    for role in ('rbd-api', 'rbd-chaos'))]
    for name, execute in operations:
        try:
            result['cases'][name] = execute()
        except Exception:
            # Stop further mutations if an earlier scenario or restoration failed.
            result['cases'][name] = {'passed': False, 'error': 'scenario or own-resource restoration failed; raw diagnostics withheld'}
            break
    result['same_image_process_retry_passed'] = all(result['cases'].get(role+'-process-resume', {}).get('passed') is True
                                                   for role in ('rbd-api', 'rbd-chaos'))
    result['safe_negative_cases_passed'] = all(result['cases'].get(name, {}).get('passed') is True
        for name in ('bad-hash', 'insufficient-space', 'missing-sdk', 'missing-marker', 'empty-marker'))
    result['negative_cases_passed'] = (result['safe_negative_cases_passed']
        and result['cases'].get('wrong-architecture', {}).get('passed') is True)
    # Different-image self-upgrade and rollback still have no reviewed input protocol.
    path = Path(context['output'])/'recovery-scenarios.json'
    with path.open('x') as target:
        json.dump(result, target, sort_keys=True, indent=2); target.write('\n')
    return result

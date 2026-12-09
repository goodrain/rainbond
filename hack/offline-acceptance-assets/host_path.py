#!/usr/bin/env python3
"""Use ROI, Helm and the existing offline API on an isolated acceptance host.

This helper never treats an HTTP 202 or a successful Helm process as a passed
installation/upgrade. Runtime owners must collect Pod imageID and business proof.
"""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_METADATA = 4 * 1024**2
MAX_ARCHIVE = 40 * 1024**3
CHUNK_BYTES = 20 * 1024**2
ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
SHA = re.compile(r'[a-f0-9]{64}\Z')
# No exact read-only legacy queue probe has been reviewed yet. The current MQ
# size metric uses a different key from enqueue/pop and cannot authorize a bridge.
SUPPORTED_LEGACY_QUEUE_SOURCES = frozenset()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def regular(value):
    path = Path(value).absolute()
    require(not any(item.is_symlink() for item in (path, *path.parents)), 'symlink input rejected')
    try:
        info = path.stat()
    except OSError:
        raise ValueError('input file absent or inaccessible') from None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'regular independent file required')
    return path


def sha_file(path):
    result = hashlib.sha256()
    with regular(path).open('rb') as stream:
        for raw in iter(lambda: stream.read(1024**2), b''):
            result.update(raw)
    return result.hexdigest()


def fixed(path, expected_sha256):
    require(isinstance(expected_sha256, str) and SHA.fullmatch(expected_sha256), 'external SHA256 binding required')
    path = regular(path)
    require(sha_file(path) == expected_sha256, 'input checksum differs')
    return path


def safe_name(value):
    require(isinstance(value, str) and value and '\\' not in value
            and not any(ord(char) < 33 for char in value), 'unsafe inventory path')
    name = PurePosixPath(value)
    require(not name.is_absolute() and '..' not in name.parts and str(name) == value,
            'unsafe inventory path')
    return value


def identifier(value):
    require(isinstance(value, str) and ID.fullmatch(value), 'invalid API object identity')
    return value


def verify_checksums(folder, sums_sha256):
    """Check all transferred bytes against externally pinned existing SHA256SUMS."""
    root = Path(folder).absolute()
    require(root.is_dir() and not any(p.is_symlink() for p in (root, *root.parents)), 'unsafe folder')
    sums = fixed(root / 'SHA256SUMS', sums_sha256)
    require(sums.stat().st_size <= MAX_METADATA, 'checksum inventory exceeds bound')
    rows = {}
    for line in sums.read_text().splitlines():
        match = re.fullmatch(r'([a-f0-9]{64})  (.+)', line)
        require(match is not None, 'invalid checksum inventory')
        checksum, name = match.groups()
        safe_name(name)
        require(name != 'SHA256SUMS' and name not in rows, 'duplicate or recursive checksum')
        fixed(root / name, checksum)
        rows[name] = checksum
    require(rows and len(rows) <= 10000, 'empty or oversized checksum inventory')
    files = set()
    for path in root.rglob('*'):
        require(not path.is_symlink(), 'folder links rejected')
        if path.is_file():
            files.add(path.relative_to(root).as_posix())
        else:
            require(path.is_dir(), 'special folder entry rejected')
    require(files == set(rows) | {'SHA256SUMS'}, 'missing or unbound transferred file')
    return rows


def native_host(architecture=None, *, root_required=False):
    actual = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine())
    require(platform.system() == 'Linux' and actual in ('amd64', 'arm64'), 'native Linux host required')
    if architecture is not None:
        require(architecture == actual, 'native host architecture differs')
    require(not root_required or os.geteuid() == 0, 'ROI requires root on the isolated host')
    return actual


def _command(argv, *, cwd=None, runner=subprocess.run):
    # Installer/configuration output can contain credentials. The acceptance
    # caller records only process status; it collects safe cluster evidence later.
    done = runner(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  check=False, timeout=10800)
    require(done.returncode == 0, 'host installation command failed; no readiness claim emitted')
    return {'exit_code': done.returncode, 'platform_deployed': False, 'ready': False}


def install(folder, architecture, cluster_config, sums_sha256, *, runner=subprocess.run):
    """Run the original full ROI installer after a complete hash check."""
    native_host(architecture, root_required=True)
    root = Path(folder).absolute()
    rows = verify_checksums(root, sums_sha256)
    required = {'roi', 'offline-packages/install.sh', 'offline-packages/rainbond.tgz',
                'offline-packages/rke2.linux-' + architecture + '.tar.gz'}
    require(required <= set(rows), 'complete ROI installer inputs are absent')
    require(any(name.startswith('offline-packages/rainbond-images-') and name.endswith('.tar.zst') for name in rows),
            'platform, operator and system image archive required')
    require(any(name.startswith('offline-packages/rke2-images') and name.endswith('.tar.zst') for name in rows),
            'cold Kubernetes system images required')
    config = regular(cluster_config)
    # ROI resolves its local offline-packages beside the original working folder.
    result = _command([str(root / 'roi'), 'up', '-f', str(config), '--mode', 'offline'],
                      cwd=root, runner=runner)
    return {**result, 'transport': 'roi-up-offline', 'architecture': architecture,
            'sha256sums_sha256': sums_sha256}


def bootstrap_capability(chart, chart_sha256, original_values, original_values_sha256,
                         candidate_values, candidate_values_sha256, *, kubeconfig,
                         drain_evidence, release='rainbond', namespace='rbd-system', runner=subprocess.run):
    """Use existing Helm upgrade to install a reviewed capability baseline.

    The original 6.12 binary lacks the package API. This bridge is a distinct,
    measured installation step; it cannot be counted as a signed package upgrade.
    Images must already be imported through the existing offline ROI path.
    """
    native_host()
    chart = fixed(chart, chart_sha256)
    require(chart.name.endswith('.tgz'), 'local reviewed packaged chart required')
    values = fixed(original_values, original_values_sha256)
    target = fixed(candidate_values, candidate_values_sha256)
    config = regular(kubeconfig)
    identifier(release)
    identifier(namespace)
    validate_legacy_drain(drain_evidence)
    observed = runner(['kubectl', '--kubeconfig', str(config), 'get', 'namespace', 'kube-system',
                       '-o', 'jsonpath={.metadata.uid}'], stdin=subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=30)
    require(observed.returncode == 0 and isinstance(observed.stdout, bytes)
            and observed.stdout.decode().strip() == drain_evidence['cluster_uid'],
            'legacy drain evidence belongs to a different cluster')
    result = _command(['helm', 'upgrade', release, str(chart), '--namespace', namespace,
                       '--kubeconfig', str(config), '--values', str(values), '--values', str(target),
                       '--wait', '--timeout', '30m'], runner=runner)
    return {**result, 'transport': 'existing-helm-upgrade', 'baseline_transport_only': True,
            'signed_upgrade_passed': False, 'chart_sha256': chart_sha256}


def validate_legacy_drain(evidence):
    require(isinstance(evidence, dict) and evidence.get('kind') == 'rainbond-legacy-build-drain'
            and evidence.get('schema_version') == 1 and isinstance(evidence.get('cluster_uid'), str)
            and evidence['cluster_uid'] and type(evidence.get('observed_at')) is int
            and 0 <= time.time() - evidence['observed_at'] <= 60
            and evidence.get('new_builds_blocked') is True
            and type(evidence.get('active_build_count')) is int and evidence['active_build_count'] == 0
            and type(evidence.get('legacy_queued_request_count')) is int and evidence['legacy_queued_request_count'] == 0,
            'fresh measured maintenance and complete legacy queue/build drain required')
    refs = evidence.get('measurement_refs')
    require(isinstance(refs, dict) and set(refs) == {'admission', 'inflight', 'queue'},
            'separate raw admission, inflight and exact queue observations required')
    measurements = {}
    for kind, reference in refs.items():
        require(isinstance(reference, dict) and set(reference) == {'path', 'sha256', 'size'}
                and type(reference.get('size')) is int and 0 < reference['size'] <= MAX_METADATA,
                'bounded original raw observation files required')
        path = fixed(reference['path'], reference['sha256'])
        require(path.stat().st_size == reference['size'], 'raw observation size differs')
        raw = json.loads(path.read_bytes())
        require(isinstance(raw, dict) and raw.get('schema_version') == 1
                and raw.get('kind') == 'rainbond-legacy-' + kind + '-observation'
                and raw.get('cluster_uid') == evidence['cluster_uid']
                and type(raw.get('observed_at')) is int
                and 0 <= time.time() - raw['observed_at'] <= 60,
                'raw observation identity or freshness differs')
        require(raw.get('source') not in ('manual', 'metric_size', 'mq_size_metric'),
                'manual or wrong-key MQ metrics cannot authorize legacy migration')
        measurements[kind] = raw
    admission, inflight, queue = (measurements[k] for k in ('admission', 'inflight', 'queue'))
    require(admission.get('source') == 'isolated-runtime-admission-gate/v1'
            and admission.get('new_builds_blocked') is True,
            'actual isolated runtime admission gate observation required')
    require(inflight.get('source') == 'isolated-runtime-builder-phases/v1'
            and isinstance(inflight.get('phases'), dict)
            and set(inflight['phases']) == {'clone', 'discover', 'build'}
            and all(type(count) is int and count == 0 for count in inflight['phases'].values()),
            'all clone/discover/build phases must be observed drained')
    require(queue.get('source') in SUPPORTED_LEGACY_QUEUE_SOURCES,
            'no reviewed exact-key read-only legacy MQ probe available; baseline bridge blocked')
    require(queue.get('readonly') is True and queue.get('key_matches_enqueue_pop') is True
            and isinstance(queue.get('queue_key'), str) and queue['queue_key']
            and type(queue.get('count')) is int and queue['count'] == 0,
            'exact legacy enqueue/pop queue observation required')



class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    """Direct Region API client; authorization is passed only in memory."""
    def __init__(self, base, authorization, *, opener=None):
        parsed = urllib.parse.urlsplit(base)
        require(parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment
                and parsed.path.rstrip('/') == '/v2/cluster/offline', 'invalid offline API base')
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = parsed.hostname == 'localhost'
        require(parsed.scheme == 'https' or (parsed.scheme == 'http' and local), 'HTTPS or loopback port-forward required')
        require(parsed.hostname and not any(ord(char) < 33 for char in base), 'invalid offline API base')
        require(isinstance(authorization, str) and authorization and '\r' not in authorization and '\n' not in authorization,
                'authorization must come from the protected environment')
        self.base = base.rstrip('/')
        self.authorization = authorization
        # Explicitly disable proxies and redirects so identity cannot be forwarded
        # to a public mirror or a redirected host.
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open

    def request(self, method, path, value=None, *, body=None, headers=None):
        require(re.fullmatch(r'/(?:packages|operations|build-environments)(?:/[A-Za-z0-9_-]+)*(?:)?', path),
                'invalid API path')
        require(value is None or body is None, 'ambiguous API body')
        data = json.dumps(value).encode() if value is not None else body
        request_headers = {'Authorization': self.authorization,
                           'Accept': 'application/json', 'Content-Type': 'application/json' if body is None else 'application/octet-stream'}
        if headers:
            require(set(headers) <= {'Upload-Offset', 'Idempotency-Key'}, 'unsupported API header')
            request_headers.update(headers)
        request = urllib.request.Request(self.base + path, data=data, headers=request_headers, method=method)
        try:
            with self.opener(request, timeout=30) as response:
                require(response.status in (200, 202), 'offline API HTTP request failed')
                raw = response.read(MAX_METADATA + 1)
            require(len(raw) <= MAX_METADATA, 'offline API metadata exceeds bound')
            result = json.loads(raw)
            require(isinstance(result, dict) and isinstance(result.get('bean'), dict), 'offline API envelope missing')
            return result['bean']
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as error:
            raise ValueError('offline API request failed; connection and response details withheld') from None


def _package_identity(value, package_id, file, checksum, size):
    require(isinstance(value, dict) and value.get('id') == package_id and value.get('name') == file.name
            and value.get('size') == size and value.get('sha256') == checksum,
            'server package differs from fixed local archive')
    require(type(value.get('offset')) is int and 0 <= value['offset'] <= size, 'invalid committed upload offset')


def upload(client, archive, archive_sha256, *, package_id=None, chunk_bytes=CHUNK_BYTES, deadline=10800):
    """Upload/resume exact bytes and wait for signature/content verification."""
    file = fixed(archive, archive_sha256)
    size = file.stat().st_size
    require(0 < size <= MAX_ARCHIVE and type(chunk_bytes) is int and 0 < chunk_bytes <= CHUNK_BYTES,
            'invalid package or chunk size')
    if package_id is None:
        package = client.request('POST', '/packages', {'name': file.name, 'size': size, 'sha256': archive_sha256})
        package_id = identifier(package.get('id'))
    else:
        identifier(package_id)
        package = client.request('GET', '/packages/' + package_id)
    _package_identity(package, package_id, file, archive_sha256, size)
    require(package.get('status') in ('uploading', 'parsing', 'ready'), 'package signature or content rejected')
    until = time.monotonic() + deadline
    if package['status'] == 'uploading':
        with file.open('rb') as stream:
            stream.seek(package['offset'])
            while package['offset'] < size:
                require(time.monotonic() < until, 'upload deadline expired')
                offset = package['offset']
                body = stream.read(min(chunk_bytes, size - offset))
                require(body, 'local package truncated while uploading')
                package = client.request('PUT', '/packages/' + package_id + '/content',
                                         body=body, headers={'Upload-Offset': str(offset)})
                _package_identity(package, package_id, file, archive_sha256, size)
                require(package['offset'] == offset + len(body), 'server committed offset differs')
        package = client.request('POST', '/packages/' + package_id + '/complete', {})
    while True:
        _package_identity(package, package_id, file, archive_sha256, size)
        if package.get('status') == 'ready':
            require(package['offset'] == size and package.get('kind') in ('platform', 'build-environment'),
                    'verified package kind or size missing')
            return package
        require(package.get('status') == 'parsing', 'package signature or content rejected')
        require(time.monotonic() < until, 'package verification deadline expired')
        package = client.request('GET', '/packages/' + package_id)
        if package.get('status') == 'parsing':
            time.sleep(2)


def wait_operation(client, operation_id, package_id, action, *, deadline=10800):
    identifier(operation_id)
    until = time.monotonic() + deadline
    while time.monotonic() < until:
        operation = client.request('GET', '/operations/' + operation_id)
        require(isinstance(operation, dict) and operation.get('id') == operation_id
                and operation.get('package_id') == package_id and operation.get('action') == action,
                'operation identity differs')
        status = operation.get('status')
        if status == 'succeeded':
            return operation
        require(status in ('pending', 'running'), 'operation failed or has unrecognized status')
        time.sleep(2)
    raise ValueError('operation deadline expired; existing operation remains available for explicit resume')


def _execute_plan(client, plan, action, runtime_usage, deadline, on_accepted):
    require(isinstance(plan, dict) and plan.get('action') == action and plan.get('can_execute') is True
            and isinstance(plan.get('checks'), list) and plan['checks']
            and all(check.get('status') == 'passed' for check in plan['checks']), 'preflight plan did not pass')
    plan_id = identifier(plan.get('id'))
    package_id = identifier(plan.get('package_id'))
    value = {'plan_id': plan_id}
    if runtime_usage is not None:
        value['runtime_usage'] = runtime_usage
    operation = client.request('POST', '/operations', value,
                               headers={'Idempotency-Key': hashlib.sha256(plan_id.encode()).hexdigest()})
    require(isinstance(operation, dict) and operation.get('package_id') == package_id
            and operation.get('action') == action, 'accepted operation differs')
    operation_id = identifier(operation.get('id'))
    if on_accepted is not None:
        on_accepted({'operation_id': operation_id, 'package_id': package_id, 'action': action})
    # Always poll; Accepted is not a successful execution.
    result = wait_operation(client, operation_id, package_id, action, deadline=deadline)
    return {'operation_id': result['id'], 'package_id': package_id, 'action': action,
            'status': result['status'], 'snapshot_id': plan.get('snapshot_id'),
            'platform_deployed': False, 'ready': False}


def execute(client, package_id, action, *, runtime_usage=None, deadline=10800, on_accepted=None):
    require(action in ('platform', 'import'), 'activation requires its separate explicit entry')
    identifier(package_id)
    value = {'action': action}
    if runtime_usage is not None:
        value['runtime_usage'] = runtime_usage
    plan = client.request('POST', '/packages/' + package_id + '/plans', value)
    require(plan.get('package_id') == package_id, 'planned package identity differs')
    return _execute_plan(client, plan, action, runtime_usage, deadline, on_accepted)


def activate(client, environment_id, *, runtime_usage=None, deadline=10800, on_accepted=None):
    identifier(environment_id)
    value = {} if runtime_usage is None else {'runtime_usage': runtime_usage}
    plan = client.request('POST', '/build-environments/' + environment_id + '/plans', value)
    require(plan.get('snapshot_id') == environment_id, 'planned environment identity differs')
    return _execute_plan(client, plan, 'activate', runtime_usage, deadline, on_accepted)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    cmd = sub.add_parser('install')
    cmd.add_argument('--folder', required=True)
    cmd.add_argument('--architecture', required=True, choices=['amd64', 'arm64'])
    cmd.add_argument('--cluster-config', required=True)
    cmd.add_argument('--sums-sha256', required=True)
    cmd = sub.add_parser('bootstrap-capability')
    for name in ('chart', 'chart-sha256', 'original-values', 'original-values-sha256',
                 'candidate-values', 'candidate-values-sha256', 'kubeconfig',
                 'drain-evidence', 'drain-evidence-sha256'):
        cmd.add_argument('--' + name, required=True)
    cmd.add_argument('--release', default='rainbond')
    cmd.add_argument('--namespace', default='rbd-system')
    for name in ('package', 'activate', 'wait'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--api-base', required=True)
        cmd.add_argument('--runtime-usage', help='Existing API runtime_usage JSON (no credentials)')
        if name == 'package':
            cmd.add_argument('--file', required=True)
            cmd.add_argument('--sha256', required=True)
            cmd.add_argument('--package-id')
            cmd.add_argument('--action', choices=['platform', 'import'], required=True)
        elif name == 'activate':
            cmd.add_argument('--environment-id', required=True)
        else:
            cmd.add_argument('--operation-id', required=True)
            cmd.add_argument('--package-id', required=True)
            cmd.add_argument('--action', choices=['platform', 'import', 'activate'], required=True)
    args = parser.parse_args(argv)
    values = vars(args).copy()
    values.pop('command')
    if args.command == 'install':
        result = install(**values)
    elif args.command == 'bootstrap-capability':
        drain = fixed(values.pop('drain_evidence'), values.pop('drain_evidence_sha256'))
        require(drain.stat().st_size <= MAX_METADATA, 'drain evidence exceeds bound')
        values['drain_evidence'] = json.loads(drain.read_bytes())
        result = bootstrap_capability(**values)
    else:
        auth = os.environ.get('OFFLINE_ACCEPTANCE_AUTHORIZATION', '')
        client = Client(args.api_base, auth)
        runtime_usage = None
        if args.runtime_usage:
            path = regular(args.runtime_usage)
            require(path.stat().st_size <= 1024**2, 'runtime usage metadata exceeds bound')
            runtime_usage = json.loads(path.read_bytes())
            require(isinstance(runtime_usage, dict), 'runtime usage metadata must be an object')
        if args.command == 'wait':
            operation = wait_operation(client, args.operation_id, args.package_id, args.action)
            result = {'operation_id': operation['id'], 'package_id': args.package_id,
                      'action': args.action, 'status': operation['status'], 'ready': False, 'platform_deployed': False}
        elif args.command == 'activate':
            result = activate(client, args.environment_id, runtime_usage=runtime_usage)
        else:
            package = upload(client, args.file, args.sha256, package_id=args.package_id)
            require(package['kind'] == ('platform' if args.action == 'platform' else 'build-environment'),
                    'verified package is incompatible with requested action')
            result = execute(client, package['id'], args.action, runtime_usage=runtime_usage)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Host acceptance step failed closed; connection, configuration and raw response withheld.', file=sys.stderr)
        raise SystemExit(1) from None

"""Measure accepted source builds across a real A/B environment switch.

The supported retry is the existing full-capacity/maintenance callback which
returns the original accepted task to MQ. A user pressing Build again is a new
request, not a same-event failure retry. No MQ payload is manufactured here.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import time

ROOT = Path(__file__).resolve().parent
CONFIGMAP = 'rbd-offline-maintenance'
LANGUAGES = {'nodejs': 'npm', 'java': 'maven', 'python': 'pip', 'golang': 'go', 'dotnet': 'nuget'}
BUILDKIT_POINTS = ('before_a', 'after_a', 'after_api_restart', 'after_b', 'after_chaos_restart', 'finished')


def require(value, reason):
    if not value:
        raise ValueError(reason)


def write(path, value):
    temporary = path.with_name(path.name + '.new')
    with temporary.open('w') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write('\n')
    temporary.chmod(0o600)
    temporary.replace(path)


def metric(raw, name, *, topic=None):
    require(isinstance(raw, str) and len(raw) <= 8 * 1024**2, 'bounded metrics required')
    values = []
    expression = re.compile(re.escape(name) + r'(?:_total)?(?:\{([^\n}]*)\})?\s+([0-9]+(?:\.0+)?)\s*\Z')
    for line in raw.splitlines():
        found = expression.fullmatch(line)
        if found and (topic is None or re.search(r'(?:^|,)topic="' + re.escape(topic) + r'"(?:,|$)', found[1] or '')):
            values.append(int(found[2].split('.')[0]))
    require(len(values) == 1, 'one actual configured metric required')
    return values[0]


def capacity(raw):
    count = metric(raw, 'builder_exporter_builder_max_concurrent_task')
    require(2 <= count <= 16, 'test supports an actual source concurrency limit between 2 and 16')
    return count


def positive_queue(raw):
    count = metric(raw, 'acp_mq_exporter_queue_message_number', topic='builder')
    require(count > 0, 'a real positive queued builder count is required; zero proves nothing')
    return count


def service_metric(kc, service, reader):
    document = json.loads(kc('-n', 'rbd-system', 'get', 'service', service, '-o', 'json'))
    ports = document.get('spec', {}).get('ports', [])
    require(0 < len(ports) <= 8, 'bounded actual service ports required')
    for port in ports:
        number = port.get('port')
        if type(number) is not int or not 0 < number <= 65535:
            continue
        try:
            raw = kc('get', '--raw', '/api/v1/namespaces/rbd-system/services/' + service + ':' + str(number) + '/proxy/metrics')
            return reader(raw)
        except ValueError:
            continue
    raise ValueError('actual read-only service metric unavailable')


class Maintenance:
    """Pause only with an owned operation; resume with UID/version preconditions."""
    def __init__(self, kc, operation, private):
        require(re.fullmatch(r'[a-z0-9-]{1,63}', operation), 'bounded maintenance operation required')
        self.kc, self.operation, self.private = kc, operation, private
        self.uid, self.original, self.attempted, self.restored = None, None, False, False

    def current(self):
        raw = self.kc('-n', 'rbd-system', 'get', 'configmap', CONFIGMAP, '-o', 'json', '--ignore-not-found')
        return json.loads(raw) if raw.strip() else None

    def patch(self, current, data):
        operations = [{'op': 'test', 'path': '/metadata/uid', 'value': current['metadata']['uid']},
                      {'op': 'test', 'path': '/metadata/resourceVersion', 'value': current['metadata']['resourceVersion']},
                      {'op': 'add', 'path': '/data', 'value': data}]
        self.kc('-n', 'rbd-system', 'patch', 'configmap', CONFIGMAP, '--type=json', '-p', json.dumps(operations))

    def pause(self):
        current = self.current()
        require(current is None or current.get('data', {}).get('paused') != 'true', 'existing maintenance must not be overridden')
        self.original = copy.deepcopy(current.get('data', {})) if current else None
        self.attempted = True
        if current:
            self.uid = current['metadata']['uid']
            self.patch(current, {**self.original, 'paused': 'true', 'operation_id': self.operation})
        else:
            path = self.private / 'maintenance.json'
            write(path, {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': CONFIGMAP, 'namespace': 'rbd-system'},
                         'data': {'paused': 'true', 'operation_id': self.operation}})
            self.kc('create', '-f', str(path))
        observed = self.current()
        require(observed and observed.get('data', {}).get('paused') == 'true'
                and observed['data'].get('operation_id') == self.operation, 'test maintenance was not applied')
        self.uid = observed['metadata']['uid']

    def resume(self):
        current = self.current()
        require(current and (self.uid is None or current['metadata']['uid'] == self.uid)
                and current.get('data', {}).get('operation_id') == self.operation,
                'maintenance ownership changed; foreign operation is not modified')
        self.patch(current, self.original if self.original is not None else {'paused': 'false', 'operation_id': self.operation})
        after = self.current()
        require(after and after['metadata']['uid'] == current['metadata']['uid']
                and after.get('data', {}).get('paused') != 'true', 'test maintenance did not resume')
        if self.original is None:
            # Raw DELETE accepts a DeleteOptions body. UID and resourceVersion
            # preconditions make deletion atomic even if another operation races.
            options = self.private / 'maintenance-delete.json'
            write(options, {'apiVersion': 'v1', 'kind': 'DeleteOptions', 'preconditions': {
                'uid': after['metadata']['uid'], 'resourceVersion': after['metadata']['resourceVersion']}})
            self.kc('delete', '--raw', '/api/v1/namespaces/rbd-system/configmaps/' + CONFIGMAP,
                    '--filename', str(options))
            require(self.current() is None, 'created maintenance object was not removed')
        self.restored = True


def wait(condition, *, timeout=600, process=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        if process is not None:
            require(process.poll() is None, 'freeze fixture process stopped before completing its phase')
        time.sleep(0.25)
    raise ValueError('actual freeze phase did not become observable within its limit')


def phase(private, wanted, process):
    path = private / 'phase.json'
    def read():
        if not path.is_file():
            return None
        require(path.stat().st_size <= 128 * 1024, 'phase metadata exceeded its bound')
        try:
            value = json.loads(path.read_bytes())
        except json.JSONDecodeError:
            return None
        return value if value.get('phase') == wanted else None
    return wait(read, timeout=1200, process=process)


def snapshot_pair(kc, materials):
    documents = json.loads(kc('-n', 'rbd-system', 'get', 'configmaps', '-l', 'rainbond.io/cnb-environment=true', '-o', 'json'))
    snapshots = []
    for row in documents.get('items', []):
        value = json.loads(row.get('data', {}).get('snapshot.json', '{}'))
        if row.get('immutable') is True:
            snapshots.append(value)
    result = {}
    for label in ('a', 'b'):
        environment = materials['environment_' + label]
        matches = [value for value in snapshots if value.get('lock_sha256') == environment['lock_sha256']
                   and value.get('languages') == environment['languages'] and same_cnb_images(value.get('images'), environment['images'])]
        require(len(matches) == 1 and re.fullmatch('[a-f0-9]{64}', matches[0].get('id', '')),
                'one actual imported immutable environment must match each signed inventory')
        result[label] = matches[0]
    require(result['a']['id'] != result['b']['id'], 'different A/B environments required')
    return result


def same_cnb_images(left, right):
    # A package can archive BuildKit without making it an active CNB setting.
    # Global Dockerfile/VM BuildKit configuration is independently validated.
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    roles = {'builder', 'run'} | ({'php_builder', 'php_run'} & (set(left) | set(right)))
    return all(key in left and key in right and isinstance(left[key], str)
               and left[key].rsplit('@', 1)[-1] == right[key].rsplit('@', 1)[-1] for key in roles)


def buildkit_binding(value):
    require(isinstance(value, dict) and value.get('cnb_activation_controls_buildkit') is False
            and isinstance(value.get('configured_reference'), str) and value['configured_reference']
            and isinstance(value.get('reference'), str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', value['reference'])
            and re.fullmatch('[a-f0-9]{64}', value.get('configuration_sha256', ''))
            and isinstance(value.get('source'), dict) and value['source'].get('kind') in ('explicit-arg', 'compiled-default')
            and isinstance(value.get('controller_uid'), str) and value['controller_uid'],
            'actual effective independent BuildKit configuration required')
    digests = value.get('digests')
    require(isinstance(digests, list) and 0 < len(digests) <= 4 and len(set(digests)) == len(digests)
            and all(isinstance(digest, str) and re.fullmatch('sha256:[a-f0-9]{64}', digest) for digest in digests)
            and value['reference'].rsplit('@', 1)[-1] in digests, 'actual locally resolved BuildKit digest graph required')
    return {key: copy.deepcopy(value[key]) for key in ('configured_reference', 'reference', 'digests', 'configuration_sha256',
                                                     'source', 'controller_uid', 'cnb_activation_controls_buildkit')}


def require_same_buildkit(value, baseline):
    require(buildkit_binding(value) == buildkit_binding(baseline),
            'CNB activation or process recovery changed effective global BuildKit configuration')
    return True


def validate_buildkit_observations(value):
    require(isinstance(value, dict) and 'baseline' in value and all(point in value for point in BUILDKIT_POINTS),
            'global BuildKit must be observed at every environment and recovery transition')
    for point in BUILDKIT_POINTS:
        require_same_buildkit(value[point], value['baseline'])
    return True


def observe_buildkit(business, context, observations, point):
    require(point in BUILDKIT_POINTS, 'known global configuration observation point required')
    # The caller captures this before the first A/B import/activation. Reusing
    # an already active B as the original baseline could hide an earlier change.
    original = buildkit_binding(context.get('buildkit_baseline'))
    actual = buildkit_binding(business.resolve_buildkit_configuration(
        context['kubeconfig'], context['architecture'], context['expected']['source_commits']['rainbond']))
    record = observations.setdefault('global_buildkit', {})
    if 'baseline' not in record:
        record['baseline'] = original
        record['baseline_origin'] = 'caller-original-platform-observation'
    record[point] = actual
    require_same_buildkit(actual, record['baseline'])
    return actual


def retained_identity(kc):
    pointer = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-active-environment', '-o', 'json'))['data']
    history = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-environment-history', '-o', 'json'))['data']
    rows = json.loads(kc('-n', 'rbd-system', 'get', 'configmaps', '-l', 'rainbond.io/cnb-environment=true', '-o', 'json'))['items']
    snapshots, bootstraps = {}, {}
    for row in rows:
        raw = row.get('data', {}).get('snapshot.json', '').encode()
        require(raw and row.get('immutable') is True, 'actual immutable retained snapshots required')
        digest = hashlib.sha256(raw).hexdigest()
        snapshots[row['metadata']['name']] = digest
        if json.loads(raw).get('bootstrap') is not None:
            bootstraps[row['metadata']['name']] = digest
    require(snapshots and bootstraps and re.fullmatch('[a-f0-9]{64}', pointer.get('snapshot_id', '')),
            'original bootstrap and current environment must both exist')
    return {'pointer': pointer, 'snapshot_hashes': snapshots, 'bootstrap_hashes': bootstraps,
            'history_sha256': hashlib.sha256(json.dumps(history, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


def live_pods(kc, role):
    rows = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', 'name=' + role, '-o', 'json'))['items']
    return [row for row in rows if not row['metadata'].get('deletionTimestamp')]


def restart_preserving_identity(kc, kind, role, expected, architecture):
    before = retained_identity(kc)
    old = {row['metadata']['uid'] for row in live_pods(kc, role)}
    require(old, 'original platform Pod identity required')
    kc('-n', 'rbd-system', 'rollout', 'restart', kind + '/' + role)
    kc('-n', 'rbd-system', 'rollout', 'status', kind + '/' + role, '--timeout=900s')
    rows = live_pods(kc, role)
    new = {row['metadata']['uid'] for row in rows}
    require(new and old.isdisjoint(new), 'platform process was not actually replaced')
    image = expected['platform_images'][role]
    accepted = {value.rsplit('@', 1)[-1] for value in (
        image.get('image', ''), image.get('children', {}).get(architecture, ''), image.get('configs', {}).get(architecture, '')) if value}
    for row in rows:
        states = row.get('status', {}).get('containerStatuses', [])
        matching = [state for state in states if str(state.get('imageID', '')).rsplit('@', 1)[-1].removeprefix('containerd://') in accepted]
        require(matching and all(state.get('ready') is True for state in states), 'replacement Pod does not run the Ready exact candidate')
    require(retained_identity(kc) == before, 'restart replaced active snapshot, original bootstrap or retained history')
    return {'before_pod_uids': sorted(old), 'after_pod_uids': sorted(new), 'retained': before,
            'actual_ready_candidate_verified': True, 'same_image_process_restart_only': True}


def request_identity(value):
    keys = ('event_id', 'build_version', 'service_id')
    require(isinstance(value, dict) and set(value) == set(keys)
            and all(isinstance(value[key], str) and value[key] for key in keys), 'fixed original accepted build identity required')
    return value


def validate_cnb_observation(row, snapshot, identity):
    build = row.get('build_pod')
    require(isinstance(build, dict) and build.get('pod_name') == identity['service_id'] + '-' + identity['build_version']
            and build.get('observed_build_version') == identity['build_version']
            and build.get('observed_service_id') == identity['service_id'], 'actual Pod must belong to the one accepted original build')
    architecture, snapshot_id = snapshot.get('runtime_architecture'), snapshot['id']
    require(architecture in ('amd64', 'arm64'), 'actual native snapshot architecture required')
    mount_path = '/grdata/cnb/releases/' + snapshot_id + '/' + architecture
    host_path = '/opt/rainbond' + mount_path
    mirror = 'file://../../../..' + mount_path
    require(snapshot.get('dependency_mirrors', {}).get(architecture) == mirror
            and row.get('snapshot_id') == snapshot_id and row.get('observed_snapshot_id') == snapshot_id
            and row.get('requested_snapshot_id') == snapshot_id and build.get('observed_snapshot_id') == snapshot_id
            and row.get('observed_dependency_mirror') == mirror and build.get('observed_dependency_mirror') == mirror,
            'actual observed snapshot and SDK mirror must match the accepted environment')
    mount = row.get('observed_dependency_mount')
    wanted = {'mount_path': mount_path, 'host_path': host_path, 'read_only': True, 'architecture': architecture}
    require(isinstance(mount, dict) and mount == wanted and build.get('observed_dependency_mount') == wanted,
            'observed SDK dependency mount differs from the frozen native namespace')
    mounts = build.get('dependency_mounts')
    require(isinstance(mounts, list) and len(mounts) == 1 and isinstance(mounts[0], dict)
            and mounts[0].get('mount_path') == mount_path and mounts[0].get('host_path') == host_path
            and mounts[0].get('read_only') is True and not mounts[0].get('sub_path'),
            'actual Pod may only mount the matching SDK namespace readonly')
    run = snapshot.get('accepted_images', {}).get('run')
    require(isinstance(run, dict) and isinstance(build.get('run_image'), str)
            and build['run_image'].rsplit('@', 1)[-1] == run['reference'].rsplit('@', 1)[-1]
            and build.get('skip_restore') is True, 'actual lifecycle Run image and cold-cache selection must match the frozen environment')


def validate_result(value, snapshots, observations):
    require(value.get('schema_version') == 1 and value.get('kind') == 'rainbond-frozen-build-execution'
            and value.get('complete') is True and value.get('test_only') is False,
            'actual complete frozen build result required')
    validate_buildkit_observations(observations.get('global_buildkit'))
    cases = value.get('cases', {})
    require(set(cases) == {'in_flight', 'source_fetch', 'queued', 'new_request'}
            and isinstance(cases['source_fetch'], list) and cases['source_fetch'], 'all real accepted-work phases required')
    require(all(type(observations.get(key)) is int and observations[key] > 0 for key in
                ('queue_before_switch', 'queue_during_pause', 'queue_after_consumer_restart'))
            and observations.get('all_consumers_acknowledged') is True and observations.get('maintenance_restored') is True
            and observations.get('source_fetch_gates_verified') is True and observations.get('in_flight_gate_verified') is True,
            'live gates, non-destructive positive queue and restored pause evidence required')
    require(all(isinstance(observations.get(key), dict) and observations[key].get('actual_ready_candidate_verified') is True for key in
                ('api_restart_with_accepted_work', 'chaos_restart_with_queued_work')),
            'actual API and consumer recovery with retained work required')
    accepted = observations.get('accepted_requests')
    require(isinstance(accepted, dict) and set(accepted) == {'in_flight', 'source_fetch', 'queued'}
            and isinstance(accepted['source_fetch'], list) and len(accepted['source_fetch']) == len(cases['source_fetch']),
            'all original pre-switch accepted request identities required')
    rows = [('a', cases['in_flight'], accepted['in_flight']),
            *[('a', row, identity) for row, identity in zip(cases['source_fetch'], accepted['source_fetch'])],
            ('a', cases['queued'], accepted['queued']), ('b', cases['new_request'], observations.get('new_request_identity'))]
    require(type(observations.get('configured_source_capacity')) is int
            and 2 <= observations['configured_source_capacity'] <= 16
            and len(cases['source_fetch']) == observations['configured_source_capacity'] - 1
            and cases['in_flight'].get('build_pod', {}).get('pod_uid') == observations.get('in_flight_build_pod_uid')
            and observations.get('in_flight_build_pod_uid'), 'all actual slots and the pre-switch in-flight Pod must be accounted for')
    seen = set()
    for label, row, identity in rows:
        request_identity(identity)
        require(row.get('request_identity') == identity and all(row.get(key) == identity[key] for key in identity),
                'a later successful event or build version cannot replace the accepted original request')
        validate_cnb_observation(row, snapshots[label], identity)
        require(row.get('actual_build_status') == 'success' and row.get('snapshot_id') == snapshots[label]['id']
                and all(row.get(flag) is True for flag in ('dependency_marker_verified', 'runtime_version_verified',
                                                          'builder_run_verified', 'new_pod_pull_verified'))
                and all(isinstance(row.get(key), str) and row[key] for key in ('event_id', 'service_id', 'pod_uid', 'imageID')),
                'actual successful build, exact frozen runtime and HTTP required')
        builder = row.get('build_pod', {})
        wanted = snapshots[label]['accepted_images']['builder']
        require(builder.get('image', '').rsplit('@', 1)[-1] == wanted['reference'].rsplit('@', 1)[-1]
                and any(str(builder.get('imageID', '')).endswith(digest) for digest in wanted['digests']),
                'actual build Pod imageID differs from frozen environment')
        require(row['event_id'] not in seen, 'distinct accepted build events required')
        seen.add(row['event_id'])
    require(value.get('retry_kind') == 'accepted-request-maintenance-requeue'
            and value.get('new_build_post_count') == len(rows), 'no manually republished queued request is allowed')
    return True


def run_freeze(context):
    """Run after imported A/B and business preparation, before private cleanup/recovery."""
    import business_scenarios as business
    env = dict(os.environ) if context.get('environment') is None else context['environment']
    business.official_host(env)
    require(platform.system() == 'Linux' and {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine()) == context['architecture'],
            'matching native Linux freeze runner required')
    kc, materials, host = context['kc'], context['materials'], context['host']
    output = business.checked_location(context['output'], env['RUNNER_TEMP'])
    require(not output.exists(), 'new freeze evidence directory required')
    output.mkdir(mode=0o700)
    result = {'schema_version': 1, 'kind': 'rainbond-frozen-build-execution', 'complete': False, 'test_only': False,
              'frozen_requests_preserved': False, 'environment_switch_verified': False,
              'failed_build_retry_supported': False, 'retry_kind': 'accepted-request-maintenance-requeue',
              'scope': 'CNB accepted source requests; global BuildKit configuration is independent'}
    observations, gates, process, maintenance = {}, [], None, None
    stage = 'immutable-environments'
    prepared = copy.deepcopy(context['business_context'])
    private = Path(prepared['private_root']) / ('freeze-' + str(time.monotonic_ns()))
    private.mkdir(mode=0o700)
    try:
        stage = 'original-global-buildkit-configuration'
        observe_buildkit(business, context, observations, 'before_a')
        snapshots = snapshot_pair(kc, materials)
        for label in ('a', 'b'):
            snapshots[label] = business.snapshot_inventory(snapshots[label], context['architecture'], context['kubeconfig'])
        with context['client_factory']() as client:
            require(host.activate(client, snapshots['a']['id']).get('status') == 'succeeded', 'environment A did not activate')
        stage = 'global-buildkit-after-activate-a'
        observe_buildkit(business, context, observations, 'after_a')
        count = service_metric(kc, 'rbd-chaos', capacity)
        observations['configured_source_capacity'] = count
        require(len(live_pods(kc, 'rbd-chaos')) == 1, 'this bounded saturation scenario requires one actual native consumer Pod')
        language = materials['environment_a']['runtime_probe']['language']
        require(language in LANGUAGES and materials['environment_b']['runtime_probe']['language'] == language,
                'one supported distinguishable A/B probe language required')
        prepared.update(output=str(output), console_url=context['console_url'], node_ip=context['node_ip'],
                        kubeconfig=str(context['kubeconfig']), runtime_snapshot=snapshots['a'],
                        freeze={'control': str(private), 'count': count, 'fixture': LANGUAGES[language],
                                'snapshots': snapshots, 'probes': {key: materials['environment_' + key]['runtime_probe'] for key in ('a', 'b')}})
        config = private / 'playwright.config.mjs'
        config.write_text('export default ' + json.dumps({'testDir': str(ROOT / 'harness'), 'testMatch': 'environment-freeze.mjs',
            'workers': 1, 'retries': 0, 'timeout': 4 * 60 * 60 * 1000,
            'reporter': [[str(Path(prepared['private_root']) / 'reporter.mjs')]],
            'use': {'trace': 'off', 'video': 'off', 'screenshot': 'off'}}) + ';\n')
        context_file = private / 'context.json'
        child_env = business.build_environment(env)
        child_env.update(BUSINESS_CONTEXT=str(context_file), BUSINESS_RUN_MODE='freeze', BUSINESS_REPORT=str(private / 'status.json'))
        with business.business_servers(prepared, context['node_ip']):
            stage = 'prepare-components'
            write(context_file, prepared)
            process = subprocess.Popen(['node', str(ROOT / 'node_modules/@playwright/test/cli.js'), 'test', '--config', str(config)],
                                       env=child_env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ready = phase(private, 'components-ready', process)
            source_rows = ready['sources']
            require(len(source_rows) == count and all(re.fullmatch('[a-z0-9-]{1,49}', row['repository_name']) for row in source_rows),
                    'exact private freeze fixture repository identities required')
            mirror_gate = Path(prepared['git_gate_root']) / ('mirror-' + LANGUAGES[language] + '.json')
            generation = 'freeze-' + str(time.monotonic_ns())
            write(mirror_gate, {'mode': 'hold', 'generation': generation}); gates.append(mirror_gate)
            write(private / 'command.json', {'op': 'submit-inflight'})
            stage = 'observe-inflight-build'
            inflight = phase(private, 'inflight-running', process)
            expected_builder = snapshots['a']['accepted_images']['builder']
            require(inflight.get('actual_builder_run_verified') is True
                    and inflight.get('build_image', '').rsplit('@', 1)[-1] == expected_builder['reference'].rsplit('@', 1)[-1]
                    and any(str(inflight.get('build_imageID', '')).endswith(value) for value in expected_builder['digests']),
                    'actual A build Pod identity required before switching')
            observations['in_flight_build_pod_uid'] = inflight['build_pod_uid']
            mirror_observation = Path(prepared['git_observations_root']) / mirror_gate.name
            def gate_waiting(path):
                if not path.is_file(): return False
                try: value = json.loads(path.read_bytes())
                except json.JSONDecodeError: return False
                return value.get('generation') == generation and value.get('waiting') is True
            wait(lambda: gate_waiting(mirror_observation), process=process)
            observations['in_flight_gate_verified'] = True
            for row in source_rows[1:]:
                gate = Path(prepared['git_gate_root']) / (row['repository_name'] + '.json')
                write(gate, {'mode': 'hold', 'generation': generation}); gates.append(gate)
            write(private / 'command.json', {'op': 'submit-rest'})
            stage = 'observe-source-fetch-and-queue'
            submitted = phase(private, 'requests-submitted', process)
            accepted = submitted.get('request_identities')
            require(isinstance(accepted, dict) and set(accepted) == {'in_flight', 'source_fetch', 'queued'}
                    and isinstance(accepted['source_fetch'], list) and len(accepted['source_fetch']) == count - 1,
                    'fixed original request identities must be observed before switching')
            for identity in (accepted['in_flight'], *accepted['source_fetch'], accepted['queued']):
                request_identity(identity)
            observations['accepted_requests'] = accepted
            wait(lambda: all(gate_waiting(Path(prepared['git_observations_root']) / (row['repository_name'] + '.json')) for row in source_rows[1:]), process=process)
            observations['source_fetch_gates_verified'] = True
            observations['queue_before_switch'] = wait(lambda: queue_if_positive(kc), process=process)
            stage = 'restart-api-with-accepted-a-work'
            observations['api_restart_with_accepted_work'] = restart_preserving_identity(
                kc, 'deployment', 'rbd-api', context['expected'], context['architecture'])
            stage = 'global-buildkit-after-api-restart'
            observe_buildkit(business, context, observations, 'after_api_restart')
            maintenance = Maintenance(kc, 'freeze-' + env['GITHUB_RUN_ID'] + '-' + env['GITHUB_RUN_ATTEMPT'], private)
            maintenance.pause()
            stage = 'activate-b-while-a-work-held'
            with context['client_factory']() as client:
                require(host.activate(client, snapshots['b']['id']).get('status') == 'succeeded', 'environment B activation rejected while accepted A builds were held')
            stage = 'global-buildkit-after-activate-b'
            observe_buildkit(business, context, observations, 'after_b')
            pointer = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-active-environment', '-o', 'json'))
            require(pointer['data']['snapshot_id'] == snapshots['b']['id'], 'environment B did not persist')
            observations['switch_completed_at_ms'] = int(time.time() * 1000)
            stage = 'finish-accepted-a-builds'
            mirror_gate.unlink()
            # Every held Git request must be released after the switch without
            # waiting for other full builds to finish: their real clone timeout
            # is bounded. The observed product concurrency limit remains intact.
            for row in source_rows[1:]:
                (Path(prepared['git_gate_root']) / (row['repository_name'] + '.json')).unlink()
            write(private / 'command.json', {'op': 'drain-inflight'})
            phase(private, 'inflight-complete', process)
            for index, row in enumerate(source_rows[1:], 1):
                write(private / 'command.json', {'op': 'drain-source-' + str(index)})
                phase(private, 'source-complete-' + str(index), process)
            wait(lambda: consumers_paused(kc, maintenance.operation), process=process)
            observations['all_consumers_acknowledged'] = True
            observations['queue_during_pause'] = wait(lambda: queue_if_positive(kc), process=process)
            stage = 'restart-consumer-with-queued-a-work'
            observations['chaos_restart_with_queued_work'] = restart_preserving_identity(
                kc, 'daemonset', 'rbd-chaos', context['expected'], context['architecture'])
            stage = 'global-buildkit-after-consumer-restart'
            observe_buildkit(business, context, observations, 'after_chaos_restart')
            wait(lambda: consumers_paused(kc, maintenance.operation), process=process)
            observations['queue_after_consumer_restart'] = wait(lambda: queue_if_positive(kc), process=process)
            maintenance.resume()
            observations['maintenance_restored'] = True
            write(private / 'command.json', {'op': 'drain-queued'})
            stage = 'finish-original-requeued-a-request'
            phase(private, 'queued-complete', process)
            write(private / 'command.json', {'op': 'new-request'})
            stage = 'build-new-b-request'
            new_request = phase(private, 'new-request-submitted', process)
            observations['new_request_identity'] = request_identity(new_request.get('request_identity'))
            write(private / 'command.json', {'op': 'finish-new-request'})
            phase(private, 'complete', process)
            require(process.wait(timeout=30) == 0, 'actual freeze build scenario failed')
            stage = 'final-global-buildkit-configuration'
            observe_buildkit(business, context, observations, 'finished')
            result = json.loads((output / 'freeze-builds.json').read_bytes())
            validate_result(result, snapshots, observations)
            result.update(frozen_requests_preserved=True, environment_switch_verified=True, observations=observations)
    except Exception:
        result.update(complete=False, frozen_requests_preserved=False, environment_switch_verified=False,
                      blocked_stage=stage, observations=observations,
                      error='actual frozen build scenario incomplete; raw responses and credentials withheld')
    finally:
        for gate in gates:
            if gate.is_file() and not gate.is_symlink(): gate.unlink()
        if maintenance is not None and maintenance.attempted and not maintenance.restored:
            try: maintenance.resume()
            except Exception: result.update(complete=False, frozen_requests_preserved=False, environment_switch_verified=False,
                                            maintenance_cleanup_failed=True)
        if process is not None and process.poll() is None:
            process.terminate()
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=10)
        write(output / 'frozen-requests.json', result)
    return result


def queue_if_positive(kc):
    try: return service_metric(kc, 'rbd-mq', positive_queue)
    except ValueError: return None


def consumers_paused(kc, operation):
    pods = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', 'name=rbd-chaos', '-o', 'json'))['items']
    current = {row['metadata']['uid'] for row in pods if not row['metadata'].get('deletionTimestamp') and row['status'].get('phase') == 'Running'}
    require(current, 'no actual live build consumer remains')
    records = json.loads(kc('-n', 'rbd-system', 'get', 'configmaps', '-l', 'rainbond.io/build-consumer=true', '-o', 'json'))['items']
    acknowledged = {row.get('data', {}).get('pod_uid') for row in records if row.get('data', {}).get('paused') == 'true'
                    and row['data'].get('operation_id') == operation}
    return current <= acknowledged

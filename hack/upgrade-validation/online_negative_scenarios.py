"""Observe two non-mutating online-upgrade failures in the owned current instance.

An empty upgrade map is rejected before Kubernetes client access in the fixed
Core controller. This is not a PATCH/RBAC denial test. The other observation
queries a real, different official-6.12 target without submitting an upgrade.
"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

import business_scenarios as business
import disconnected_runtime as runtime
import isolated_container
import mq_retention
import retained_live

BASELINE = 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
MAX_JSON = 4*1024**2
REQUIRED_CASES = ('counterfactual_target_not_completed', 'rejected_upgrade_preserves_state')
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
BINDINGS = ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
            'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256')


def require(value, reason='online upgrade observation rejected; private details withheld'):
    if not value:
        raise ValueError(reason)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def document(raw):
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_JSON)
    def pairs(rows):
        result = {}
        for key, value in rows:
            require(key not in result); result[key] = value
        return result
    def invalid_constant(_value):
        raise ValueError('non-finite online response rejected')
    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    require(isinstance(value, dict))
    return value


def assert_current_host(context):
    env, expected, architecture = context['environment'], context['expected'], context['architecture']
    runtime.host_identity(env, architecture)
    runtime.assert_inner_namespace()
    require(env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and env.get('GITHUB_SHA') == expected['source_commits']['rainbond']
            and env.get('GITHUB_WORKFLOW_SHA') == env.get('GITHUB_SHA'))
    isolated_container.validate_ownership(context['ownership'], env, isolated_container.namespaces(), socket.gethostname())
    actual = business.command(['git', '-C', runtime.ROOT, 'rev-parse', 'HEAD'])
    require(actual == expected['source_commits']['rainbond'])


def current_origin(client):
    parsed = urllib.parse.urlsplit(client.base)
    try:
        local = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname == 'localhost'
    require(parsed.scheme in ('http', 'https') and local and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment and parsed.path.rstrip('/') == '/v2/cluster/offline'
            and isinstance(client.authorization, str) and 0 < len(client.authorization) <= 8192
            and not any(value in client.authorization for value in ('\r', '\n')) and callable(client.opener),
            'only this owned loopback Region client is allowed')
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, '/v2/cluster', '', ''))


def request(client, method, *, targets=None):
    origin = current_origin(client)
    require(method in ('GET', 'POST') and (isinstance(targets, dict) and set(targets) == {'rbd-worker'} if method == 'GET' else targets is None))
    suffix = '/rbd-upgrade/status?'+urllib.parse.urlencode({'targets': canonical(targets).decode()}) if method == 'GET' else '/rbd-upgrade'
    payload = None if method == 'GET' else b'{}'
    query = urllib.request.Request(origin+suffix, data=payload, method=method,
        headers={'Authorization': client.authorization, 'Accept': 'application/json', 'Content-Type': 'application/json'})
    try:
        with client.opener(query, timeout=30) as response:
            status = response.status; raw = response.read(MAX_JSON+1)
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            raw = error.read(MAX_JSON+1)
        finally:
            error.close()
    except (OSError, urllib.error.URLError):
        raise ValueError('owned online API transport failed; no rejection proven') from None
    require(type(status) is int and status in (200, 400), 'unexpected online API HTTP status; no required observation proven')
    return status, document(raw), {'http_status': status, 'response_sha256': digest(raw), 'response_size': len(raw)}


def counterfactual_target(context):
    path = runtime.independent_file(runtime.ROOT/'hack/offline-acceptance-assets/baseline-6.12.json')
    raw = path.read_bytes(); require(0 < len(raw) <= MAX_JSON)
    tracked = business.command(['git', '-C', runtime.ROOT, 'show', context['expected']['source_commits']['rainbond']+
                                ':hack/offline-acceptance-assets/baseline-6.12.json'], binary=True)
    reference = context['assets']['original_inputs']['baseline_lock_ref']
    require(raw == tracked and reference.get('sha256') == digest(raw) and reference.get('size') == len(raw),
            'original reviewed baseline lock byte binding differs')
    baseline = document(raw)
    require(baseline.get('complete') is True and baseline.get('core_commit') == BASELINE
            and baseline.get('release') == 'v6.12.0-release' and baseline.get('native_image_provenance_verified') is True)
    arch = context['architecture']
    matches = [(name, value) for name, value in baseline['architectures'][arch]['platform_archive']['images'].items()
               if name.endswith('/rbd-worker:v6.12.0-release')]
    require(len(matches) == 1)
    name, value = matches[0]
    require(value.get('architecture') == arch and value.get('os') == 'linux'
            and all(isinstance(value.get(key), str) and DIGEST.fullmatch(value[key])
                    for key in ('index_digest', 'manifest_digest', 'config_digest')))
    current = context['expected']['platform_images']['rbd-worker']
    require(value['index_digest'] != current['image'].rsplit('@', 1)[-1]
            and value['manifest_digest'] != current['children'][arch].rsplit('@', 1)[-1]
            and value['config_digest'] != current['configs'][arch], 'counterfactual target must be a genuinely different native image')
    return name+'@'+value['index_digest'], {'baseline_lock_sha256': digest(raw), 'baseline_core_sha': BASELINE,
        'native_manifest_digest': value['manifest_digest'], 'config_digest': value['config_digest']}


def process_pods(pods, image):
    result = []
    for pod in pods:
        containers = [row for row in pod['spec']['containers'] if row.get('image') == image]
        require(len(containers) == 1)
        status = next(row for row in pod['status']['containerStatuses'] if row['name'] == containers[0]['name'])
        require(type(status.get('restartCount')) is int and status['restartCount'] >= 0 and status.get('ready') is True)
        result.append({'uid': pod['metadata']['uid'], 'name': pod['metadata']['name'],
            'container_name': containers[0]['name'], 'image': image, 'image_id': status['imageID'],
            'container_id': status['containerID'], 'running_started_at': status['state']['running']['startedAt'],
            'restart_count': status['restartCount'], 'ready': status['ready']})
    require(result and len({row['uid'] for row in result}) == len(result))
    return sorted(result, key=lambda row: row['uid'])


def fingerprint(context):
    live = retained_live.capture_retained_live(context['kc'], context['expected'], context['architecture'])
    require(live['cluster_uid'] == context['cluster_uid'] and live['rbd_system_uid'] == context['rbd_system_uid'])
    result = {'cluster_uid': live['cluster_uid'], 'rbd_system_uid': live['rbd_system_uid'], 'components': {}}
    for key in sorted(live['components']):
        cr, workload = live['components'][key], live['component_workloads'][key]
        pods = process_pods(live['component_pods'][key], cr['spec']['image'])
        result['components'][key] = {'cr_uid': cr['metadata']['uid'], 'generation': cr['metadata']['generation'],
            'spec_sha256': digest(canonical(cr['spec'])), 'image': cr['spec']['image'],
            'workload_uid': workload['metadata']['uid'], 'workload_generation': workload['metadata']['generation'],
            'observed_generation': workload['status']['observedGeneration'],
            'template_sha256': digest(canonical(workload['spec']['template'])), 'pods': pods}
    operator = live['operator_deployment']
    main = [row for row in operator['spec']['template']['spec']['containers'] if row['name'] == operator['metadata']['name']]
    require(len(main) == 1)
    result['operator'] = {'uid': operator['metadata']['uid'], 'generation': operator['metadata']['generation'],
        'spec_sha256': digest(canonical(operator['spec'])), 'pods': process_pods(live['operator_pods'], main[0]['image'])}
    result['mq'] = mq_retention.capture(context['kc'], 'current-online-negative-observations')
    result['mq_service'] = {'uid': live['mq_service']['metadata']['uid'], 'spec_sha256': digest(canonical(live['mq_service']['spec']))}
    return result


def status_row(value, target):
    rows = value.get('list')
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict))
    row = rows[0]
    require(row.get('name') == 'rbd-worker' and row.get('target_image') == target
            and type(row.get('progress')) is int and isinstance(row.get('pod_images'), list)
            and type(row.get('generation')) is int and row['generation'] > 0
            and type(row.get('observed_generation')) is int and row['observed_generation'] >= 0)
    return row


def prove_current(row, worker):
    require(row.get('status') == 'Completed' and row['progress'] == 100
            and row.get('generation') == worker['workload_generation']
            and row.get('observed_generation') == worker['observed_generation'])
    projected = [{'pod_name': pod['name'], 'container_name': pod['container_name'], 'image': pod['image'],
                  'image_id': pod['image_id'], 'ready': True} for pod in worker['pods']]
    actual = [{key: item.get(key) for key in ('pod_name', 'container_name', 'image', 'image_id', 'ready')}
              for item in row['pod_images'] if isinstance(item, dict)]
    require(len(actual) == len(row['pod_images']) and all(item['ready'] is True for item in actual)
            and sorted(actual, key=lambda item: item['pod_name'])
            == sorted(projected, key=lambda item: item['pod_name']))


def run(context):
    """Run only against the already verified owned inner instance; never patch Kubernetes."""
    result = {'schema_version': 1, 'kind': 'rainbond-online-upgrade-negative-cases', 'ready': False,
              'online_negative_cases_passed': False, 'required_cases': dict.fromkeys(REQUIRED_CASES, False),
              'coverage_layers': {'patch_forbidden': {'layer': 'unit', 'native_executed': False},
                                  'ui_transport_502': {'layer': 'browser', 'native_executed': False}}, 'evidence_paths': []}
    output = None; stage = 'owned-instance'
    try:
        assert_current_host(context)
        require(callable(context.get('kc')) and context['architecture'] in ('amd64', 'arm64'))
        require(all(key in context['expected'] for key in BINDINGS), 'original full candidate binding required')
        require(isinstance(context.get('assets'), dict) and context['assets'].get('complete') is True
                and context['assets'].get('closure_only') is True and context['assets'].get('platform_deployed') is False,
                'verified acceptance input closure required')
        require(all(isinstance(context.get(key), str) and context[key] for key in ('cluster_uid', 'rbd_system_uid'))
                and context['cluster_uid'] != context['rbd_system_uid'])
        current_origin(context['client'])
        root = Path(context['environment']['RUNNER_TEMP']).absolute(); directory = Path(context['output']).absolute()
        require(root.is_dir() and root in directory.parents and not directory.exists()
                and '..' not in directory.parts and not any(path.is_symlink() for path in (directory, *directory.parents)))
        directory.mkdir(mode=0o700); output = directory
        result.update({key: context['expected'][key] for key in BINDINGS})
        result.update(architecture=context['architecture'], cluster_uid=context['cluster_uid'], rbd_system_uid=context['rbd_system_uid'])
        stage = 'baseline-counterfactual'
        target, source = counterfactual_target(context)
        before = fingerprint(context)
        worker = before['components']['rbd_worker']
        require(worker['image'] != target)
        stage = 'healthy-current-target'
        status, data, healthy = request(context['client'], 'GET', targets={'rbd-worker': worker['image']})
        require(status == 200); prove_current(status_row(data, worker['image']), worker)
        require(fingerprint(context) == before, 'healthy target observation changed the original instance')
        stage = 'counterfactual-target'
        status, data, pending = request(context['client'], 'GET', targets={'rbd-worker': target})
        require(status == 200)
        row = status_row(data, target)
        require(row.get('status') == 'Failed' and row['progress'] == 0
                and row['generation'] == worker['workload_generation']
                and row['observed_generation'] == worker['observed_generation']
                and row.get('message') == 'Component desired image does not match the requested upgrade target',
                'old healthy Pods were not rejected for the counterfactual target')
        require(fingerprint(context) == before, 'counterfactual GET changed the original instance')
        result['required_cases'][REQUIRED_CASES[0]] = True
        result['counterfactual_observation'] = {**source, 'target_image': target, 'current_image': worker['image'],
                                              'current_http': healthy, 'counterfactual_http': pending,
                                              'observed_status': row['status'], 'old_healthy_fingerprint_preserved': True}
        stage = 'input-rejection'
        status, data, rejection = request(context['client'], 'POST')
        require(status == 400 and data.get('msg') == 'invalid upgrade targets', 'the fixed empty upgrade request was not rejected')
        require(fingerprint(context) == before, 'rejected upgrade changed CRs or Pod processes')
        result['required_cases'][REQUIRED_CASES[1]] = True
        result['input_rejection'] = {**rejection, 'request_body_sha256': digest(b'{}'), 'validation_before_kubernetes_mutation': True}
        result['original_fingerprint'] = before
        result['online_negative_cases_passed'] = all(result['required_cases'].values())
        result['ready'] = result['online_negative_cases_passed']
    except Exception:
        result.update(blocked_stage=stage, blocked_reason='online upgrade evidence incomplete; connection and private details withheld')
    finally:
        if output is not None:
            path = output/'online-negative-result.json'
            raw = (json.dumps(result, sort_keys=True, indent=2, allow_nan=False)+'\n').encode()
            require(len(raw) <= MAX_JSON)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'wb') as stream: stream.write(raw)
            result['evidence_paths'].append(str(path))
    return result

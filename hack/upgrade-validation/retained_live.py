"""Read actual retained-MQ resources for private two-phase capability derivation.

The returned objects can contain private configuration. Callers must keep this
value in memory or their owned private directory and publish only safe hashes.
This module issues GETs only and never supplies an acceptance-ready assertion.
"""
import copy
import json
import re
import time

import mq_retention

NAMESPACE = 'rbd-system'
MAX_JSON = 16 * 1024**2
MAX_OBJECTS = 4096
OPERATOR_WAIT_SECONDS = 900
POLL_SECONDS = 2
OBSERVATION_STAGES = ('before-phase1', 'after-phase1', 'before-phase2', 'after-phase2')
ROLE_MAPPING = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker',
                'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond'}


class OperatorTransitionPending(ValueError):
    """Only operator rollout can retry; the attached observation stays private."""
    def __init__(self, live):
        super().__init__('actual operator transition is still pending; private observation withheld')
        self.private_live = live


class ReadinessTransitionPending(ValueError):
    """Only readiness of source-approved role resources is still incomplete."""
    def __init__(self, live):
        super().__init__('approved component readiness is still pending; private observation withheld')
        self.private_live = live


def _require(value):
    if not value:
        raise ValueError('actual retained resources do not satisfy the private observation boundary')


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 4096 and value.strip() == value \
        and not any(ord(character) < 32 for character in value)


def _pairs(items):
    result = {}
    for key, value in items:
        _require(key not in result)
        result[key] = value
    return result


def _read(kc, kind, name=None):
    args = ('get', kind, *((name,) if name else ()), '-o', 'json')
    raw = kc(*args) if kind == 'namespace' else kc('-n', NAMESPACE, *args)
    _require(isinstance(raw, (bytes, str)) and 0 < len(raw) <= MAX_JSON)
    value = json.loads(raw, object_pairs_hook=_pairs)
    _require(isinstance(value, dict))
    return value


def _metadata(value, *, name=None, namespace=True):
    _require(isinstance(value, dict) and isinstance(value.get('metadata'), dict))
    result = value['metadata']
    _require(_text(result.get('name')) and _text(result.get('uid')) and not result.get('deletionTimestamp'))
    _require(name is None or result['name'] == name)
    _require(not namespace or result.get('namespace') == NAMESPACE)
    return result


def _items(document):
    values = document.get('items')
    _require(isinstance(values, list) and len(values) <= MAX_OBJECTS)
    _require(all(isinstance(row, dict) and isinstance(row.get('metadata'), dict)
                 and _text(row['metadata'].get('uid')) for row in values))
    _require(len({row['metadata']['uid'] for row in values}) == len(values))
    return values


def _controller(value, kind, uids):
    references = value.get('metadata', {}).get('ownerReferences', [])
    _require(isinstance(references, list))
    owners = [row for row in references if isinstance(row, dict) and row.get('controller') is True]
    _require(len(owners) <= 1)
    return bool(owners and owners[0].get('kind') == kind and owners[0].get('uid') in uids)


def _desired(workload):
    metadata = _metadata(workload)
    spec, status = workload.get('spec', {}), workload.get('status', {})
    generation = metadata.get('generation')
    _require(type(generation) is int and generation > 0 and type(status.get('observedGeneration')) is int
             and status['observedGeneration'] >= generation)
    if workload.get('kind') == 'Deployment':
        desired = spec.get('replicas')
        keys = ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')
    else:
        _require(workload.get('kind') == 'DaemonSet')
        desired = status.get('desiredNumberScheduled')
        keys = ('currentNumberScheduled', 'updatedNumberScheduled', 'numberReady', 'numberAvailable')
    _require(type(desired) is int and desired > 0 and all(type(status.get(key)) is int and status[key] == desired for key in keys)
             and status.get('unavailableReplicas', 0) == 0 and status.get('numberUnavailable', 0) == 0)
    return desired


def _digest(value):
    return re.search(r'sha256:[a-f0-9]{64}$', value).group() if isinstance(value, str) and re.search(r'sha256:[a-f0-9]{64}$', value) else None


def _running_container(pod, image, *, accepted=None):
    containers = pod.get('spec', {}).get('containers')
    _require(isinstance(containers, list) and containers)
    matches = [row for row in containers if isinstance(row, dict) and row.get('image') == image]
    _require(len(matches) == 1 and _text(matches[0].get('name')))
    states = [row for row in pod.get('status', {}).get('containerStatuses', [])
              if isinstance(row, dict) and row.get('name') == matches[0]['name']]
    _require(len(states) == 1)
    state = states[0]
    _require(state.get('ready') is True and isinstance(state.get('state', {}).get('running'), dict)
             and _text(state['state']['running'].get('startedAt')) and _text(state.get('containerID'))
             and _digest(state.get('imageID')) and (accepted is None or _digest(state['imageID']) in accepted))


def _owned_pods(workload, replicasets, candidates, image, *, accepted=None, no_terminating=False):
    desired = _desired(workload)
    uid = workload['metadata']['uid']
    selector = workload['spec'].get('selector', {})
    labels = selector.get('matchLabels')
    _require(isinstance(labels, dict) and labels and not selector.get('matchExpressions'))
    if workload['kind'] == 'Deployment':
        owners = set()
        for row in replicasets:
            if _controller(row, 'Deployment', {uid}):
                _require(row['metadata'].get('namespace') == NAMESPACE)
                owners.add(row['metadata']['uid'])
        _require(owners)
        owner_kind = 'ReplicaSet'
    else:
        owners, owner_kind = {uid}, 'DaemonSet'
    result = []
    for pod in candidates:
        if not _controller(pod, owner_kind, owners):
            continue
        if pod['metadata'].get('deletionTimestamp'):
            _require(not no_terminating)
            continue
        _metadata(pod)
        _require(all(pod['metadata'].get('labels', {}).get(key) == value for key, value in labels.items())
                 and pod.get('status', {}).get('phase') == 'Running' and _text(pod.get('spec', {}).get('nodeName')))
        _running_container(pod, image, accepted=accepted)
        result.append(pod)
    _require(len(result) == desired)
    return sorted(result, key=lambda row: row['metadata']['uid'])


def _template_image(workload, image):
    containers = workload.get('spec', {}).get('template', {}).get('spec', {}).get('containers')
    _require(isinstance(containers, list) and len([row for row in containers if isinstance(row, dict) and row.get('image') == image]) == 1)


def _native_profile(expected, role, architecture):
    row = expected['platform_images'][role]
    reference = row['image']
    _require(isinstance(reference, str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', reference))
    native = _digest(row['children'][architecture])
    config = row['configs'][architecture]
    _require(native and isinstance(config, str) and re.fullmatch(r'sha256:[a-f0-9]{64}', config) and native != config)
    aliases = [item['reference'] for item in expected.get('registry_refs', []) if isinstance(item, dict)
               and item.get('role') == role and item.get('alias_of') == reference]
    _require(all(isinstance(alias, str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', alias) for alias in aliases))
    return {'reference': reference, 'native_manifest_digest': native, 'config_digest': config,
            'approved_references': sorted({reference, *aliases})}


def _approved_role_transition(cr, workload, replicasets, candidates, profile, initial, key):
    """Inspect every existing role container before permitting readiness to wait."""
    old_cr, old_workload = initial['components'][key], initial['component_workloads'][key]
    _require(cr['metadata']['uid'] == old_cr['metadata']['uid']
             and workload['metadata']['uid'] == old_workload['metadata']['uid'])
    original_image = old_cr['spec']['image']
    originals = [row for row in initial['component_pods'][key][0]['spec']['containers'] if row.get('image') == original_image]
    _require(len(originals) == 1 and _text(originals[0].get('name')))
    name = originals[0]['name']
    approved = {original_image, *profile['approved_references']}
    _require(cr.get('spec', {}).get('image') in approved)
    template_containers = workload.get('spec', {}).get('template', {}).get('spec', {}).get('containers')
    _require(isinstance(template_containers, list) and template_containers
             and all(isinstance(row, dict) and _text(row.get('name')) and _text(row.get('image')) for row in template_containers)
             and len({row['name'] for row in template_containers}) == len(template_containers))
    main = [row for row in template_containers if isinstance(row, dict) and row.get('name') == name]
    _require(len(main) == 1 and main[0].get('image') in approved)
    selector = workload['spec'].get('selector', {})
    labels = selector.get('matchLabels')
    _require(isinstance(labels, dict) and labels and not selector.get('matchExpressions'))
    kind, uid = workload.get('kind'), workload['metadata']['uid']
    _require(kind == old_workload.get('kind') and kind in ('Deployment', 'DaemonSet'))
    generation = workload['metadata'].get('generation')
    status = workload.get('status', {})
    _require(type(generation) is int and generation > 0 and isinstance(status, dict))
    observed = status.get('observedGeneration', 0)
    _require(type(observed) is int and observed >= 0)
    if kind == 'Deployment':
        desired = workload['spec'].get('replicas')
        _require(type(desired) is int and desired > 0)
        fields = ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')
        owners = {row['metadata']['uid'] for row in replicasets if _controller(row, 'Deployment', {uid})}
        _require(all(row['metadata'].get('namespace') == NAMESPACE for row in replicasets if row['metadata']['uid'] in owners))
        owner_kind = 'ReplicaSet'
    else:
        desired = status.get('desiredNumberScheduled', 0)
        _require(type(desired) is int and desired >= 0)
        fields = ('currentNumberScheduled', 'updatedNumberScheduled', 'numberReady', 'numberAvailable')
        owners, owner_kind = {uid}, 'DaemonSet'
    for field in (*fields, 'unavailableReplicas', 'numberUnavailable'):
        _require(type(status.get(field, 0)) is int and status.get(field, 0) >= 0)
    ready = desired > 0 and observed >= generation and all(status.get(field, 0) == desired for field in fields) \
        and status.get('unavailableReplicas', 0) == status.get('numberUnavailable', 0) == 0 \
        and main[0]['image'] == cr['spec']['image']
    actual = []
    for pod in candidates:
        matches_labels = all(pod['metadata'].get('labels', {}).get(label) == value for label, value in labels.items())
        owned = _controller(pod, owner_kind, owners)
        if not owned:
            _require(not matches_labels)
            continue
        metadata = pod['metadata']
        _require(matches_labels and metadata.get('namespace') == NAMESPACE and _text(metadata.get('name')) and _text(metadata.get('uid')))
        containers = pod.get('spec', {}).get('containers')
        _require(isinstance(containers, list) and containers
                 and all(isinstance(row, dict) and _text(row.get('name')) and _text(row.get('image')) for row in containers)
                 and len({row['name'] for row in containers}) == len(containers))
        mains = [row for row in containers if isinstance(row, dict) and row.get('name') == name]
        _require(len(mains) == 1 and mains[0].get('image') in approved)
        pod_status = pod.get('status', {})
        _require(isinstance(pod_status, dict) and pod_status.get('phase', 'Pending') in ('Pending', 'Running'))
        states = pod_status.get('containerStatuses', [])
        _require(isinstance(states, list) and all(isinstance(row, dict) and _text(row.get('name')) for row in states)
                 and len({row['name'] for row in states}) == len(states))
        states = [row for row in states if isinstance(row, dict) and row.get('name') == name]
        _require(len(states) <= 1)
        if states:
            state = states[0]
            _require(type(state.get('ready', False)) is bool and isinstance(state.get('state', {}), dict))
            _require(all(isinstance(state[field], str) for field in ('imageID', 'containerID') if field in state))
            if state.get('imageID'):
                _require(_digest(state['imageID']) in (profile['native_manifest_digest'], profile['config_digest']))
            if state.get('state', {}).get('running') is not None:
                _require(isinstance(state['state']['running'], dict) and _text(state['state']['running'].get('startedAt'))
                         and _text(state.get('containerID')) and _digest(state.get('imageID')))
            _require(not state.get('ready', False) or isinstance(state.get('state', {}).get('running'), dict))
        if metadata.get('deletionTimestamp'):
            continue
        actual.append(pod)
        running = states and states[0].get('ready') is True and isinstance(states[0].get('state', {}).get('running'), dict)
        if running:
            _require(_text(pod.get('spec', {}).get('nodeName')))
        ready = ready and bool(running) and mains[0]['image'] == cr['spec']['image'] and pod_status.get('phase') == 'Running'
    return sorted(actual, key=lambda row: row['metadata']['uid']), ready and len(actual) == desired


def capture_retained_live(kc, expected, architecture):
    """Return actual raw resources privately; never print, write or mutate them."""
    try:
        return _capture(kc, expected, architecture)
    except OperatorTransitionPending:
        raise
    except Exception:
        raise ValueError('private retained resource observation failed; raw configuration withheld') from None


def _capture(kc, expected, architecture, *, transition_initial=None):
    _require(callable(kc) and architecture in ('amd64', 'arm64'))
    cluster = _metadata(_read(kc, 'namespace', 'kube-system'), name='kube-system', namespace=False)['uid']
    namespace = _metadata(_read(kc, 'namespace', NAMESPACE), name=NAMESPACE, namespace=False)['uid']
    _require(cluster != namespace)
    if transition_initial is not None:
        _require(cluster == transition_initial['cluster_uid'] and namespace == transition_initial['rbd_system_uid'])
    deployments = _items(_read(kc, 'deployments'))
    sets = _items(_read(kc, 'replicasets'))
    pods = _items(_read(kc, 'pods'))
    deployment_map = {row['metadata']['name']: row for row in deployments}
    _require(len(deployment_map) == len(deployments))
    for row in deployments: _metadata(row)
    mq_component = _read(kc, 'rbdcomponent', 'rbd-mq')
    _metadata(mq_component, name='rbd-mq')
    mq_deployment = _read(kc, 'deployment', 'rbd-mq'); mq_service = _read(kc, 'service', 'rbd-mq')
    _require(_metadata(mq_deployment, name='rbd-mq')['uid'] == deployment_map['rbd-mq']['metadata']['uid'])
    _metadata(mq_service, name='rbd-mq')
    mq_image = mq_component.get('spec', {}).get('image'); _require(_text(mq_image))
    _template_image(mq_deployment, mq_image)
    mq_pods = _owned_pods(mq_deployment, sets, pods, mq_image)
    operators = [row for row in deployments if row['metadata'].get('labels', {}).get('control-plane') == row['metadata']['name']
                 and row.get('spec', {}).get('selector', {}).get('matchLabels', {}).get('control-plane') == row['metadata']['name']]
    _require(len(operators) == 1)
    operator = _read(kc, 'deployment', operators[0]['metadata']['name'])
    _require(_metadata(operator)['uid'] == operators[0]['metadata']['uid'])
    containers = operator['spec']['template']['spec']['containers']
    main = [row for row in containers if row.get('name') == operator['metadata']['name']]
    _require(len(main) == 1 and _text(main[0].get('image')))
    operator_sets = [row for row in sets if _controller(row, 'Deployment', {operator['metadata']['uid']})]
    _require(operator_sets and all(row['metadata'].get('namespace') == NAMESPACE for row in operator_sets))
    operator_owners = {row['metadata']['uid'] for row in operator_sets}
    observed_operator_pods = [row for row in pods if _controller(row, 'ReplicaSet', operator_owners)]
    _require(all(row['metadata'].get('namespace') == NAMESPACE for row in observed_operator_pods))
    result = {'cluster_uid': cluster, 'rbd_system_uid': namespace, 'release': 'rainbond', 'namespace': NAMESPACE,
              'mq_component': mq_component, 'mq_deployment': mq_deployment, 'mq_service': mq_service, 'mq_pods': mq_pods,
              'operator_deployment': operator, 'operator_pods': observed_operator_pods,
              'operator_replica_sets': operator_sets, 'components': {}, 'component_pods': {}, 'component_workloads': {},
              'native_images': {'operator': _native_profile(expected, 'rainbond-operator', architecture)}}
    readiness_pending = False
    for component, role in ROLE_MAPPING.items():
        cr = _read(kc, 'rbdcomponent', component); _metadata(cr, name=component)
        image = cr.get('spec', {}).get('image'); _require(_text(image))
        workload = _read(kc, 'daemonset' if component == 'rbd-chaos' else 'deployment', component)
        if component != 'rbd-chaos':
            _require(workload['metadata']['uid'] == deployment_map[component]['metadata']['uid'])
        _metadata(workload, name=component)
        native = _native_profile(expected, role, architecture)
        key = component.replace('-', '_')
        if transition_initial is None:
            _template_image(workload, image)
            actual = _owned_pods(workload, sets, pods, image, accepted={native['native_manifest_digest'], native['config_digest']})
        else:
            actual, ready = _approved_role_transition(cr, workload, sets, pods, native, transition_initial, key)
            readiness_pending = readiness_pending or not ready
        result['components'][key], result['component_pods'][key], result['native_images'][key] = cr, actual, native
        result['component_workloads'][key] = workload
    _require(_metadata(_read(kc, 'namespace', 'kube-system'), name='kube-system', namespace=False)['uid'] == cluster
             and _metadata(_read(kc, 'namespace', NAMESPACE), name=NAMESPACE, namespace=False)['uid'] == namespace)
    if readiness_pending:
        raise ReadinessTransitionPending(result) from None
    try:
        result['operator_pods'] = _owned_pods(operator, sets, pods, main[0]['image'], no_terminating=True)
    except ValueError:
        # Candidate role graphs and raw retained resources were already read and
        # verified. This exception alone can be polled by the trusted observer.
        raise OperatorTransitionPending(result) from None
    return result


def _same(left, right):
    return json.dumps(left, sort_keys=True, separators=(',', ':'), allow_nan=False) == \
        json.dumps(right, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _same_retained_resources(before, after):
    _require(all(_same(before.get(key), after.get(key)) for key in ('cluster_uid', 'rbd_system_uid')))
    for key in ('mq_component', 'mq_deployment', 'mq_service'):
        original, observed = before[key], after[key]
        _require(_same(original.get('spec'), observed.get('spec')))
        _require(all(_same(original.get('metadata', {}).get(field), observed.get('metadata', {}).get(field))
                     for field in ('uid', 'generation', 'labels', 'annotations', 'ownerReferences', 'finalizers', 'deletionTimestamp')))


def _operator_ready(live, initial, profile, old_uids):
    deployment = live['operator_deployment']
    _require(deployment['metadata']['uid'] == initial['operator_deployment']['metadata']['uid'])
    containers = deployment['spec']['template']['spec']['containers']
    _require(len(containers) == 1)
    original_containers = initial['operator_deployment']['spec']['template']['spec']['containers']
    _require(len(original_containers) == 1)
    _require(containers[0].get('image') in (original_containers[0]['image'], profile['reference']))
    for pod in live['operator_pods']:
        actual = pod.get('spec', {}).get('containers', [])
        _require(len(actual) == 1 and actual[0].get('image') in (original_containers[0]['image'], profile['reference']))
    status, metadata = deployment['status'], deployment['metadata']
    if containers[0].get('image') != profile['reference'] or len(live['operator_pods']) != 1 \
            or status.get('observedGeneration') != metadata['generation'] \
            or any(type(status.get(key)) is not int or status[key] != 1
                   for key in ('replicas', 'readyReplicas', 'updatedReplicas', 'availableReplicas')):
        return False
    pod = live['operator_pods'][0]
    if pod['metadata'].get('deletionTimestamp') or pod['metadata'].get('uid') in old_uids:
        return False
    if pod['spec']['containers'][0].get('image') != profile['reference']:
        return False
    statuses = [row for row in pod.get('status', {}).get('containerStatuses', [])
                if row.get('name') == pod['spec']['containers'][0].get('name')]
    if len(statuses) != 1 or statuses[0].get('ready') is not True \
            or not isinstance(statuses[0].get('state', {}).get('running'), dict):
        return False
    _running_container(pod, profile['reference'], accepted={profile['native_manifest_digest'], profile['config_digest']})
    return True


def make_retained_observer(kc, expected, architecture, scope, initial_live, original_mq, *, admission=None):
    """Observe actual host stages; only an operator transition may wait and retry."""
    try:
        _require(scope in ('legacy-official612', 'current-candidate') and callable(kc)
                 and (callable(admission) if scope == 'legacy-official612' else admission is None))
        expected, initial, original = copy.deepcopy(expected), copy.deepcopy(initial_live), copy.deepcopy(original_mq)
        profile = _native_profile(expected, 'rainbond-operator', architecture)
        old_uids = {_metadata(pod)['uid'] for pod in initial['operator_pods']}
        _require(old_uids and len(old_uids) == len(initial['operator_pods']))
        mq_retention.validate_snapshot(original)
        _require(original['namespace']['uid'] == initial['rbd_system_uid'])
    except Exception:
        raise ValueError('retained observer setup failed; private configuration withheld') from None
    next_stage = 0
    original_admission = None
    def observe(stage, *, dry_run_release=None):
        nonlocal next_stage, original_admission
        try:
            _require(next_stage < len(OBSERVATION_STAGES) and stage == OBSERVATION_STAGES[next_stage]
                     and dry_run_release is None)
            advanced = stage != 'before-phase1'
            deadline = time.monotonic()+OPERATOR_WAIT_SECONDS
            while True:
                # MQ drift is never retried or hidden behind a rollout timeout.
                current_mq = mq_retention.capture(kc, original['scope']['operation'])
                mq_retention.verify(original, current_mq)
                pending = False
                try:
                    live = _capture(kc, expected, architecture, transition_initial=initial) if advanced else capture_retained_live(kc, expected, architecture)
                except (OperatorTransitionPending, ReadinessTransitionPending) as error:
                    _require(advanced)
                    live, pending = error.private_live, True
                _same_retained_resources(initial, live)
                final_mq = mq_retention.capture(kc, original['scope']['operation'])
                mq_retention.verify(original, final_mq)
                current_admission = None
                if scope == 'legacy-official612':
                    current_admission = admission()
                    _require(isinstance(current_admission, dict) and current_admission)
                    if original_admission is None:
                        original_admission = copy.deepcopy(current_admission)
                    _require(_same(current_admission, original_admission))
                if advanced:
                    ready = _operator_ready(live, initial, profile, old_uids)
                    if pending or not ready:
                        _require(time.monotonic() < deadline)
                        time.sleep(POLL_SECONDS)
                        continue
                else:
                    _require({pod['metadata']['uid'] for pod in live['operator_pods']} == old_uids
                             and live['operator_deployment']['metadata']['uid'] == initial['operator_deployment']['metadata']['uid'])
                value = {'schema_version': 1, 'kind': 'rainbond-retained-mq-host-observation',
                         'scope': scope, 'stage': stage, 'observed_at': int(time.time()),
                         'cluster_uid': live['cluster_uid'], 'rbd_system_uid': live['rbd_system_uid'],
                         'live': live, 'mq': final_mq, 'operator_pods': live['operator_pods']}
                if scope == 'legacy-official612':
                    value['admission'] = copy.deepcopy(current_admission)
                next_stage += 1
                return value
        except Exception:
            raise ValueError('retained host observation failed; private configuration withheld') from None
    return observe

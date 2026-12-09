"""Read-only proof that ordinary four-role upgrades retain the original MQ.

This helper never compares the old MQ image with a candidate image, reads a
queue, restarts a process or changes a probe. Before/after snapshots deliberately
exclude timestamps of observation and resourceVersion so process identity can
be compared exactly. Private CR/template configuration is represented by hashes.
"""
import datetime
import hashlib
import json
import re

NAMESPACE = 'rbd-system'
COMPONENT = 'rbd-mq'
UPDATED_COMPONENTS = ['rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker']
SNAPSHOT_KIND = 'rainbond-mq-retention-snapshot'
PROOF_KIND = 'rainbond-mq-retention-proof'
MAX_JSON = 8 * 1024**2


def require(value, reason='original MQ process retention evidence rejected'):
    if not value:
        raise ValueError(reason)


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 4096 and value.strip() == value \
        and not any(ord(char) < 32 for char in value)


def exact(value, keys):
    require(isinstance(value, dict) and set(value) == set(keys))


def canonical_sha(value):
    """SHA256 of sorted-key, compact, UTF-8 JSON, without ASCII escaping/NaN."""
    try:
        raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError, UnicodeError):
        raise ValueError('MQ metadata cannot be canonicalized') from None
    return hashlib.sha256(raw).hexdigest()


def pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, 'duplicate MQ metadata fields rejected')
        result[key] = value
    return result


def read(kc, resource, name=None):
    arguments = ('get', resource, *((name,) if name else ()), '-o', 'json')
    raw = kc(*arguments) if resource == 'namespace' else kc('-n', NAMESPACE, *arguments)
    require(isinstance(raw, (str, bytes)) and 0 < len(raw) <= MAX_JSON, 'bounded original API metadata required')
    try:
        value = json.loads(raw, object_pairs_hook=pairs)
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError('original MQ API metadata is invalid') from None
    require(isinstance(value, dict), 'original API object required')
    return value


def metadata(value):
    result = value.get('metadata')
    require(isinstance(result, dict) and text(result.get('name')) and text(result.get('uid')), 'original resource name and UID required')
    return result


def generation(value):
    result = metadata(value).get('generation')
    require(type(result) is int and result > 0, 'original positive resource generation required')
    return result


def controlled_by(value, kind, owner_uids):
    refs = value.get('metadata', {}).get('ownerReferences', [])
    require(isinstance(refs, list), 'original resource ownership metadata required')
    matches = [row for row in refs if isinstance(row, dict) and row.get('controller') is True]
    require(len(matches) <= 1, 'ambiguous controlling resource rejected')
    return bool(matches and matches[0].get('kind') == kind and matches[0].get('uid') in owner_uids)


def started_at(value):
    require(text(value), 'actual running MQ start time required')
    try:
        parsed = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('actual running MQ start time is invalid') from None
    require(parsed.tzinfo is not None, 'actual running MQ time must include its UTC offset')
    return value


def main_container(pod, component_image):
    containers = pod.get('spec', {}).get('containers')
    require(isinstance(containers, list) and containers, 'actual MQ Pod containers required')
    require(all(isinstance(row, dict) and text(row.get('name')) for row in containers), 'actual named containers required')
    require(len({row['name'] for row in containers}) == len(containers), 'duplicate Pod container names rejected')
    named = [row for row in containers if row['name'] == COMPONENT]
    matches = named if named else [row for row in containers if row.get('image') == component_image]
    require(len(matches) == 1, 'one unambiguous main MQ container required')
    name = matches[0]['name']
    statuses = pod.get('status', {}).get('containerStatuses')
    require(isinstance(statuses, list), 'actual main MQ container status required')
    states = [row for row in statuses if isinstance(row, dict) and row.get('name') == name]
    require(len(states) == 1, 'one actual main MQ status required')
    status = states[0]
    state = status.get('state')
    require(isinstance(state, dict) and isinstance(state.get('running'), dict)
            and not state.get('waiting') and not state.get('terminated'), 'main MQ process must actually be running')
    result = {'name': name, 'container_id': status.get('containerID'), 'image_id': status.get('imageID'),
              'running_started_at': started_at(state['running'].get('startedAt')),
              'restart_count': status.get('restartCount'), 'ready': status.get('ready')}
    validate_container(result)
    return result


def validate_container(value):
    exact(value, ('name', 'container_id', 'image_id', 'running_started_at', 'restart_count', 'ready'))
    require(all(text(value[key]) for key in ('name', 'container_id', 'image_id'))
            and type(value['restart_count']) is int and value['restart_count'] >= 0 and value['ready'] is True,
            'actual Ready original MQ container identity required')
    started_at(value['running_started_at'])


def validate_snapshot(value):
    exact(value, ('schema_version', 'kind', 'scope', 'namespace', 'component', 'deployment', 'pods'))
    require(type(value['schema_version']) is int and value['schema_version'] == 1 and value['kind'] == SNAPSHOT_KIND)
    scope = value['scope']
    exact(scope, ('operation', 'updated_components', 'retained_component', 'policy'))
    require(text(scope['operation']) and scope['updated_components'] == UPDATED_COMPONENTS
            and scope['retained_component'] == COMPONENT and scope['policy'] == 'retain-original-process',
            'scope must explicitly update four roles and retain original MQ')
    exact(value['namespace'], ('name', 'uid'))
    require(value['namespace']['name'] == NAMESPACE and text(value['namespace']['uid']))
    for name, keys in (('component', ('name', 'uid', 'generation', 'image', 'spec_sha256')),
                       ('deployment', ('name', 'uid', 'generation', 'template_sha256'))):
        row = value[name]
        exact(row, keys)
        require(row['name'] == COMPONENT and text(row['uid']) and type(row['generation']) is int and row['generation'] > 0)
        checksum = row['spec_sha256' if name == 'component' else 'template_sha256']
        require(isinstance(checksum, str) and re.fullmatch('[a-f0-9]{64}', checksum))
    require(text(value['component']['image']))
    pods = value['pods']
    require(isinstance(pods, list) and pods, 'at least one actual non-deleting MQ Pod required')
    for row in pods:
        exact(row, ('uid', 'name', 'node_name', 'container'))
        require(all(text(row[key]) for key in ('uid', 'name', 'node_name')))
        validate_container(row['container'])
    require(pods == sorted(pods, key=lambda row: (row['uid'], row['name'])), 'canonical MQ Pod ordering required')
    for key in ('uid', 'name'):
        require(len({row[key] for row in pods}) == len(pods), 'duplicate actual MQ Pod identities rejected')
    require(len({row['container']['container_id'] for row in pods}) == len(pods), 'duplicate actual MQ container identities rejected')
    return value


def capture(kc, scope):
    """GET current actual objects only; spec/template raw bytes never leave here."""
    require(callable(kc) and text(scope), 'read-only Kubernetes reader and explicit operation scope required')
    namespace = read(kc, 'namespace', NAMESPACE)
    component = read(kc, 'rbdcomponent', COMPONENT)
    deployment = read(kc, 'deployment', COMPONENT)
    ns_meta, cr_meta, deploy_meta = (metadata(row) for row in (namespace, component, deployment))
    require(ns_meta['name'] == NAMESPACE and cr_meta['name'] == deploy_meta['name'] == COMPONENT)
    spec = component.get('spec')
    template = deployment.get('spec', {}).get('template')
    require(isinstance(spec, dict) and spec and text(spec.get('image')) and isinstance(template, dict) and template,
            'original MQ CR image/spec and Deployment template required')
    replicasets = read(kc, 'replicasets').get('items')
    candidates = read(kc, 'pods').get('items')
    require(isinstance(replicasets, list) and isinstance(candidates, list), 'original controller and Pod lists required')
    owners = {metadata(row)['uid'] for row in replicasets if controlled_by(row, 'Deployment', {deploy_meta['uid']})}
    require(owners, 'actual MQ ReplicaSet ownership required')
    pods = []
    for pod in candidates:
        if pod.get('metadata', {}).get('deletionTimestamp') or not controlled_by(pod, 'ReplicaSet', owners):
            continue
        meta = metadata(pod)
        require(pod.get('status', {}).get('phase') == 'Running', 'actual non-deleting MQ Pod must be Running')
        pods.append({'uid': meta['uid'], 'name': meta['name'], 'node_name': pod.get('spec', {}).get('nodeName'),
                     'container': main_container(pod, spec['image'])})
    value = {'schema_version': 1, 'kind': SNAPSHOT_KIND,
             'scope': {'operation': scope, 'updated_components': list(UPDATED_COMPONENTS), 'retained_component': COMPONENT,
                       'policy': 'retain-original-process'},
             'namespace': {'name': NAMESPACE, 'uid': ns_meta['uid']},
             'component': {'name': COMPONENT, 'uid': cr_meta['uid'], 'generation': generation(component),
                           'image': spec['image'], 'spec_sha256': canonical_sha(spec)},
             'deployment': {'name': COMPONENT, 'uid': deploy_meta['uid'], 'generation': generation(deployment),
                            'template_sha256': canonical_sha(template)},
             'pods': sorted(pods, key=lambda row: (row['uid'], row['name']))}
    return validate_snapshot(value)


def verify(before, after):
    """A healthy same-image replacement is a failure, never a retained process."""
    validate_snapshot(before)
    validate_snapshot(after)
    require(before == after, 'ordinary four-role upgrade changed the original MQ configuration or process')
    digest = canonical_sha(before)
    return {'schema_version': 1, 'kind': PROOF_KIND, 'scope': copy_scope(before['scope']), 'retained': True,
            'same_original_processes': True, 'basis': 'kubernetes-container-lifecycle',
            'namespace_uid': before['namespace']['uid'], 'pod_count': len(before['pods']),
            'snapshot_sha256': digest, 'before_sha256': digest, 'after_sha256': canonical_sha(after)}


def copy_scope(value):
    return {**value, 'updated_components': list(value['updated_components'])}

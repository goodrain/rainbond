"""Provision the reviewed offline capability inputs on the owned native instance."""
import hashlib
import json
from pathlib import Path
import re


def require(value, reason):
    if not value:
        raise ValueError(reason)


def quantity(blueprint):
    pvc = blueprint['pvc']
    require(type(pvc.get('storage_gi')) is int and 0 < pvc['storage_gi'] <= 1024
            and pvc.get('access_modes') == ['ReadWriteOnce'], 'reviewed single-node PVC policy required')
    return str(pvc['storage_gi'])+'Gi'


def quantity_bytes(value):
    match = re.fullmatch(r'([0-9]+)(Ki|Mi|Gi|Ti|Pi|Ei)?', value) if isinstance(value, str) else None
    require(match is not None, 'canonical integer or binary Kubernetes storage quantity required')
    powers = {None: 0, 'Ki': 10, 'Mi': 20, 'Gi': 30, 'Ti': 40, 'Pi': 50, 'Ei': 60}
    return int(match[1]) * 2**powers[match[2]]


def validate_claim(value, name, storage_class, storage):
    spec = value.get('spec', {})
    require(value.get('metadata', {}).get('name') == name and value['metadata'].get('namespace') == 'rbd-system'
            and isinstance(value['metadata'].get('uid'), str) and value['metadata']['uid']
            and spec.get('storageClassName') == storage_class and spec.get('accessModes') == ['ReadWriteOnce']
            and spec.get('volumeMode', 'Filesystem') == 'Filesystem'
            and quantity_bytes(spec.get('resources', {}).get('requests', {}).get('storage')) == quantity_bytes(storage)
            and not any(spec.get(key) for key in ('selector', 'dataSource', 'dataSourceRef')),
            'actual package PVC differs from the reviewed static policy')


def provision(blueprint, public_trust_path, expected, architecture, *, kc, apply, image_inventory):
    """Pending WFFC is preparation only; verify_ready must observe a real consumer."""
    try:
        return _provision(blueprint, public_trust_path, expected, architecture,
                          kc=kc, apply=apply, image_inventory=image_inventory)
    except Exception:
        raise ValueError('owned capability provisioning failed; private details withheld') from None


def _provision(blueprint, public_trust_path, expected, architecture, *, kc, apply, image_inventory):
    require(blueprint.get('schema_version') == 1 and blueprint.get('kind') == 'rainbond-bootstrap-blueprint'
            and blueprint.get('namespace') == 'rbd-system' and blueprint.get('release') == 'rainbond',
            'reviewed ROI namespace and release blueprint required')
    pvc, trust, offline = blueprint['pvc'], blueprint['trust'], blueprint['values']['offlineUpgrade']
    name = pvc.get('name'); storage = quantity(blueprint)
    require(isinstance(name, str) and re.fullmatch('[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', name)
            and offline.get('enabled') is True and offline.get('existingClaim') == name
            and offline.get('storageGi') == pvc['storage_gi'] and offline.get('storageClass') == pvc['storage_class'],
            'offline values and reviewed PVC policy differ')
    image = expected['platform_images']['rbd-api']['image']
    require(offline.get('runnerImage') == image and '@sha256:' in image, 'runner must be the original candidate API image')
    graph = image_inventory(image, architecture)
    native = expected['platform_images']['rbd-api']['children'][architecture].rsplit('@', 1)[-1]
    config = expected['platform_images']['rbd-api']['configs'][architecture]
    require(graph.get('reference') == image and {image.rsplit('@', 1)[-1], native, config} <= set(graph.get('digests', [])),
            'actual imported native runner graph differs from the producer')
    nodes = json.loads(kc('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1 and nodes[0]['status']['nodeInfo'].get('architecture') == architecture
            and nodes[0]['status']['nodeInfo'].get('operatingSystem') == 'linux'
            and any(row.get('type') == 'Ready' and row.get('status') == 'True'
                    for row in nodes[0]['status'].get('conditions', [])), 'one actual Ready native node required')
    classes = json.loads(kc('get', 'storageclasses', '-o', 'json'))['items']
    policy = pvc.get('storage_class_policy')
    if policy == 'existing-default':
        require(pvc['storage_class'] == '', 'default storage policy cannot override a class')
        selected = [item for item in classes if any(item.get('metadata', {}).get('annotations', {}).get(key) == 'true'
                    for key in ('storageclass.kubernetes.io/is-default-class', 'storageclass.beta.kubernetes.io/is-default-class'))]
    else:
        require(policy == 'explicit-existing' and isinstance(pvc['storage_class'], str) and pvc['storage_class'],
                'reviewed existing storage class policy required')
        selected = [item for item in classes if item.get('metadata', {}).get('name') == pvc['storage_class']]
    require(len(selected) == 1 and selected[0].get('metadata', {}).get('uid')
            and selected[0].get('provisioner'), 'exactly one actual reviewed storage class required')
    storage_class = selected[0]['metadata']['name']
    binding_mode = selected[0].get('volumeBindingMode', 'Immediate')
    require(binding_mode in ('Immediate', 'WaitForFirstConsumer'), 'unsupported volume binding mode')
    path = Path(public_trust_path).absolute()
    require(not any(item.is_symlink() for item in (path, *path.parents)) and path.is_file()
            and path.stat().st_nlink == 1 and 0 < path.stat().st_size <= 4*1024**2, 'independent public trust source required')
    raw = path.read_bytes()
    require(trust.get('config_map') == 'rbd-offline-trust'
            and hashlib.sha256(raw).hexdigest() == trust.get('public_trust_sha256'), 'original public trust byte anchor differs')
    data = json.loads(raw)
    require(isinstance(data, dict) and data and all(isinstance(key, str) and isinstance(value, str) for key, value in data.items()),
            'public trust ConfigMap data required')
    actual_claim = kc('-n', 'rbd-system', 'get', 'pvc', name, '--ignore-not-found', '-o', 'json')
    claim_created = not actual_claim.strip()
    if claim_created:
        apply({'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': name, 'namespace': 'rbd-system'},
               'spec': {'storageClassName': storage_class, 'accessModes': ['ReadWriteOnce'], 'volumeMode': 'Filesystem',
                        'resources': {'requests': {'storage': storage}}}})
    claim = json.loads(kc('-n', 'rbd-system', 'get', 'pvc', name, '-o', 'json'))
    validate_claim(claim, name, storage_class, storage)
    if claim.get('status', {}).get('phase') == 'Pending' and binding_mode == 'Immediate':
        kc('-n', 'rbd-system', 'wait', 'pvc/'+name, '--for=jsonpath={.status.phase}=Bound', '--timeout=300s')
        claim = json.loads(kc('-n', 'rbd-system', 'get', 'pvc', name, '-o', 'json'))
        validate_claim(claim, name, storage_class, storage)
    phase = claim.get('status', {}).get('phase')
    require(phase == 'Bound' or phase == 'Pending' and binding_mode == 'WaitForFirstConsumer',
            'package PVC is neither Bound nor waiting for its real consumer')
    actual_trust = kc('-n', 'rbd-system', 'get', 'configmap', trust['config_map'], '--ignore-not-found', '-o', 'json')
    trust_created = not actual_trust.strip()
    if trust_created:
        apply({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': trust['config_map'], 'namespace': 'rbd-system'}, 'data': data})
    config_map = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', trust['config_map'], '-o', 'json'))
    require(config_map.get('data') == data and config_map.get('metadata', {}).get('uid'), 'actual public trust content differs')
    return {'schema_version': 1, 'kind': 'rainbond-capability-input-preparation', 'ready_for_package_api': False,
            'architecture': architecture,
            'pvc_uid': claim['metadata']['uid'], 'pvc_created': claim_created, 'pvc_phase': phase,
            'storage_class_uid': selected[0]['metadata']['uid'], 'volume_binding_mode': binding_mode,
            'trust_uid': config_map['metadata']['uid'], 'trust_created': trust_created,
            'public_trust_source_sha256': hashlib.sha256(raw).hexdigest(),
            'actual_public_trust_data_sha256': hashlib.sha256(json.dumps(config_map['data'], sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'native_node_uid': nodes[0]['metadata']['uid'], 'runner_image': image, 'runner_cached_native_graph_verified': True}


def verify_ready(blueprint, prepared, expected, *, kc):
    """Require the real API consumer, PV claim identity and mounted native Pod."""
    try:
        return _verify_ready(blueprint, prepared, expected, kc=kc)
    except Exception:
        raise ValueError('owned capability inputs are not actually ready; private details withheld') from None


def _verify_ready(blueprint, prepared, expected, *, kc):
    name = blueprint['pvc']['name']
    claim = json.loads(kc('-n', 'rbd-system', 'get', 'pvc', name, '-o', 'json'))
    require(claim.get('metadata', {}).get('uid') == prepared['pvc_uid'] and claim.get('status', {}).get('phase') == 'Bound',
            'the original prepared claim must actually become Bound')
    volume = json.loads(kc('get', 'pv', claim['spec']['volumeName'], '-o', 'json'))
    require(volume.get('spec', {}).get('claimRef', {}).get('uid') == claim['metadata']['uid']
            and volume['spec'].get('storageClassName') == claim['spec']['storageClassName'], 'actual PV claim or class differs')
    nodes = json.loads(kc('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1 and nodes[0]['metadata']['uid'] == prepared['native_node_uid'], 'native consumer node changed')
    node = nodes[0]
    terms = volume['spec'].get('nodeAffinity', {}).get('required', {}).get('nodeSelectorTerms', [])
    if terms:
        require(any(term.get('matchExpressions') and not term.get('matchFields') and all(
            expression.get('operator') == 'In' and node['metadata'].get('labels', {}).get(expression.get('key')) in expression.get('values', [])
            for expression in term['matchExpressions']) for term in terms), 'PV topology is not compatible with the actual consumer node')
    trust = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', blueprint['trust']['config_map'], '-o', 'json'))
    require(trust.get('metadata', {}).get('uid') == prepared['trust_uid']
            and hashlib.sha256(json.dumps(trust.get('data'), sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                == prepared['actual_public_trust_data_sha256'], 'public trust changed during capability rollout')
    deployment = json.loads(kc('-n', 'rbd-system', 'get', 'deployment', 'rbd-api', '-o', 'json'))
    status, spec = deployment.get('status', {}), deployment['spec']
    generation, replicas = deployment['metadata'].get('generation'), spec.get('replicas')
    require(type(generation) is int and generation > 0 and type(replicas) is int and replicas > 0
            and type(status.get('observedGeneration')) is int and status['observedGeneration'] >= generation
            and all(type(status.get(key)) is int and status[key] == replicas
                    for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')),
            'actual API deployment has not completed the configured generation')
    def controlled_by(metadata, kind, uid):
        owners = [owner for owner in metadata.get('ownerReferences', []) if owner.get('controller') is True]
        return len(owners) == 1 and owners[0].get('kind') == kind and owners[0].get('uid') == uid
    selector = ','.join(key+'='+value for key, value in sorted(deployment['spec']['selector']['matchLabels'].items()))
    sets = json.loads(kc('-n', 'rbd-system', 'get', 'replicasets', '-l', selector, '-o', 'json'))['items']
    owned = {row['metadata']['uid'] for row in sets if controlled_by(row['metadata'], 'Deployment', deployment['metadata']['uid'])}
    pods = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', selector, '-o', 'json'))['items']
    api = expected['platform_images']['rbd-api']; runner_image = api['image']; arch = prepared['architecture']
    image = blueprint['values']['Component']['rbd_api']['image']
    allowed = {runner_image, *(row['reference'] for row in expected.get('registry_refs', [])
                               if row.get('role') == 'rbd-api' and row.get('alias_of') == runner_image)}
    require(isinstance(image, str) and image in allowed and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image),
            'the API consumer must use an original approved same-role reference')
    accepted = {runner_image.rsplit('@', 1)[-1], image.rsplit('@', 1)[-1],
                api['children'][arch].rsplit('@', 1)[-1], api['configs'][arch]}
    observed = []
    for pod in pods:
        if pod['metadata'].get('deletionTimestamp') or not any(controlled_by(pod['metadata'], 'ReplicaSet', uid) for uid in owned):
            continue
        require(pod['spec'].get('nodeName') == node['metadata']['name'], 'API consumer does not run on the verified native node')
        volumes = {value['name'] for value in pod['spec'].get('volumes', [])
                   if value.get('persistentVolumeClaim', {}).get('claimName') == name
                   and not value['persistentVolumeClaim'].get('readOnly', False)}
        containers = [value for value in pod['spec'].get('containers', []) if value.get('image') == image]
        require(len(containers) == 1, 'the API consumer must use the exact candidate image')
        container = containers[0]
        effective = {'OFFLINE_UPGRADE_ENABLED': 'true', 'OFFLINE_UPGRADE_ROOT': '/offline-upgrades',
                     'OFFLINE_UPGRADE_PVC': name, 'OFFLINE_UPGRADE_RUNNER_IMAGE': runner_image}
        for key, value in effective.items():
            entries = [entry for entry in container.get('env', []) if entry.get('name') == key]
            require(len(entries) == 1 and entries[0].get('value') == value and not entries[0].get('valueFrom'),
                    'actual API offline configuration differs from the reviewed capability')
        actual = kc('-n', 'rbd-system', 'exec', pod['metadata']['name'], '-c', container['name'], '--', 'printenv', *effective)
        require(actual.splitlines() == list(effective.values()), 'running API container offline configuration differs')
        statuses = [value for value in pod.get('status', {}).get('containerStatuses', []) if value.get('name') == container['name']]
        digest = re.search(r'sha256:[a-f0-9]{64}$', statuses[0].get('imageID', '')) if len(statuses) == 1 else None
        require(digest and digest[0] in accepted and statuses[0].get('ready') is True, 'candidate API consumer is not actually Ready')
        root = effective['OFFLINE_UPGRADE_ROOT']
        mounts = [value for value in container.get('volumeMounts', []) if value.get('name') in volumes
                  and not value.get('readOnly', False) and value.get('mountPath') == root
                  and not value.get('subPath') and not value.get('subPathExpr')]
        require(len(mounts) == 1, 'one real writable package volume mount required')
        require(all(value is mounts[0] or isinstance(value.get('mountPath'), str)
                    and not (value['mountPath'] == root or root.startswith(value['mountPath'].rstrip('/')+'/')
                             or value['mountPath'].startswith(root+'/')) for value in container.get('volumeMounts', [])),
                'another mount obscures the configured offline root')
        kc('-n', 'rbd-system', 'exec', pod['metadata']['name'], '-c', container['name'], '--', 'sh', '-c',
           'test -d "$1" && test -w "$1" && grep -F " $1 " /proc/self/mountinfo >/dev/null', 'sh', mounts[0]['mountPath'])
        observed.append(pod['metadata']['uid'])
    require(len(observed) == replicas and len(set(observed)) == len(observed), 'every configured candidate API replica must be a real volume consumer')
    return {'schema_version': 1, 'kind': 'rainbond-capability-input-readiness', 'ready_for_package_api': True,
            'pvc_uid': claim['metadata']['uid'], 'pv_uid': volume['metadata']['uid'],
            'actual_consumer_pod_uids': sorted(observed), 'bound_volume_and_real_mount_verified': True,
            'public_trust_source_sha256': prepared['public_trust_source_sha256'], 'public_trust_preserved': True}

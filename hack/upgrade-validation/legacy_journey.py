"""Controlled official-6.12 first migration with a retained original broker.

The finite ledger proves only this sole harness actor's work completed in its
old consumers. It never reads a queue or grants unknown live-install drain.
"""
from contextlib import contextmanager
import hashlib
import base64
import copy
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import threading
import tempfile
import time
import urllib.request
import urllib.error

import business_scenarios as business
import disconnected_runtime as runtime
import mq_retention

BASELINE = 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
ROLES = ('rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker')
SCOPE = 'controlled-612-first-migration'
CLAIMS = ('unknown_queues_observed', 'legacy_mq_empty_claimed', 'old_messages_new_freeze_claimed')
ROOT = Path(__file__).resolve().parent
MAX_JSON = 4 * 1024**2
BINDINGS = ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
            'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256')


class ControlledBlocked(ValueError):
    """Only our fixed, non-sensitive precondition messages enter public evidence."""


def require(value, reason):
    if not value: raise ControlledBlocked(reason)


def validate_targets(value):
    require(isinstance(value, dict) and set(value) == set(ROLES), 'the ordinary first migration must update exactly four roles and retain MQ')
    require(all(isinstance(reference, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}', reference)
                for reference in value.values()), 'exact immutable credential-free feed references required')
    return dict(value)


def validate_isolation(value, environment=None):
    require(isinstance(value, dict) and type(value.get('schema_version')) is int and value['schema_version'] == 1
            and value.get('kind') == 'rainbond-controlled612-isolation' and value.get('source') == 'owned-driver-inspection'
            and value.get('internal_network') is True and value.get('published_ports') == []
            and isinstance(value.get('container_id'), str) and re.fullmatch('[a-f0-9]{64}', value['container_id'])
            and isinstance(value.get('network_id'), str) and re.fullmatch('[a-f0-9]{64}', value['network_id'])
            and value.get('actor_container_ids') == [value['container_id']], 'one independently inspected private harness container required')
    for kind in ('net', 'pid', 'mnt', 'cgroup'):
        outer, inner = value.get('outer_namespaces', {}).get(kind), value.get('inner_namespaces', {}).get(kind)
        require(isinstance(outer, str) and re.fullmatch(kind + r':\[[0-9]+\]', outer)
                and isinstance(inner, str) and re.fullmatch(kind + r':\[[0-9]+\]', inner) and inner != outer,
                'all actual inner namespaces must differ from the outer host')
    if environment is not None:
        require(type(value.get('run_id')) is int and value['run_id'] > 0
                and type(value.get('run_attempt')) is int and value['run_attempt'] > 0
                and str(value['run_id']) == environment.get('GITHUB_RUN_ID')
                and str(value['run_attempt']) == environment.get('GITHUB_RUN_ATTEMPT'),
                'actual owned-container run and attempt must match this dispatch exactly')
        observed_owner = value.get('scope_owner') or value.get('owner')
        require(isinstance(observed_owner, str) and re.fullmatch('rbacc' + re.escape(environment['GITHUB_RUN_ID']) +
                'a' + re.escape(environment['GITHUB_RUN_ATTEMPT']) + '-[a-f0-9]{12}', observed_owner),
                'the actual driver scope owner must include this exact attempt and unique nonce')
        require(value.get('owner', observed_owner) == observed_owner and value.get('scope_owner', observed_owner) == observed_owner,
                'driver owner aliases must not identify different actors')
    return value


def validate_known_work(value):
    require(isinstance(value, dict) and value.get('kind') == 'rainbond-known-harness-work'
            and isinstance(value.get('scope_owner'), str) and value['scope_owner']
            and value.get('submissions_blocked') is True and value.get('actor_writes_blocked') is True
            and value.get('all_known_requests_terminal') is True, 'closed finite harness work required')
    require(all(value.get(name) is False for name in CLAIMS)
            and not any(name in value for name in ('legacy_queued_request_count', 'queue_empty', 'unknown_queue_empty')),
            'controlled work must never claim that an unknown legacy queue is empty or frozen')
    requests, jobs = value.get('requests'), value.get('jobs')
    require(isinstance(requests, list) and requests and isinstance(jobs, list) and jobs, 'actual original requests and terminal BuildJobs required')
    identities = []
    for row in requests:
        require(all(isinstance(row.get(name), str) and row[name] for name in ('event_id', 'service_id', 'build_version'))
                and row.get('status') == 'success', 'all accepted OLD requests must succeed in OLD consumers')
        identities.append(tuple(row[name] for name in ('event_id', 'service_id', 'build_version')))
    require(len(set(identities)) == len(identities), 'original request identities must be unique')
    require(all(isinstance(row.get('uid'), str) and row['uid'] and str(row.get('status', '')).lower() == 'succeeded' for row in jobs)
            and len({row['uid'] for row in jobs}) == len(jobs), 'all original BuildJob Pods must actually terminate successfully')
    return value


def write(path, value):
    path = Path(path)
    raw = json.dumps(value, sort_keys=True, indent=2).encode() + b'\n'
    require(len(raw) <= MAX_JSON and not path.exists(), 'new bounded original observation required')
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'wb') as stream: stream.write(raw)
    return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}


def write_original(path, body):
    path = Path(path)
    require(isinstance(body, bytes) and 0 < len(body) <= MAX_JSON and not path.exists(),
            'new bounded original metadata bytes required')
    require(isinstance(json.loads(body), dict), 'original metadata object required')
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(body)
    return {'path': str(path), 'sha256': hashlib.sha256(body).hexdigest(), 'size': len(body)}


def read_observation(context, reference):
    root = Path(context['output']).absolute()
    require(isinstance(reference, dict) and set(reference) == {'path', 'sha256', 'size'}
            and type(reference['size']) is int and 0 < reference['size'] <= MAX_JSON
            and isinstance(reference['path'], str) and Path(reference['path']).is_absolute()
            and '..' not in Path(reference['path']).parts,
            'bounded original observation reference required')
    path = runtime.independent_file(reference['path'], reference['sha256'])
    require(root in path.parents and path.stat().st_size == reference['size'],
            'original observation must remain in this inner public evidence root')
    body = path.read_bytes()
    require(len(body) == reference['size'] and hashlib.sha256(body).hexdigest() == reference['sha256'],
            'original observation changed while reading')
    return body


def _reference_for(path):
    return {'path': str(path), 'sha256': runtime.file_sha(path), 'size': path.stat().st_size}


def retained_admission(context, source):
    value = source['admission']
    require(value.get('cluster_uid') == context['ownership']['cluster_uid'] and value.get('scope_owner') == context['owner']
            and value.get('external_traffic_denied') is True and value.get('actor_writes_blocked') is True,
            'actual controlled writer gate or private network differs')
    fields = ('cluster_uid', 'scope_owner', 'old_source_window_closed', 'new_legacy_requests_allowed',
              'actor_writes_blocked', 'sealed_at_ms', 'old_user_actions', 'source_handlers', 'build_jobs', *CLAIMS)
    result = {key: copy.deepcopy(value[key]) for key in fields}
    action_keys = ('method', 'path', 'status', 'started_at_ms', 'finished_at_ms', 'closed')
    result['old_user_actions'] = [{key: action[key] for key in action_keys} for action in value['old_user_actions']]
    return result


def retained_completed_work(context, source, before):
    """Project actual terminal Pod facts into role evidence; never synthesize a Job."""
    observed = source['completed_work']; profile = context['baseline_sourcebuild']['original_profile']
    builds = before['dockerfile_builds']
    require(isinstance(builds, list) and builds and len({row['actual_build_pod_uid'] for row in builds}) == len(builds),
            'unique actual terminal Dockerfile executor Pods required')
    jobs = {row['uid']: row for row in observed['build_jobs']}
    require(len(jobs) == len(observed['build_jobs']) and set(jobs) == {row['actual_build_pod_uid'] for row in builds},
            'actual old executor Pod inventories differ')
    consumers = [row for row in observed['old_consumers'] if row.get('component') == 'rbd-chaos']
    require(len(consumers) == 1, 'one actual original source handler consumer required')
    consumer = consumers[0]
    manifest = before['source_manifest']
    verify_source_manifest(context['baseline_sourcebuild'], manifest)
    source_path = context['register_evidence']('journey-source-manifest.json', manifest)
    source_ref = _reference_for(source_path)
    role_jobs = []; role_by_pod = {}
    for row in builds:
        uid = row['actual_build_pod_uid']; actual = jobs[uid]; image = profile['images']['buildkit']
        requests = [request for request in observed['requests'] if uid in request.get('terminal_build_pod_uids', [])]
        require(len(requests) == 1 and isinstance(row.get('request_identity'), dict)
                and all(row['request_identity'].get(key) == requests[0].get(key) for key in ('event_id', 'service_id', 'build_version')),
                'actual Dockerfile executor belongs to a different original request')
        require(actual.get('phase') == 'Succeeded' and row['configured_reference'] == image['configured_reference']
                and business_image_digest(row.get('imageID')) in (image['native_manifest_digest'], image['config_digest'])
                and isinstance(row.get('container_id'), str) and row['container_id']
                and type(row.get('finished_at_ms')) is int and row['finished_at_ms'] > 0,
                'actual old BuildKit process or successful completion evidence differs')
        refs = {}
        for role in ('buildkit', 'app-base'):
            image = profile['images'][role]
            raw = {'role': role, 'reference': image['reference'], 'native_manifest_digest': image['native_manifest_digest'],
                   'config_digest': image['config_digest'], 'source_manifest_ref': source_ref}
            if role == 'buildkit':
                raw.update(resource_kind='Pod', pod_uid=uid, job_uid=uid, image_id=row['imageID'], container_id=row['container_id'])
            else:
                raw.update(dockerfile_sha256=manifest['source_files']['Dockerfile'],
                           original_dockerfile_sha256=manifest['recipe']['original_dockerfile_sha256'],
                           build_base_reference=manifest['recipe']['build_base_reference'])
            path = context['register_evidence']('journey-role-'+role+'-'+str(len(role_jobs))+'.json', raw)
            refs[role] = {'native_manifest_digest': image['native_manifest_digest'], 'config_digest': image['config_digest'],
                          'basis': 'buildkit-pod' if role == 'buildkit' else 'dockerfile-from', 'evidence_ref': _reference_for(path)}
        role_by_pod[uid] = refs
        role_jobs.append({'uid': uid, 'resource_kind': 'Pod', 'build_pod_uids': [uid], 'succeeded': True, 'completed_at_ms': row['finished_at_ms'],
                          'roles_used': refs, 'consumer_uid': consumer['uid']})
    completed = copy.deepcopy(observed)
    completed['build_jobs'] = role_jobs
    completed['old_consumers'] = [{'uid': consumer['uid'], 'imageID': consumer['imageID']}]
    for row in completed['requests']:
        require(row.get('terminal_build_pod_uids') and all(uid in role_by_pod for uid in row['terminal_build_pod_uids']),
                'every original request must retain its actual executor Pod role evidence')
        row['roles_used'] = role_by_pod[row['terminal_build_pod_uids'][0]]
    return completed


def read(path):
    path = runtime.independent_file(path)
    require(0 < path.stat().st_size <= MAX_JSON, 'bounded controlled observation required')
    return json.loads(path.read_bytes())


def verified_baseline(context):
    path = runtime.independent_file(runtime.ROOT / 'hack/offline-acceptance-assets/baseline-6.12.json')
    raw = path.read_bytes()
    tracked = business.command(['git', '-C', runtime.ROOT, 'show', context['expected']['source_commits']['rainbond'] +
                                ':hack/offline-acceptance-assets/baseline-6.12.json'], binary=True)
    require(raw == tracked, 'baseline lock differs from reviewed candidate source')
    value = json.loads(raw)
    require(value.get('complete') is True and value.get('core_commit') == BASELINE
            and value.get('release') == 'v6.12.0-release' and value.get('native_image_provenance_verified') is True,
            'the actual official 6.12 cold input lock required')
    reference = context.get('baseline_lock_ref') or context.get('assets', {}).get('original_inputs', {}).get('baseline_lock_ref')
    require(isinstance(reference, dict) and reference.get('sha256') == hashlib.sha256(raw).hexdigest(), 'original verified baseline lock reference required')
    return {'value': value, 'sha256': hashlib.sha256(raw).hexdigest(), 'reference': reference}


def import_archives(inputs):
    for item in inputs:
        archive = runtime.independent_file(item['path'], item['sha256'])
        require(archive.stat().st_size == item['size'] and archive.name.endswith(('.tar', '.tar.zst')), 'locked native OCI archive required')
        if archive.name.endswith('.zst'):
            source = subprocess.Popen(['zstd', '--decompress', '--stdout', str(archive)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                imported = subprocess.run(['sudo', '-n', business.CTR, '--address', '/run/k3s/containerd/containerd.sock',
                    '--namespace', 'k8s.io', 'images', 'import', '-'], stdin=source.stdout,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
                source.stdout.close(); code = source.wait(timeout=60)
                require(imported.returncode == code == 0, 'original native OCI import failed')
            finally:
                if source.poll() is None: source.kill(); source.wait()
        else:
            business.command(['sudo', '-n', business.CTR, '--address', '/run/k3s/containerd/containerd.sock',
                              '--namespace', 'k8s.io', 'images', 'import', archive], timeout=1800)


def old_sourcebuild_inputs(context):
    value = context.get('baseline_sourcebuild') or context['materials'].get('baseline_sourcebuild')
    require(isinstance(value, dict) and value.get('baseline_core_sha') == BASELINE and value.get('strategy') == 'dockerfile',
            'locked old Dockerfile BuildKit and independent Python base inputs required')
    require(value.get('complete') is True and isinstance(value.get('archives'), list) and value['archives'], 'old sourcebuild asset closure absent')
    old = business.command(['git', '-C', runtime.ROOT, 'show', BASELINE + ':config/configs/rbdcomponent/chaos_config.go'])
    defaults = re.findall(r'BuildKitImage,\s*"buildkit-image",\s*"([^"\r\n]+)"', old)
    require(len(defaults) == 1 and defaults[0].endswith('/buildkit:v0.12.0')
            and value.get('buildkit', {}).get('configured_reference') == defaults[0], 'old BuildKit must match the fixed official Core default')
    return value


def verify_source_manifest(inputs, observed):
    """Keep the tested recipe and the native Registry relocation independently bound."""
    recipe, base = inputs.get('recipe'), inputs['app_base']
    require(isinstance(recipe, dict) and isinstance(observed, dict) and isinstance(observed.get('recipe'), dict),
            'actual controlled source recipe manifest required')
    require(recipe.get('template_path') == 'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in', 'only the reviewed controlled612 recipe path is allowed')
    actual = observed['recipe']
    require(all(actual.get(key) == value for key, value in recipe.items())
            and actual.get('build_base_reference') == base['reference']
            and actual.get('native_manifest_digest') == base['native_manifest_digest']
            and business_image_digest(base['reference']) == base['native_manifest_digest']
            and actual.get('same_native_manifest_digest') is True,
            'controlled source changed the reviewed recipe or native base manifest')
    template = runtime.independent_file(runtime.ROOT / recipe['template_path'], recipe['template_sha256']).read_bytes()
    generated = template.replace(b'@@APP_BASE@@', base['reference'].encode('ascii'))
    require(template.count(b'@@APP_BASE@@') == 1 and b'@@' not in generated
            and actual.get('generated_dockerfile_sha256') == hashlib.sha256(generated).hexdigest()
            and observed.get('source_files', {}).get('Dockerfile') == actual['generated_dockerfile_sha256'],
            'actual Git Dockerfile differs from the candidate-owned recipe rendering')
    return observed


def old_handler_metric(raw):
    """The original executor slot gauge is not a broker-emptiness probe."""
    require(isinstance(raw, str) and 0 < len(raw) <= MAX_JSON, 'bounded original handler metric required')
    expression = re.compile(r'builder_exporter_builder_current_concurrent_task\s+([0-9]+(?:\.0+)?)\s*\Z')
    rows = [(line, int(found[1].split('.')[0])) for line in raw.splitlines() if (found := expression.fullmatch(line))]
    require(len(rows) == 1, 'one actual original executor slot metric required')
    return rows[0]


def observe_old_handlers(context, before, *, timeout=180, phase='old'):
    """Wait for the known OLD source handlers to release their real executor slots."""
    require(phase in ('old','candidate'), 'known controlled handler epoch required')
    roles = [row for done in before['completed_work'] for row in done['roles_used'] if row['component'] == 'rbd-chaos']
    require(roles and len({(row['uid'], row['imageID']) for row in roles}) == 1, 'one original Chaos consumer identity required')
    original = roles[0]; kc = context['kc']
    def pod():
        rows = [row for row in json.loads(kc('-n','rbd-system','get','pods','-o','json'))['items'] if row['metadata']['uid'] == original['uid']]
        require(len(rows) == 1 and not rows[0]['metadata'].get('deletionTimestamp'), 'the original Chaos consumer must still exist')
        containers = [row for row in rows[0]['spec']['containers'] if row['image'].split('@')[0].rsplit('/',1)[-1].split(':')[0] == 'rbd-chaos']
        require(len(containers) == 1, 'one original Chaos container required')
        status = next((row for row in rows[0].get('status',{}).get('containerStatuses',[]) if row['name'] == containers[0]['name']), {})
        require(status.get('ready') is True and status.get('imageID') == original['imageID'], 'the original OLD Chaos process changed before closure')
        return rows[0], containers[0]
    service = json.loads(kc('-n','rbd-system','get','service','rbd-chaos','-o','json'))
    require(0 < len(service.get('spec',{}).get('ports',[])) <= 8, 'bounded original Chaos service ports required')
    deadline = time.monotonic() + timeout
    while True:
        actual, container = pod(); metric_body = None
        for port in service['spec']['ports']:
            number = port.get('targetPort',port.get('port'))
            if isinstance(number,str):
                matches = [row['containerPort'] for row in container.get('ports',[]) if row.get('name') == number]
                if len(matches) != 1: continue
                number = matches[0]
            if type(number) is not int or not 0 < number <= 65535: continue
            try:
                raw = kc('get','--raw','/api/v1/namespaces/rbd-system/pods/'+actual['metadata']['name']+':'+str(number)+'/proxy/metrics')
                line, active = old_handler_metric(raw); metric_body = (raw,line,active); break
            except (ValueError,subprocess.SubprocessError): continue
        require(metric_body is not None, 'actual original Chaos handler metric is unavailable; known closure is unproved')
        raw, line, active = metric_body
        if active == 0:
            pod() # UID/imageID/Ready recheck brackets the actual gauge read.
            return {'schema_version':1,'kind':'rainbond-controlled612-'+phase+'-handler-observation','phase':phase,'scope_owner':context['owner'],
                'pod_uid':original['uid'],'imageID':original['imageID'],'metric_name':'builder_exporter_builder_current_concurrent_task',
                'raw_metric_line':line,'active':active,'metrics_sha256':hashlib.sha256(raw.encode()).hexdigest(),'observed_at_ms':int(time.time()*1000),
                'known_request_ids':[row['event_id'] for row in before['accepted_work']],**dict.fromkeys(CLAIMS,False)}
        require(time.monotonic() < deadline, 'known OLD handlers did not release their original executor slots')
        time.sleep(1)


def workload_ready(work, kind):
    status, spec = work.get('status', {}), work.get('spec', {})
    generation = work.get('metadata', {}).get('generation')
    if type(generation) is not int or generation <= 0 or type(status.get('observedGeneration')) is not int or status['observedGeneration'] < generation:
        return False
    if kind == 'deployment':
        desired = spec.get('replicas')
        return type(desired) is int and desired > 0 and all(type(status.get(key)) is int and status[key] == desired
            for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))
    if kind == 'daemonset':
        desired = status.get('desiredNumberScheduled')
        return type(desired) is int and desired > 0 and all(type(status.get(key)) is int and status[key] == desired
            for key in ('currentNumberScheduled', 'updatedNumberScheduled', 'numberReady', 'numberAvailable')) and status.get('numberUnavailable', 0) == 0
    return False


def verify_native_platform(kc, graph, architecture, targets=None):
    """Check physical workload/Pod identity, never the old optimistic status API."""
    observed = []
    names = {'rbd-api': 'rbd-api', 'rbd-app-ui': 'rainbond', 'rbd-chaos': 'rbd-chaos', 'rbd-worker': 'rbd-worker'}
    for component, role in names.items():
        cr = json.loads(kc('-n', 'rbd-system', 'get', 'rbdcomponent', component, '-o', 'json'))
        kind = 'daemonset' if component == 'rbd-chaos' else 'deployment'
        work = json.loads(kc('-n', 'rbd-system', 'get', kind, component, '-o', 'json'))
        require(workload_ready(work, kind), 'controller generation and every target replica must actually complete')
        expected = targets[component] if targets else next((name for name in graph if name.rsplit('/', 1)[-1] == role + ':v6.12.0-release'), None)
        require(expected and cr['spec']['image'] == expected, 'actual component CR does not match the bound target')
        containers = [row for row in work['spec']['template']['spec']['containers'] if row.get('image') == expected]
        require(len(containers) == 1, 'actual workload image does not match its CR target')
        if targets:
            entry = graph[role]; accepted = {expected.rsplit('@', 1)[-1], entry['children'][architecture].rsplit('@', 1)[-1], entry['configs'][architecture]}
        else:
            entry = graph[expected]; accepted = {entry['index_digest'], entry['manifest_digest'], entry['config_digest']}
        selector = ','.join(key + '=' + val for key, val in sorted(work['spec']['selector']['matchLabels'].items()))
        pods = [pod for pod in json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', selector, '-o', 'json'))['items'] if not pod['metadata'].get('deletionTimestamp')]
        require(pods, 'actual target Pod missing')
        for pod in pods:
            spec = next((row for row in pod['spec']['containers'] if row['name'] == containers[0]['name']), {})
            state = next((row for row in pod.get('status', {}).get('containerStatuses', []) if row['name'] == containers[0]['name']), {})
            require(spec.get('image') == expected and state.get('ready') is True and business_image_digest(state.get('imageID')) in accepted,
                    'old healthy or wrong candidate Pod cannot prove migration')
            observed.append({'component': component, 'cr_uid': cr['metadata']['uid'], 'pod_uid': pod['metadata']['uid'],
                             'image': spec['image'], 'imageID': state['imageID'], 'ready': True})
    return observed


def business_image_digest(value):
    found = re.search(r'sha256:[a-f0-9]{64}$', value or '')
    return found[0] if found else ''


def seed_independent_base(context, inputs):
    """Normal Registry push of already locked native bytes, not a warmed BuildKit cache."""
    kc, arch = context['kc'], context['architecture']
    service = json.loads(kc('-n', 'rbd-system', 'get', 'service', 'rbd-hub', '-o', 'json'))
    cluster_ip = ipaddress.ip_address(service['spec']['clusterIP'])
    require(cluster_ip.is_private and not cluster_ip.is_link_local, 'only the original isolated Registry may receive a test base')
    ports = {row['port'] for row in service['spec']['ports'] if row.get('port') == 5000 or row.get('name') in ('http', 'registry', 'hub')}
    require(len(ports) == 1, 'one actual original Registry port required')
    # Existing platform identity stays in this process and never in argv/files or evidence.
    raw = kc('-n', 'rbd-system', 'exec', 'daemonset/rbd-chaos', '--', 'sh', '-c',
             'printf "%s\\n%s\\n%s\\n" "$BUILD_IMAGE_REPOSTORY_DOMAIN" "$BUILD_IMAGE_REPOSTORY_USER" "$BUILD_IMAGE_REPOSTORY_PASS"')
    lines = raw.split('\n'); require(len(lines) >= 3, 'existing builder Registry configuration unavailable')
    domain, username, password = lines[:3]; domain = domain or 'goodrain.me'
    require(domain == 'goodrain.me' or domain == 'rbd-hub:5000' or domain == str(cluster_ip) + ':' + str(next(iter(ports))),
            'controlled original baseline must use its existing internal Registry')
    headers = {}
    if username or password:
        require(username and password and not any(c in username + password for c in '\r\n'), 'existing builder Registry identity is incomplete')
        headers['Authorization'] = 'Basic ' + base64.b64encode((username + ':' + password).encode()).decode()
    root = 'http://' + str(cluster_ip) + ':' + str(next(iter(ports)))
    repository = 'controlled612-base-' + context['ownership']['container_id'][:12]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), runtime.NoRedirect())
    def request(method, suffix, *, data=None, extra=None):
        return opener.open(urllib.request.Request(root + suffix, data=data, headers={**headers, **(extra or {})}, method=method), timeout=900)
    def content(digest):
        require(re.fullmatch('sha256:[a-f0-9]{64}', digest), 'source image must be immutable')
        data = business.command(['sudo', '-n', business.CTR, '--address', '/run/k3s/containerd/containerd.sock', '--namespace', 'k8s.io', 'content', 'get', digest], binary=True)
        require('sha256:' + hashlib.sha256(data).hexdigest() == digest, 'native source manifest bytes differ')
        return data, json.loads(data)
    origin = inputs['app_base']['reference']; native = origin.rsplit('@', 1)[-1]
    manifest_bytes, manifest = content(native)
    if 'manifests' in manifest:
        children = [row for row in manifest['manifests'] if row.get('platform', {}).get('architecture') == arch and row.get('platform', {}).get('os') == 'linux']
        require(len(children) == 1, 'one native old-workload base required'); native = children[0]['digest']; manifest_bytes, manifest = content(native)
    config_raw, config = content(manifest['config']['digest'])
    require(config.get('architecture') == arch and config.get('os') == 'linux', 'the controlled base must be native Linux')
    rows = [manifest['config'], *manifest['layers']]
    require(0 < len(rows) <= 128 and all(type(row.get('size')) is int and 0 < row['size'] <= 2 * 1024**3 for row in rows), 'bounded original base blob graph required')
    with tempfile.TemporaryDirectory(prefix='registry-transfer-', dir=context['private_root']) as temporary:
        for row in rows:
            digest = row['digest']; require(re.fullmatch('sha256:[a-f0-9]{64}', digest), 'locked blob digest required')
            try:
                with request('HEAD', '/v2/' + repository + '/blobs/' + digest) as found:
                    require(found.status == 200, 'unexpected Registry blob response'); continue
            except urllib.error.HTTPError as error:
                status = error.code; error.close()
                require(status == 404, 'original Registry rejected its existing builder identity')
            path = Path(temporary) / digest[7:]
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
                copied = subprocess.run(['sudo', '-n', business.CTR, '--address', '/run/k3s/containerd/containerd.sock', '--namespace', 'k8s.io', 'content', 'get', digest],
                    stdout=file, stderr=subprocess.DEVNULL, timeout=900)
            require(copied.returncode == 0 and path.stat().st_size == row['size'] and runtime.file_sha(path) == digest[7:], 'source base blob differs from its original manifest')
            with request('POST', '/v2/' + repository + '/blobs/uploads/', data=b'') as created:
                require(created.status == 202, 'original Registry did not accept the test blob upload'); location = created.headers['Location']
            from urllib.parse import urlsplit
            parsed = urlsplit(location)
            from urllib.parse import unquote
            require(parsed.path.startswith('/v2/' + repository + '/blobs/uploads/') and not parsed.fragment
                    and '..' not in unquote(parsed.path).split('/') and '\\' not in unquote(parsed.path), 'Registry upload location escaped this owned repository')
            suffix = parsed.path + '?' + (parsed.query + '&' if parsed.query else '') + 'digest=' + digest
            with path.open('rb') as file, request('PUT', suffix, data=file, extra={'Content-Type': 'application/octet-stream', 'Content-Length': str(row['size'])}) as accepted:
                require(accepted.status == 201, 'Registry did not commit the exact base blob')
    media_type = manifest.get('mediaType', 'application/vnd.docker.distribution.manifest.v2+json')
    require(media_type in ('application/vnd.docker.distribution.manifest.v2+json', 'application/vnd.oci.image.manifest.v1+json'), 'supported original native manifest required')
    with request('PUT', '/v2/' + repository + '/manifests/' + native, data=manifest_bytes, extra={'Content-Type': media_type}) as accepted:
        require(accepted.status == 201, 'old Registry does not support this immutable app-base media type; a compatible locked base is required')
    with request('GET', '/v2/' + repository + '/manifests/' + native, extra={'Accept': media_type}) as observed:
        body = observed.read(MAX_JSON + 1); require(len(body) <= MAX_JSON and 'sha256:' + hashlib.sha256(body).hexdigest() == native, 'seeded base manifest bytes differ')
    return {'reference': domain + '/' + repository + '@' + native, 'origin_reference': origin,
            'native_manifest_digest': native, 'config_digest': manifest['config']['digest'], 'registry_service_uid': service['metadata']['uid'],
            'blob_count': len(rows), 'manifest_bytes_preserved': True, 'new_identity_generated': False, 'current_cnb_environment_used': False}


def registry_observer(context, actor):
    """Authenticate only to the actual inner Registry; never emit its pull secret."""
    target = actor.request('registry-target')
    reference = target['reference']
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}', reference), 'actual pushed Registry digest required')
    host, name = reference.split('/', 1); repository, digest = name.rsplit('@', 1)
    kc = context['kc']
    service = json.loads(kc('-n', 'rbd-system', 'get', 'service', 'rbd-hub', '-o', 'json'))
    endpoint = json.loads(kc('-n', 'rbd-system', 'get', 'endpoints', 'rbd-hub', '-o', 'json'))
    address = ipaddress.ip_address(service['spec']['clusterIP'])
    require(address.is_private and not address.is_link_local and not address.is_multicast, 'Registry must be the actual isolated ClusterIP')
    ports = [row['port'] for row in service['spec']['ports'] if row.get('port') == 5000 or row.get('name') in ('http', 'hub', 'registry')]
    require(len(set(ports)) == 1 and endpoint.get('subsets'), 'one ready Registry service endpoint required')
    authorization = None
    for secret_name in target.get('image_pull_secrets', []):
        require(isinstance(secret_name, str) and re.fullmatch('[a-z0-9][a-z0-9.-]{0,252}', secret_name), 'actual image-pull Secret name required')
        secret = json.loads(kc('-n', target['namespace'], 'get', 'secret', secret_name, '-o', 'json'))
        encoded = secret.get('data', {}).get('.dockerconfigjson')
        if not encoded: continue
        auths = json.loads(base64.b64decode(encoded, validate=True))['auths']
        config = next((value for key, value in auths.items() if key.rstrip('/') in (host, 'http://' + host, 'https://' + host)), None)
        if config and isinstance(config.get('auth'), str):
            # Validate the existing bytes, then pass only to this fixed ClusterIP.
            decoded = base64.b64decode(config['auth'], validate=True)
            require(b':' in decoded and b'\n' not in decoded and b'\r' not in decoded, 'existing Registry authorization invalid')
            authorization = 'Basic ' + config['auth']; break
    root = 'http://' + str(address) + ':' + str(ports[0])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), runtime.NoRedirect())
    headers = {'Accept': 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json'}
    if authorization: headers['Authorization'] = authorization
    try:
        with opener.open(urllib.request.Request(root + '/v2/', headers=headers), timeout=20) as response:
            require(response.status == 200, 'authenticated Registry v2 check failed')
        with opener.open(urllib.request.Request(root + '/v2/' + repository + '/manifests/' + digest, headers=headers), timeout=20) as response:
            body = response.read(MAX_JSON + 1)
            require(response.status == 200 and len(body) <= MAX_JSON and 'sha256:' + hashlib.sha256(body).hexdigest() == digest,
                    'actual pushed application manifest did not match the Registry bytes')
    except (OSError, urllib.error.HTTPError):
        raise ValueError('Registry manifest verification failed; raw authentication diagnostics withheld') from None
    return {'http_status': 200, 'service_uid': service['metadata']['uid'],
            'endpoint_sha256': mq_retention.canonical_sha(endpoint['subsets']), 'manifest_verified': True, 'manifest_digest': digest}


def retained_broker_routes(context, original_mq, core_sha):
    """Read effective client routes and actual endpoints without inspecting queue contents."""
    from urllib.parse import urlsplit
    kc = context['kc']; service = json.loads(kc('-n', 'rbd-system', 'get', 'service', 'rbd-mq', '-o', 'json'))
    endpoint = json.loads(kc('-n', 'rbd-system', 'get', 'endpoints', 'rbd-mq', '-o', 'json'))
    destinations = {row.get('targetRef', {}).get('uid') for subset in endpoint.get('subsets', []) for row in subset.get('addresses', [])}
    require(destinations and destinations == {row['uid'] for row in original_mq['pods']}, 'MQ endpoint no longer selects only its actual original Pods')
    allowed = {'rbd-mq', 'rbd-mq.rbd-system', 'rbd-mq.rbd-system.svc', 'rbd-mq.rbd-system.svc.cluster.local', service['spec'].get('clusterIP')}
    ports = {row['port'] for row in service['spec']['ports']}
    source = business.command(['git', '-C', runtime.ROOT, 'show', core_sha + ':config/configs/server_config.go'])
    defaults = re.findall(r'&sc.MQAPI,\s*"mq-api",\s*"([^"\r\n]+)"', source)
    require(len(defaults) == 1, 'one fixed Core MQ client default required')
    facts = []
    pods = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-o', 'json'))['items']
    for component in ('rbd-api', 'rbd-chaos', 'rbd-worker'):
        candidates = []
        for pod in pods:
            if pod['metadata'].get('deletionTimestamp'): continue
            for container in pod['spec']['containers']:
                if container['image'].split('@')[0].rsplit('/', 1)[-1].split(':')[0] != component: continue
                state = next((row for row in pod.get('status', {}).get('containerStatuses', []) if row['name'] == container['name']), {})
                if state.get('ready') is not True: continue
                args = [*container.get('command', []), *container.get('args', [])]
                if len(args) >= 3 and Path(args[0]).name in ('sh', 'bash') and args[1] == '-c': args = shlex.split(args[2]) + args[3:]
                flags = []
                for index, argument in enumerate(args):
                    if argument.startswith('--mq-api='): flags.append(argument.split('=', 1)[1])
                    elif argument == '--mq-api': require(index + 1 < len(args), 'MQ client flag value missing'); flags.append(args[index + 1])
                require(len(flags) <= 1, 'ambiguous actual MQ client flags')
                target = flags[0] if flags else defaults[0]
                for pattern in re.findall(r'\$\(([A-Z_][A-Z0-9_]*)\)|\$\{([A-Z_][A-Z0-9_]*)\}', target):
                    name = next(value for value in pattern if value); values = [row for row in container.get('env', []) if row['name'] == name]
                    require(len(values) == 1 and isinstance(values[0].get('value'), str), 'MQ address environment is not a resolved literal')
                    target = target.replace('$(' + name + ')', values[0]['value']).replace('${' + name + '}', values[0]['value'])
                parsed = urlsplit(target if '://' in target else 'http://' + target)
                require(parsed.scheme == 'http' and parsed.hostname in allowed and parsed.port in ports
                        and parsed.username is None and parsed.password is None and parsed.path in ('', '/') and not parsed.query and not parsed.fragment,
                        'actual new consumer is not routed to the retained original broker service')
                candidates.append({'component': component, 'pod_uid': pod['metadata']['uid'], 'imageID': state.get('imageID'),
                                   'mq_host': parsed.hostname, 'mq_port': parsed.port, 'source': 'explicit-arg' if flags else 'fixed-core-default'})
        require(len(candidates) == 1, 'one actual Ready MQ client per core role required'); facts.extend(candidates)
    return {'mq_service_uid': service['metadata']['uid'], 'ready_endpoint_pod_uids': sorted(destinations),
            'clients': facts, 'queue_contents_read': False}


class Actor:
    """One pinned Node actor; write gates are real command admission, not annotations."""
    def __init__(self, context, private):
        self.context, self.private, self.sequence, self.lock = context, Path(private), 0, threading.Lock()
        self.process = None
    def start(self):
        script = ROOT / 'harness/controlled-612.mjs'
        tracked = business.command(['git', '-C', runtime.ROOT, 'show', self.context['expected']['source_commits']['rainbond'] + ':hack/upgrade-validation/harness/controlled-612.mjs'], binary=True)
        require(script.read_bytes() == tracked, 'controlled actor differs from candidate source')
        self.private.mkdir(mode=0o700)
        node = dict(self.context['business_context'])
        node.update(output=str(self.context['output']), console_url='http://' + self.context['node_ip'] + ':7070',
                    node_ip=self.context['node_ip'], kubeconfig=self.context['kubeconfig'], legacy_control=str(self.private),
                    legacy_owner=self.context['owner'], legacy_sourcebuild=self.context['baseline_sourcebuild'],
                    old_platform_images=self.context['baseline_lock']['value']['architectures'][self.context['architecture']]['platform_archive']['images'],
                    controlled_isolation=self.context['ownership'])
        node['cluster_uid'] = self.context['ownership']['cluster_uid']
        write(self.private / 'context.json', node)
        reporter = self.private / 'reporter.mjs'
        reporter.write_text("export default class R{onError(){}onStdOut(){}onStdErr(){}}")
        config = {'testDir': str(ROOT / 'harness'), 'testMatch': 'controlled-612.mjs', 'workers': 1, 'retries': 0,
                  'timeout': 6 * 60 * 60 * 1000, 'reporter': [[str(reporter)]], 'outputDir': str(self.private / 'playwright-output')}
        (self.private / 'playwright.config.mjs').write_text('export default ' + json.dumps(config) + ';\n')
        env = business.build_environment(self.context['environment'])
        env.update(BUSINESS_CONTEXT=str(self.private / 'context.json'), BUSINESS_RUN_MODE='controlled-612')
        self.process = subprocess.Popen(['node', str(ROOT / 'node_modules/@playwright/test/cli.js'), 'test', '--config', str(self.private / 'playwright.config.mjs')],
                                       cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self.wait_file(self.private / 'old-ready.json', 1800)
    def wait_file(self, file, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if file.is_file(): return read(file)
            require(self.process.poll() is None, 'controlled actor stopped before its observation')
            time.sleep(0.1)
        raise ValueError('controlled actor response deadline exceeded')
    def request(self, operation, **values):
        with self.lock:
            self.sequence += 1
            record = {'sequence': self.sequence, 'owner': self.context['owner'], 'operation': operation, **values}
            temporary = self.private / 'command.new'
            temporary.write_text(json.dumps(record)); temporary.chmod(0o600); temporary.replace(self.private / 'command.json')
            result = self.wait_file(self.private / ('response-' + str(self.sequence) + '.json'), 1800)
            require(result.get('sequence') == self.sequence and result.get('owner') == self.context['owner'] and result.get('success') is True,
                    'controlled actor rejected the requested stage')
            return result['value']
    def close(self):
        if self.process is not None and self.process.poll() is None:
            try: self.request('finish')
            finally:
                try: self.process.wait(timeout=30)
                except subprocess.TimeoutExpired: self.process.kill(); self.process.wait()


def run_legacy(context):
    """Called only inside the driver's separate pristine official612 instance."""
    result = {'schema_version': 1, 'kind': 'rainbond-controlled612-first-migration', 'scope': 'disposable-official612-owned-workload',
              'scenario': 'controlled-official612', 'scenario_ready': False,
              'upgrade_passed': False, 'rollback_passed': False, 'platform_deployed': False, 'network_isolated': False, 'cold_cache': False,
              'old_work_completed': False, 'old_mq_new_business_compatible': False, 'mq_process_retained': False,
              'network_isolation_basis': 'docker_internal+readonly_pod_probes',
              **dict.fromkeys(CLAIMS, False), 'evidence_paths': []}
    result.update({key: copy.deepcopy(context.get('expected', {})[key]) for key in BINDINGS if key in context.get('expected', {})})
    result['legacy_claims'] = dict.fromkeys(CLAIMS, False)
    if isinstance(context.get('producer'), dict): result['producer'] = context['producer']
    actor = None
    output_created = False
    stage = 'controlled-inner-preflight'
    def evidence(name, value):
        path = Path(context['output']) / name
        write(path, value); result['evidence_paths'].append(str(path)); return path
    def original_evidence(name, body):
        path = Path(context['output']) / name
        write_original(path, body); result['evidence_paths'].append(str(path)); return path
    try:
        env, arch, expected = context['environment'], context['architecture'], context['expected']
        runtime.host_identity(env, arch); runtime.assert_inner_namespace()
        actual_sha = business.command(['git', '-C', runtime.ROOT, 'rev-parse', 'HEAD'])
        require(actual_sha == expected['source_commits']['rainbond'] == env.get('GITHUB_SHA'), 'controlled source must match the exact reviewed Core candidate')
        result.update(source_sha=actual_sha, architecture=arch)
        isolation = validate_isolation(context['ownership'], env)
        result['container_id'] = isolation['container_id']
        require(all(os.readlink('/proc/self/ns/' + name) == value for name, value in isolation['inner_namespaces'].items()), 'actual controlled namespaces differ from the driver observation')
        require(not any(os.environ.get(name) for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')),
                'proxy environment cannot enter the controlled instance')
        require(all(not Path(name).exists() for name in ('/etc/rancher/rke2', '/var/lib/rancher/rke2', '/grdata')), 'controlled612 requires a separate pristine native instance')
        output = Path(context['output']); require(not output.exists(), 'new controlled612 evidence directory required'); output.mkdir(mode=0o700); output_created = True
        context['register_evidence'] = evidence
        context['register_original_evidence'] = original_evidence
        private = Path(context['private_root']); require(private.is_dir() and not private.is_symlink(), 'inner private directory required')
        require(private.stat().st_mode & 0o077 == 0 and private != output and private not in output.parents and output not in private.parents,
                'inner private state must stay separate from public observations')
        assets = context.get('assets')
        require(isinstance(assets, dict) and assets.get('complete') is True and assets.get('closure_only') is True
                and assets.get('platform_deployed') is False, 'verified acceptance input closure is required for controlled612')
        for key in ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits', 'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256'):
            require(assets.get(key) == expected.get(key), 'controlled612 input closure differs from the exact candidate binding')
        observed_owner = isolation.get('scope_owner') or isolation['owner']
        require(context.get('owner', observed_owner) == observed_owner, 'controlled actor differs from actual driver scope owner')
        context['owner'] = observed_owner
        context['node_ip'] = runtime.container_node_ip(env); context['kubeconfig'] = runtime.KUBECONFIG
        context['command'] = runtime.command
        context['kc'] = lambda *args: runtime.command(['sudo', '-n', runtime.KUBECTL, '--kubeconfig', runtime.KUBECONFIG, *args], timeout=960)
        kc = context['kc']; baseline = verified_baseline(context); context['baseline_lock'] = baseline
        host, host_source = runtime.trusted_host_helper(expected); context['host'] = host
        bound = runtime.bound_entrypoints(context['entrypoints'], expected); validate_targets(bound['targets'])
        old_inputs = old_sourcebuild_inputs(context); context['baseline_sourcebuild'] = old_inputs
        config = {'hosts': [{'name': 'controlled612', 'address': context['node_ip'], 'internalAddress': context['node_ip'],
                            'user': 'root', 'password': secrets.token_hex(32), 'arch': arch, 'bootstrap': True}],
                  'roleGroups': {role: ['controlled612'] for role in ('etcd', 'master', 'worker', 'rbd-gateway', 'rbd-chaos')},
                  'installMode': {'offlinePkgDir': './offline-packages'}, 'kubernetes': {'version': baseline['value']['kubernetes']['version'], 'mirror': 'cn'},
                  # Keep the official ROI external-MySQL default. Actual region
                  # and Console database types come from the restore inventory.
                  'storage': {'nfs': {'enabled': False}}, 'database': {'mysql': {'enabled': False}},
                  'rainbond': {'version': 'v6.12.0-release'}}
        config_path = private / 'baseline-cluster.json'; write(config_path, config)
        stage = 'original-official612-install'
        install = host.install(context['materials']['baseline_folder'], arch, config_path, context['materials']['baseline_sums_sha256'])
        for component in (*ROLES, 'rbd-mq'):
            kind = 'daemonset' if component == 'rbd-chaos' else 'deployment'
            kc('-n', 'rbd-system', 'rollout', 'status', kind + '/' + component, '--timeout=900s')
        original = verify_native_platform(kc, baseline['value']['architectures'][arch]['platform_archive']['images'], arch)
        version = runtime.http_json('http://' + context['node_ip'] + ':7070/console/config/info')['data']['bean']['version']['value']
        require(version.startswith('v6.12.0-release'), 'installed Console is not the actual official612 release')
        namespace = json.loads(kc('get', 'namespace', 'rbd-system', '-o', 'json'))['metadata']['uid']
        kube_uid = json.loads(kc('get', 'namespace', 'kube-system', '-o', 'json'))['metadata']['uid']
        require(kube_uid != namespace, 'the cluster and Rainbond namespace observations must remain distinct')
        context['ownership'].update(owner=context['owner'], namespace_uid=namespace, rbd_system_uid=namespace,
            cluster_uid=kube_uid, kube_system_uid=kube_uid, run_id=int(env['GITHUB_RUN_ID']), run_attempt=int(env['GITHUB_RUN_ATTEMPT']))
        result.update(cluster_uid=kube_uid, rbd_system_uid=namespace)
        installed = evidence('official612-install.json', {'schema_version': 1, 'kind': 'rainbond-official612-installation',
            'baseline_lock_sha256': baseline['sha256'], 'baseline_core_sha': BASELINE, 'cluster_uid': kube_uid, 'rbd_system_uid': namespace,
            'architecture': arch, 'platform_deployed': True, 'native_pods': original, 'console_version': version, 'host_process': install})
        original_mq = mq_retention.capture(kc, SCOPE)
        evidence('mq-original.json', original_mq)
        original_routes = retained_broker_routes(context, original_mq, BASELINE)
        evidence('mq-original-routes.json', original_routes)
        def retain(point):
            after = mq_retention.capture(kc, SCOPE); proof = mq_retention.verify(original_mq, after)
            evidence('mq-' + point + '.json', {'before': original_mq, 'after': after, 'proof': proof}); return proof
        result['platform_deployed'] = True
        stage = 'old-sourcebuild-import'
        import_archives(old_inputs['archives'])
        old_bk = business.local_image_inventory(old_inputs['buildkit']['configured_reference'], arch)
        require(old_bk['reference'] == old_inputs['buildkit']['reference'], 'imported old BuildKit tag does not match its original immutable lock')
        old_base = business.local_image_inventory(old_inputs['app_base']['reference'], arch)
        require(old_base['reference'] == old_inputs['app_base']['reference'], 'independent old Python base differs from its lock')
        seeded = seed_independent_base(context, old_inputs); evidence('independent-old-base.json', seeded)
        context['baseline_sourcebuild'] = {**old_inputs, 'buildkit': old_bk, 'app_base': {**old_base, **seeded}}
        stage = 'old-owned-source-work'
        with business.business_servers(context['business_context'], context['node_ip']):
            actor = Actor(context, private / 'actor'); before = actor.start()
            verify_source_manifest(context['baseline_sourcebuild'], before['source_manifest'])
            evidence('old-source-manifest.json', before['source_manifest'])
            evidence('old-dockerfile-builds.json', {'actual_builds': before['dockerfile_builds']})
            handlers = observe_old_handlers(context, before)
            evidence('old-handler-closure.json', handlers)
            actor.request('seal-handlers', observation=handlers)
            # The outer driver has already inspected this unique internal
            # network/no-published-port carrier. Probe its real app Pod; this
            # module never installs or modifies host/inner firewall rules.
            import network_probe
            evidence('old-workload-network.json', network_probe.run(kc, before['old_app']))
            context['set_harness_writes'] = lambda blocked, owner: actor.request('set-writes', blocked=blocked, gate_owner=owner)
            context['known_work_observer'] = lambda: actor.request('known-work')
            context['app_observer'] = lambda: actor.request('observe-app')
            context['baseline_install_receipt'] = {'path': str(installed), 'sha256': runtime.file_sha(installed)}
            context['original_chart'] = {'path': str(Path(context['materials']['baseline_folder']) / 'offline-packages/rainbond.tgz'),
                                        'sha256': runtime.file_sha(Path(context['materials']['baseline_folder']) / 'offline-packages/rainbond.tgz')}
            values = runtime.command(['sudo', '-n', 'helm', 'get', 'values', 'rainbond', '-n', 'rbd-system', '--kubeconfig', runtime.KUBECONFIG, '--all', '-o', 'json'])
            values_path = private / 'original-values.json'; write(values_path, json.loads(values))
            context['original_values'] = {'path': str(values_path), 'sha256': runtime.file_sha(values_path)}
            context['registry_observer'] = lambda: registry_observer(context, actor)
            context['set_harness_writes'](True, context['owner'])
            known = validate_known_work(context['known_work_observer']()); evidence('old-known-work.json', known)
            result['old_work_completed'] = True
            retain('old-work-complete'); context['set_harness_writes'](False, context['owner'])
            stage = 'private-original-restore-point'
            import restore_journey
            restore_point = restore_journey.capture_restore_point(context)
            if isinstance(restore_point, dict): evidence('original-restore-point-blocked.json', restore_point)
            require(isinstance(restore_point, restore_journey.PrivateRestorePoint), 'recoverable original database and source-spec snapshot required before migration')
            context['restore_point'] = restore_point
            stage = 'current-candidate-image-import'
            current_folder = Path(context['materials']['current_folder'])
            current = runtime.package_metadata(current_folder, arch, expected)
            name = 'offline-packages/rainbond-images-' + arch + '.tar.zst'
            archives = [row for row in current['assets'] if row['name'] == name]
            require(len(archives) == 1, 'one bound current native platform/build image archive required')
            import_archives([{'path': str(current_folder / name), 'sha256': archives[0]['sha256'], 'size': archives[0]['bytes']}])
            stage = 'canonical-four-role-upgrade'
            actor.request('upgrade-four', targets=bound['targets'])
            for component in ROLES:
                kind = 'daemonset' if component == 'rbd-chaos' else 'deployment'
                kc('-n', 'rbd-system', 'rollout', 'status', kind + '/' + component, '--timeout=900s')
            deadline = time.monotonic() + 900
            while True:
                mq_retention.verify(original_mq, mq_retention.capture(kc, SCOPE))
                try:
                    targets = verify_native_platform(kc, expected['platform_images'], arch, bound['targets']); break
                except (ValueError, KeyError, StopIteration):
                    require(time.monotonic() < deadline, 'actual four target rollout did not complete')
                    time.sleep(2)
            candidate_version = runtime.http_json('http://' + context['node_ip'] + ':7070/console/config/info')['data']['bean']['version']['value']
            require(candidate_version.startswith(expected['version']), 'candidate Console did not actually serve its target version')
            retain('four-role-upgraded'); evidence('candidate-four-targets.json', {'actual_targets': targets, 'entrypoints_sha256': bound['sha256']})
            routes = retained_broker_routes(context, original_mq, expected['source_commits']['rainbond'])
            require(routes['mq_service_uid'] == original_routes['mq_service_uid'], 'ordinary migration replaced the MQ service')
            evidence('mq-candidate-routes.json', routes)
            stage = 'retained-mq-capability-configuration'
            require(hasattr(host, 'configure_retained_capability'), 'reviewed retained-MQ two-phase host wrapper required')
            context['set_harness_writes'](True, context['owner'])
            journey = build_host_journey(context, actor, before, original_mq, baseline, installed)
            configured = configure_capability(context, bound, journey, host)
            retain('capability-configured'); verify_native_platform(kc, expected['platform_images'], arch, bound['targets'])
            evidence('capability-configured.json', configured)
            context['set_harness_writes'](False, context['owner'])
            stage = 'candidate-business-through-original-mq'
            globals = business.resolve_buildkit_configuration(runtime.KUBECONFIG, arch, expected['source_commits']['rainbond'])
            after = actor.request('candidate-business', buildkit_config=globals)
            require(after.get('original_service_id_preserved') is True and after.get('original_pvc_watermark_preserved') is True
                    and after.get('new_request_completed') is True, 'real new candidate work and original application data required')
            retain('new-business-complete'); evidence('candidate-business.json', after)
            handlers = observe_old_handlers(context, {'accepted_work':[after['new_accepted']], 'completed_work':[after['new_completed']]}, phase='candidate')
            evidence('candidate-handler-closure.json', handlers)
            actor.request('seal-handlers', observation=handlers)
            evidence('candidate-workload-network.json', network_probe.run(kc, after['current_app']))
            routes = retained_broker_routes(context, original_mq, expected['source_commits']['rainbond'])
            require(routes['mq_service_uid'] == original_routes['mq_service_uid'], 'new source business did not use the original broker entry')
            evidence('mq-new-business-routes.json', routes)
            result['old_mq_new_business_compatible'] = True
            stage = 'controlled-original-restore'
            restored = restore_journey.restore_and_verify(context, restore_point)
            require(restored.get('rollback_passed') is True, 'original four-role/database restore must actually pass')
            retain('restored'); evidence('controlled-restore.json', restored)
            result.update(scenario_ready=True, upgrade_passed=True, rollback_passed=True, source_legacy_work_completed=True,
                          original_app_data_preserved=True, original_mq_process_retained=True,
                          mq_process_retained=True, network_isolated=True, cold_cache=True,
                          baseline_lock_sha256=baseline['sha256'], entrypoints_sha256=bound['sha256'],
                          scope='disposable-official612-owned-workload')
    except Exception as error:
        result.update(blocked_stage=stage, blocked_reason=str(error) if isinstance(error, ControlledBlocked) else
                      'controlled612 stage incomplete; private data and raw diagnostics withheld')
    finally:
        if actor is not None:
            try: actor.close()
            except Exception: result.update(actor_cleanup_completed=False, scenario_ready=False)
        if output_created: evidence('legacy-journey-result.json', result)
    return result


def run(folder, architecture, expected, output, *, environment=None, assets=None, entrypoints=None, business_context=None, ownership=None):
    """The seven-key driver dispatch adapter; no outer container is created here."""
    import acceptance_receipt
    env = dict(os.environ) if environment is None else dict(environment)
    producer = acceptance_receipt.identity(env)
    context = {'architecture': architecture, 'expected': expected, 'environment': env, 'output': str(output),
               'assets': assets or {}, 'materials': (assets or {}).get('materialized', {}),
               'entrypoints': entrypoints, 'business_context': business_context or {}, 'ownership': ownership or {},
               'private_root': (business_context or {}).get('private_root'), 'producer': producer}
    if isinstance(ownership, dict):
        context['owner'] = ownership.get('scope_owner') or ownership.get('owner')
    if expected.get('execution_scenario') != 'controlled-official612':
        return {'schema_version': 1, 'kind': 'rainbond-controlled612-first-migration', 'scenario': 'controlled-official612',
                **{key: copy.deepcopy(expected[key]) for key in BINDINGS if key in expected},
                'scenario_ready': False, 'producer': producer, 'platform_deployed': False, 'upgrade_passed': False, 'rollback_passed': False,
                'network_isolated': False, 'cold_cache': False, 'old_work_completed': False,
                'old_mq_new_business_compatible': False, 'mq_process_retained': False, 'evidence_paths': [],
                'blocked_stage': 'driver-scenario', 'blocked_reason': 'only the controlled-official612 execution scenario is supported',
                'legacy_claims': dict.fromkeys(CLAIMS, False), 'network_isolation_basis': 'docker_internal+readonly_pod_probes',
                **dict.fromkeys(CLAIMS, False)}
    materials = context['materials']
    if materials.get('current_folder') != str(folder):
        # Do not silently materialize/install an unrelated input directory.
        context['materials'] = {}
    return run_legacy(context)


def build_host_journey(context, actor, before, original_mq, baseline, installed):
    """The raw facts remain separately referenced; no old-queue observation exists."""
    require(hasattr(context['host'], 'validate_retained_612_journey'), 'controlled host journey validator required')
    source = actor.request('journey-facts')
    cluster_uid, owner = context['ownership']['cluster_uid'], context['owner']
    for name in ('admission', 'accepted_work', 'completed_work'):
        require(isinstance(source.get(name), dict) and source[name].get('cluster_uid') == cluster_uid
                and source[name].get('scope_owner') == owner, 'actual finite-work observations belong to another actor or cluster')
    admission, accepted = source['admission'], source['accepted_work']
    rows = accepted.get('requests'); sealed = accepted.get('sealed_at_ms')
    require(isinstance(rows, list) and rows and type(sealed) is int and sealed > 0
            and sealed == admission.get('sealed_at_ms') and all(type(row.get('submitted_at_ms')) is int
                and 0 < row['submitted_at_ms'] <= sealed for row in rows),
            'original accepted ledger must seal after its last actual request')
    sourcebuild = context['baseline_sourcebuild']
    profile_path = runtime.independent_file(sourcebuild['receipt_path'], sourcebuild['receipt_sha256'])
    require(profile_path.stat().st_size <= MAX_JSON, 'bounded original sourcebuild receipt required')
    profile_body = profile_path.read_bytes()
    require(json.loads(profile_body) == sourcebuild['original_profile'], 'original sourcebuild receipt and verified profile differ')
    expected = context['expected']
    binding = {'acceptance_producer': copy.deepcopy(context['producer']), 'actor': owner, 'architecture': context['architecture'],
        'cluster_uid': cluster_uid, 'rbd_system_uid': context['ownership']['rbd_system_uid'],
        'candidate_core_sha': expected['source_commits']['rainbond'],
        **{key: copy.deepcopy(expected[key]) for key in ('candidate_producer', 'producer_file_sha256',
                 'cnb_manifest_sha256', 'lock_sha256', 'entrypoints_sha256')},
        'baseline_lock_sha256': baseline['sha256'], 'baseline_install_receipt_sha256': runtime.file_sha(installed),
        'baseline_sourcebuild_receipt_sha256': sourcebuild['receipt_sha256']}
    binding_sha = mq_retention.canonical_sha(binding)
    context['register_evidence']('journey-actor-facts.json', source)
    context['register_evidence']('journey-driver-inspection.json', context['ownership'])
    projected = {'ownership': {key: copy.deepcopy(context['ownership'][key]) for key in ('owner', 'run_id', 'run_attempt',
        'container_id', 'network_id', 'internal_network', 'published_ports', 'actor_container_ids', 'inner_namespaces', 'outer_namespaces')},
        'admission': retained_admission(context, source),
        'accepted_work': {key: copy.deepcopy(accepted[key]) for key in ('cluster_uid', 'scope_owner', 'requests', 'sealed_at_ms')},
        'completed_work': retained_completed_work(context, source, before), 'mq_before': original_mq}
    refs = {}
    for name, value in projected.items():
        envelope = {'schema_version': 1, 'kind': 'rainbond-retained-612-' + name,
                    'source': 'trusted-disposable-runtime/v1', 'binding_sha256': binding_sha,
                    'observed_at': int(time.time()), 'facts': value}
        path = context['register_evidence']('journey-' + name + '.json', envelope)
        refs[name] = _reference_for(path)
    original = context['register_original_evidence']('journey-sourcebuild-receipt.json', profile_body)
    source_ref = _reference_for(original)
    journey = {'schema_version': 1, 'kind': 'rainbond-official612-retained-mq-journey', 'scope': 'disposable-official612-owned-workload',
               'binding': binding, 'raw_refs': refs, 'baseline_sourcebuild_ref': source_ref, 'sealed_at_ms': sealed, **dict.fromkeys(CLAIMS, False)}
    context['retained_expected'] = {**expected, **binding, 'baseline_sourcebuild_profile': copy.deepcopy(sourcebuild['original_profile']),
                                    'observation_root': str(Path(context['output']).absolute())}
    validated = context['host'].validate_retained_612_journey(journey, expected=context['retained_expected'],
        observation_reader=lambda ref: read_observation(context, ref))
    require(isinstance(validated, dict) and validated.get('binding_sha256') == binding_sha
            and validated.get('binding') == binding and type(validated.get('known_work_completed')) is int
            and validated['known_work_completed'] > 0, 'source-bound host must validate the actual old-work journey')
    context['retained_validation'] = validated
    context['retained_actor'] = actor
    context['register_evidence']('retained-612-journey.json', journey)
    return journey


def configure_capability(context, bound, journey, host):
    materials, private = context['materials'], Path(context['private_root'])
    require(hasattr(host, 'configure_retained_capability') and hasattr(host, 'derive_retained_mq_values')
            and isinstance(context.get('retained_validation'), dict)
            and context['retained_validation'].get('binding') == journey['binding'],
            'the source-bound host must validate this exact journey before configuration')
    import retained_live
    inputs = runtime.prepare_capability_inputs(context['kc'], context['assets'], context['expected'],
        context['architecture'], bound, private)
    blueprint = inputs['blueprint']
    source = runtime.independent_file(materials['bootstrap_blueprint'], materials['bootstrap_blueprint_sha256'])
    require(read(source) == blueprint and inputs['preparation']['bootstrap_blueprint_sha256'] == materials['bootstrap_blueprint_sha256'],
            'validated full blueprint differs from its original immutable bytes')
    context['register_evidence']('capability-input-preparation.json', inputs['preparation'])
    original = runtime.independent_file(context['original_values']['path'], context['original_values']['sha256'])
    original_values = read(original)
    live = retained_live.capture_retained_live(context['kc'], context['expected'], context['architecture'])
    phase_paths = {}
    for phase in (1, 2):
        values = host.derive_retained_mq_values(blueprint, original_values, live, phase, scope='legacy-official612')
        path = private / ('retained-phase'+str(phase)+'-values.json')
        write(path, values)
        phase_paths['phase'+str(phase)+'_values'] = str(path)
        phase_paths['phase'+str(phase)+'_values_sha256'] = runtime.file_sha(path)
    context['register_evidence']('capability-private-input-bindings.json', {
        'schema_version': 1, 'kind': 'rainbond-retained-private-input-bindings',
        'bootstrap_blueprint_sha256': materials['bootstrap_blueprint_sha256'],
        'original_values_sha256': context['original_values']['sha256'],
        'live_input_sha256': mq_retention.canonical_sha(live),
        **{key: value for key, value in phase_paths.items() if key.endswith('_sha256')}})
    def admission():
        return retained_admission(context, context['retained_actor'].request('journey-facts'))
    original_mq = json.loads(read_observation(context, journey['raw_refs']['mq_before']))['facts']
    observe = retained_live.make_retained_observer(context['kc'], context['expected'], context['architecture'],
        'legacy-official612', live, original_mq, admission=admission)
    def runner(argv, **kwargs):
        require(argv and argv[0] in ('helm', 'kubectl') and not kwargs.get('shell'), 'only the reviewed host commands are permitted')
        if argv[0] == 'helm':
            require(len(argv) > 1 and argv[1] != 'install' and '--install' not in argv,
                    'capability is a native Helm upgrade; install fallback is forbidden')
            if argv[1] == 'template': require('--is-upgrade' in argv, 'operator/full capability renders must use actual upgrade semantics')
        executable = runtime.KUBECTL if argv[0] == 'kubectl' else 'helm'
        return subprocess.run(['sudo', '-n', executable, *map(str, argv[1:])], **kwargs)
    expected = {**context['retained_expected'], 'platform_proof': context['expected'].get('platform_proof'),
        'public_trust_sha256': inputs['preparation']['public_trust_source_sha256'],
        'bootstrap_blueprint_sha256': materials['bootstrap_blueprint_sha256'], 'chart_sha256': bound['chart_sha256']}
    configured = host.configure_retained_capability(bound['chart'], bound['chart_sha256'],
        context['original_values']['path'], context['original_values']['sha256'],
        blueprint=blueprint, blueprint_sha256=materials['bootstrap_blueprint_sha256'], **phase_paths,
        kubeconfig=context['kubeconfig'], journey=journey, current=None, expected=expected,
        observation_reader=lambda ref: read_observation(context, ref), observe=observe, runner=runner, scope='legacy-official612')
    require(isinstance(configured, dict) and configured.get('configured') is True,
            'the actual two-phase host configuration did not complete')
    ready = runtime.verify_capability_inputs(context['kc'], inputs, context['expected'])
    require(ready.get('ready_for_package_api') is True, 'actual package PVC, trust and API mount must become Ready')
    context['register_evidence']('capability-input-readiness.json', ready)
    return configured

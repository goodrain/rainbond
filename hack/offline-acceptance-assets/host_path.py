#!/usr/bin/env python3
"""Use ROI, Helm and the existing offline API on an isolated acceptance host.

This helper never treats an HTTP 202 or a successful Helm process as a passed
installation/upgrade. Runtime owners must collect Pod imageID and business proof.
"""
import argparse
import copy
import hashlib
import ipaddress
import importlib.util
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess
import sys
import tempfile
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



# This bounded acceptance scope is separate from the unsupported legacy drain.
RETAINED_BINDING_FIELDS = ('acceptance_producer', 'actor', 'architecture', 'cluster_uid', 'rbd_system_uid',
    'candidate_core_sha', 'candidate_producer', 'producer_file_sha256', 'cnb_manifest_sha256',
    'lock_sha256', 'entrypoints_sha256', 'baseline_lock_sha256', 'baseline_install_receipt_sha256',
    'baseline_sourcebuild_receipt_sha256')
RETAINED_CLAIMS = ('unknown_queues_observed', 'legacy_mq_empty_claimed', 'old_messages_new_freeze_claimed')
RETAINED_RAW_KINDS = ('ownership', 'admission', 'accepted_work', 'completed_work', 'mq_before')
RETAINED_ACCEPTED_FIELDS = ('event_id', 'service_id', 'build_version', 'request_kind', 'source_commit', 'submitted_at_ms')


def _retained_exact(value, fields):
    require(isinstance(value, dict) and set(value) == set(fields), 'bounded journey fields differ')


def _retained_text(value):
    return isinstance(value, str) and 0 < len(value) <= 4096 and not any(ord(c) < 33 for c in value)


def _retained_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _retained_image_digest(value):
    """Read a native/config digest from actual CRI imageID syntax only."""
    require(isinstance(value, str) and value and not any(ord(char) <= 32 for char in value),
            'actual runtime image identity required')
    if '://' in value:
        runtime, value = value.split('://', 1)
        require(runtime in ('containerd', 'docker', 'docker-pullable', 'cri-o'), 'unsupported runtime image identity')
    match = re.fullmatch(r'(?:[^\s@?#\\]+/[^\s@?#\\]+@)?(sha256:[a-f0-9]{64})', value)
    require(match is not None, 'actual runtime image digest required')
    return match.group(1)


def _retained_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _retained_json(raw):
    def reject_constant(_value):
        raise ValueError('non-finite journey number')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'duplicate journey field rejected')
            result[key] = value
        return result
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA, 'bounded raw journey bytes required')
    try:
        value = json.loads(raw, object_pairs_hook=unique,
                           parse_constant=reject_constant)
    except Exception:
        raise ValueError('invalid bounded observation JSON') from None
    require(isinstance(value, dict), 'raw journey object required')
    return value


def _load_retained_mq_verifier():
    # This verifier belongs to acceptance; its real source must be part of the
    # combined candidate. Never install a substitute verifier or infer retention.
    path = regular(Path(__file__).absolute().parents[1] / 'upgrade-validation/mq_retention.py')
    spec = importlib.util.spec_from_file_location('_rainbond_retained_mq_verifier', path)
    require(spec is not None and spec.loader is not None, 'actual MQ retention verifier unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _retained_mq(value, verifier):
    verifier.validate_snapshot(value)
    return value


def _retained_key(row):
    require(isinstance(row, dict) and all(_retained_text(row.get(k)) for k in ('event_id', 'service_id', 'build_version')),
            'actual event, service and build version required')
    return tuple(row[k] for k in ('event_id', 'service_id', 'build_version'))


def _retained_rows(rows):
    require(isinstance(rows, list) and 0 < len(rows) <= 256, 'nonempty finite accepted work inventory required')
    result = {_retained_key(row): row for row in rows}
    require(len(result) == len(rows), 'duplicate accepted work identity rejected')
    return result


def _retained_admission(value, actor, cluster_uid):
    _retained_exact(value, ('cluster_uid', 'scope_owner', 'old_source_window_closed',
        'new_legacy_requests_allowed', 'actor_writes_blocked', 'old_user_actions',
        'source_handlers', 'build_jobs', 'sealed_at_ms', *RETAINED_CLAIMS))
    require(value['scope_owner'] == actor and value['cluster_uid'] == cluster_uid
            and value['old_source_window_closed'] is True and value['new_legacy_requests_allowed'] is False
            and value['actor_writes_blocked'] is True and type(value['sealed_at_ms']) is int
            and value['sealed_at_ms'] > 0 and all(value[k] is False for k in RETAINED_CLAIMS),
            'actual harness writer gate and bounded claims required')
    actions = value['old_user_actions']
    require(isinstance(actions, list) and actions, 'actual closed harness actions required')
    for action in actions:
        _retained_exact(action, ('method', 'path', 'status', 'started_at_ms', 'finished_at_ms', 'closed'))
        require(action['closed'] is True and action['method'] in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS')
                and _retained_text(action['path']) and type(action['status']) is int and 100 <= action['status'] <= 599
                and type(action['started_at_ms']) is int and type(action['finished_at_ms']) is int
                and 0 < action['started_at_ms'] <= action['finished_at_ms'], 'harness action is not terminal')
    handlers = value['source_handlers']; jobs = value['build_jobs']
    _retained_exact(handlers, ('active', 'completed_request_ids'))
    _retained_exact(jobs, ('active_uids', 'completed_uids'))
    require(type(handlers['active']) is int and handlers['active'] == 0 and jobs['active_uids'] == []
            and isinstance(handlers['completed_request_ids'], list) and isinstance(jobs['completed_uids'], list),
            'known harness handlers or Jobs remain active')
    return value


def _retained_ref(reference, root, reader):
    _retained_exact(reference, ('path', 'sha256', 'size'))
    require(type(reference['size']) is int and 0 < reference['size'] <= MAX_METADATA
            and isinstance(reference['path'], str) and Path(reference['path']).is_absolute()
            and '..' not in Path(reference['path']).parts, 'bounded absolute inner observation required')
    path = fixed(reference['path'], reference['sha256'])
    require(root in path.parents and path.stat().st_size == reference['size'], 'observation lies outside trusted inner root or size differs')
    try:
        body = reader(reference)
    except Exception:
        raise ValueError('trusted observation reader failed') from None
    require(isinstance(body, bytes) and len(body) == reference['size'], 'original observation size differs')
    path = fixed(path, reference['sha256'])
    require(path.stat().st_size == reference['size'] and body == path.read_bytes()
            and hashlib.sha256(body).hexdigest() == reference['sha256'], 'original observation bytes differ')
    return body


def _retained_sourcebuild(journey, expected, root, reader):
    reference = journey['baseline_sourcebuild_ref']
    require(reference.get('sha256') == journey['binding']['baseline_sourcebuild_receipt_sha256'],
            'original baseline source-build receipt hash differs')
    profile = _retained_json(_retained_ref(reference, root, reader))
    require(profile == expected['baseline_sourcebuild_profile'] and type(profile.get('schema_version')) is int
            and profile['schema_version'] == 1 and profile.get('kind') == 'rainbond-official612-sourcebuild-materials'
            and profile.get('complete') is True and profile.get('core_commit') == 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
            and profile.get('architecture') == journey['binding']['architecture']
            and _retained_sha(profile.get('folder_inventory_sha256')),
            'complete verified original baseline source-build materials required')
    images = profile.get('images')
    require(profile.get('strategy') == 'dockerfile' and profile.get('sdk_inventory_sha256') is None
            and isinstance(images, dict) and set(images) == {'buildkit', 'app-base'}
            and isinstance(profile.get('archives'), list) and profile['archives']
            and isinstance(profile.get('recipe'), dict), 'verified Dockerfile baseline source profile required')
    for role, image in images.items():
        _retained_exact(image, ('reference', 'native_manifest_digest', 'config_digest',
                               *(['configured_reference'] if role == 'buildkit' else [])))
        require(isinstance(image['reference'], str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image['reference'])
                and all(isinstance(image[k], str) and re.fullmatch(r'sha256:[a-f0-9]{64}', image[k])
                        for k in ('native_manifest_digest', 'config_digest')), 'original immutable native image provenance required')
    require(images['buildkit']['configured_reference'] == 'registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0',
            'official612 BuildKit source differs')
    recipe = profile['recipe']
    _retained_exact(recipe, ('template_path', 'template_sha256', 'app_base_reference', 'original_dockerfile_sha256'))
    require(recipe['template_path'] == 'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in'
            and recipe['template_sha256'] == 'aed3dbceb1a3397aadc13e18aad66b358d9655df3cf49071ca9d2eb08ce6a9af'
            and recipe['app_base_reference'] == images['app-base']['reference']
            and _retained_sha(recipe['original_dockerfile_sha256']), 'reviewed original Dockerfile recipe differs')
    return profile


def _retained_recipe_template(profile):
    path = Path(__file__).absolute().parents[2] / profile['recipe']['template_path']
    raw = fixed(path, profile['recipe']['template_sha256']).read_bytes()
    require(len(raw) <= MAX_METADATA and raw.count(b'@@APP_BASE@@') == 1,
            'actual reviewed source recipe template unavailable')
    return raw


def _retained_source_manifest(reference, profile, root, reader):
    manifest = _retained_json(_retained_ref(reference, root, reader))
    recipe = manifest.get('recipe')
    require(isinstance(recipe, dict) and all(recipe.get(k) == value for k, value in profile['recipe'].items())
            and recipe.get('same_native_manifest_digest') is True
            and recipe.get('native_manifest_digest') == profile['images']['app-base']['native_manifest_digest'],
            'actual source recipe or native base relocation differs')
    alias = recipe.get('build_base_reference')
    require(isinstance(alias, str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', alias)
            and alias.split('@')[-1] == recipe['native_manifest_digest'], 'actual internal base must retain its native manifest')
    template = _retained_recipe_template(profile)
    original = template.replace(b'@@APP_BASE@@', profile['images']['app-base']['reference'].encode('ascii'))
    generated = template.replace(b'@@APP_BASE@@', alias.encode('ascii'))
    require(b'@@' not in original and b'@@' not in generated
            and hashlib.sha256(original).hexdigest() == profile['recipe']['original_dockerfile_sha256']
            and hashlib.sha256(generated).hexdigest() == recipe.get('generated_dockerfile_sha256')
            and manifest.get('source_files', {}).get('Dockerfile') == recipe['generated_dockerfile_sha256']
            and isinstance(manifest.get('source_commit'), str) and re.fullmatch('[a-f0-9]{40}', manifest['source_commit']),
            'original and generated Dockerfile bytes or actual source commit differ')
    return manifest


def _retained_roles(roles, profile, root, reader, *, build_pods, source_commit=None):
    require(isinstance(roles, dict) and roles and set(roles) <= set(profile['images']),
            'actual old workload role provenance required')
    for role, actual in roles.items():
        _retained_exact(actual, ('native_manifest_digest', 'config_digest', 'basis', 'evidence_ref'))
        allowed = {'buildkit-pod'} if role == 'buildkit' else {'dockerfile-from'}
        require(actual['basis'] in allowed
                and all(actual[k] == profile['images'][role][k] for k in ('native_manifest_digest', 'config_digest')),
                'actual old Job role differs from original baseline native provenance')
        raw = _retained_json(_retained_ref(actual['evidence_ref'], root, reader))
        require(raw.get('role') == role and raw.get('reference') == profile['images'][role]['reference']
                and all(raw.get(k) == actual[k] for k in ('native_manifest_digest', 'config_digest')),
                'original raw execution role provenance differs')
        require(isinstance(raw.get('source_manifest_ref'), dict), 'original executed source manifest reference required')
        manifest = _retained_source_manifest(raw['source_manifest_ref'], profile, root, reader)
        require(source_commit is None or manifest['source_commit'] == source_commit,
                'actual executed source commit differs from accepted request')
        if role == 'buildkit':
            require(raw.get('pod_uid') in build_pods and _retained_text(raw.get('job_uid'))
                    and _retained_image_digest(raw.get('image_id')) in (actual['native_manifest_digest'], actual['config_digest'])
                    and _retained_text(raw.get('container_id')), 'actual old executor Pod identity required')
        else:
            require(raw.get('dockerfile_sha256') == manifest['recipe']['generated_dockerfile_sha256']
                    and raw.get('original_dockerfile_sha256') == profile['recipe']['original_dockerfile_sha256']
                    and raw.get('build_base_reference') == manifest['recipe']['build_base_reference'],
                    'actual app-base recipe evidence differs')
    require('buildkit' in roles, 'real old execution role required; metadata-only roles cannot authorize transition')


def _retained_ownership(value, binding):
    _retained_exact(value, ('owner', 'run_id', 'run_attempt', 'container_id', 'network_id',
        'internal_network', 'published_ports', 'actor_container_ids', 'inner_namespaces', 'outer_namespaces'))
    producer = binding['acceptance_producer']
    require(all(type(value[key]) is int and value[key] > 0 for key in ('run_id', 'run_attempt'))
            and value['owner'] == binding['actor'] and value['run_id'] == producer['run_id']
            and value['run_attempt'] == producer['attempt'] and value['internal_network'] is True
            and value['published_ports'] == [] and _retained_text(value['container_id'])
            and _retained_text(value['network_id']) and value['actor_container_ids'] == [value['container_id']],
            'actual single harness actor and internal network required')
    for key in ('inner_namespaces', 'outer_namespaces'):
        _retained_exact(value[key], ('net', 'pid', 'mnt', 'cgroup'))
    require(all(_retained_text(value['inner_namespaces'][key]) and _retained_text(value['outer_namespaces'][key])
                and value['inner_namespaces'][key] != value['outer_namespaces'][key]
                for key in ('net', 'pid', 'mnt', 'cgroup')), 'actual isolated namespace identities required')


def validate_retained_612_journey(journey, *, expected, observation_reader, now=None):
    """Close only the enumerated harness work. This never proves MQ emptiness."""
    now = time.time() if now is None else now
    require(isinstance(journey, dict) and isinstance(journey.get('baseline_sourcebuild_ref'), dict)
            and isinstance(expected.get('baseline_sourcebuild_profile'), dict),
            'verified baseline source-build materials unavailable; transition blocked')
    _retained_exact(journey, ('schema_version', 'kind', 'scope', 'binding', 'raw_refs',
                             'baseline_sourcebuild_ref', 'sealed_at_ms', *RETAINED_CLAIMS))
    require(type(journey['schema_version']) is int and journey['schema_version'] == 1
            and journey['kind'] == 'rainbond-official612-retained-mq-journey'
            and journey['scope'] == 'disposable-official612-owned-workload'
            and all(journey[k] is False for k in RETAINED_CLAIMS), 'unsupported retained journey scope or claim')
    binding = journey['binding']; _retained_exact(binding, RETAINED_BINDING_FIELDS)
    require(all(k in expected and binding[k] == expected[k] for k in RETAINED_BINDING_FIELDS),
            'journey differs from actual baseline, candidate or isolated run')
    require(binding['architecture'] in ('amd64', 'arm64') and _retained_text(binding['cluster_uid'])
            and _retained_text(binding['rbd_system_uid']) and binding['cluster_uid'] != binding['rbd_system_uid']
            and isinstance(binding['candidate_core_sha'], str) and re.fullmatch('[a-f0-9]{40}', binding['candidate_core_sha'])
            and all(_retained_sha(binding[k]) for k in RETAINED_BINDING_FIELDS if k.endswith('sha256')),
            'complete independent namespace and candidate bindings required')
    for key, workflow in (('acceptance_producer', 'release-613-acceptance.yml'), ('candidate_producer', 'release.yml')):
        producer = binding[key]
        _retained_exact(producer, ('repository', 'run_id', 'attempt', 'source_sha', 'workflow_path'))
        require(producer['repository'] == 'goodrain/rainbond' and producer['source_sha'] == binding['candidate_core_sha']
                and producer['workflow_path'] == '.github/workflows/' + workflow
                and all(type(producer[k]) is int and producer[k] > 0 for k in ('run_id', 'attempt')),
                'official candidate and dedicated acceptance producer required')
    producer = binding['acceptance_producer']
    require(isinstance(binding['actor'], str) and re.fullmatch(
        'rbacc' + str(producer['run_id']) + 'a' + str(producer['attempt']) + '-[a-f0-9]{12}', binding['actor']),
        'actual full acceptance actor differs')
    root = Path(expected['observation_root']).absolute()
    require(root.is_dir() and '..' not in root.parts and not any(p.is_symlink() for p in (root, *root.parents))
            and callable(observation_reader), 'trusted inner observation root and reader required')
    binding_sha = hashlib.sha256(_retained_canonical(binding)).hexdigest()
    sourcebuild = _retained_sourcebuild(journey, expected, root, observation_reader)
    _retained_exact(journey['raw_refs'], RETAINED_RAW_KINDS)
    facts = {}; observed = {}
    for kind, reference in journey['raw_refs'].items():
        raw = _retained_json(_retained_ref(reference, root, observation_reader))
        _retained_exact(raw, ('schema_version', 'kind', 'source', 'binding_sha256', 'observed_at', 'facts'))
        require(type(raw['schema_version']) is int and raw['schema_version'] == 1
                and raw['kind'] == 'rainbond-retained-612-' + kind
                and raw['source'] == 'trusted-disposable-runtime/v1' and raw['binding_sha256'] == binding_sha
                and type(raw['observed_at']) is int and 0 < raw['observed_at'] <= now,
                'original journey observation binding differs')
        facts[kind] = raw['facts']; observed[kind] = raw['observed_at'] * 1000
    _retained_ownership(facts['ownership'], binding)
    admission = _retained_admission(facts['admission'], binding['actor'], binding['cluster_uid'])
    sealed = journey['sealed_at_ms']
    require(type(sealed) is int and 0 < sealed <= now * 1000
            and sealed == admission['sealed_at_ms'] == facts['accepted_work'].get('sealed_at_ms')
            and all(row['finished_at_ms'] <= sealed for row in admission['old_user_actions']
                    if row['method'] in ('POST', 'PUT', 'PATCH', 'DELETE'))
            and observed['admission'] + 999 >= sealed and observed['accepted_work'] + 999 >= sealed
            and max(row['finished_at_ms'] for row in admission['old_user_actions']) <= observed['admission'] + 999,
            'accepted inventory must be sealed after actual writer closure')
    for name in ('accepted_work', 'completed_work'):
        require(facts[name].get('cluster_uid') == binding['cluster_uid']
                and facts[name].get('scope_owner') == binding['actor'], 'work ledger scope differs')
    _retained_exact(facts['accepted_work'], ('cluster_uid', 'scope_owner', 'requests', 'sealed_at_ms'))
    _retained_exact(facts['completed_work'], ('cluster_uid', 'scope_owner', 'requests', 'build_jobs', 'old_consumers'))
    accepted = _retained_rows(facts['accepted_work']['requests'])
    completed = _retained_rows(facts['completed_work']['requests'])
    require(set(accepted) == set(completed), 'accepted and independently completed old work differ')
    jobs = facts['completed_work']['build_jobs']; consumers = facts['completed_work']['old_consumers']
    require(isinstance(jobs, list) and jobs and isinstance(consumers, list) and consumers,
            'actual old consumers and completed build Jobs required')
    job_by_uid = {}
    for job in jobs:
        _retained_exact(job, ('uid', 'build_pod_uids', 'succeeded', 'completed_at_ms', 'roles_used', 'consumer_uid',
                             *(['resource_kind'] if 'resource_kind' in job else [])))
        require(_retained_text(job['uid']) and job['uid'] not in job_by_uid and job['succeeded'] is True
                and type(job['completed_at_ms']) is int and 0 < job['completed_at_ms'] <= sealed
                and job['completed_at_ms'] <= observed['completed_work'] + 999
                and isinstance(job['build_pod_uids'], list) and job['build_pod_uids']
                and len(set(job['build_pod_uids'])) == len(job['build_pod_uids'])
                and all(_retained_text(p) for p in job['build_pod_uids']), 'actual terminal old Job evidence differs')
        require(job.get('resource_kind', 'Job') in ('Job', 'Pod')
                and (job.get('resource_kind') != 'Pod' or job['uid'] in job['build_pod_uids']),
                'actual old execution resource kind or Pod UID differs')
        _retained_roles(job['roles_used'], sourcebuild, root, observation_reader, build_pods=job['build_pod_uids'])
        for role in job['roles_used'].values():
            raw = _retained_json(_retained_ref(role['evidence_ref'], root, observation_reader))
            if role['basis'] == 'buildkit-pod':
                require(raw.get('job_uid') == job['uid'], 'old executor Job identity differs')
        job_by_uid[job['uid']] = job
    require(set(job_by_uid) == set(admission['build_jobs']['completed_uids']), 'closed old Job inventory is incomplete')
    consumer_uids = set()
    for consumer in consumers:
        _retained_exact(consumer, ('uid', 'imageID'))
        require(_retained_text(consumer['uid']) and _retained_text(consumer['imageID'])
                and consumer['uid'] not in consumer_uids, 'actual unique old consumer native identities required')
        consumer_uids.add(consumer['uid'])
    require({job['consumer_uid'] for job in jobs} == consumer_uids, 'old consumer closure inventory differs')
    all_pods = set(); event_ids = set()
    for key, row in accepted.items():
        _retained_exact(row, RETAINED_ACCEPTED_FIELDS)
        require(row['request_kind'] == 'source-build' and isinstance(row['source_commit'], str)
                and re.fullmatch('[a-f0-9]{40}', row['source_commit'])
                and type(row['submitted_at_ms']) is int and 0 < row['submitted_at_ms'] <= sealed,
                'actual accepted source request differs')
        done = completed[key]
        _retained_exact(done, ('event_id', 'service_id', 'build_version', 'actual_deploy_version', 'status',
            'source_commit', 'submitted_at_ms', 'finished_at_ms', 'terminal_build_pod_uids',
            'actual_app_pod_uid', 'http_marker_sha256', 'roles_used'))
        require(all(done[k] == row[k] for k in ('source_commit', 'submitted_at_ms'))
                and done['actual_deploy_version'] == row['build_version'] and done['status'] == 'success'
                and type(done['finished_at_ms']) is int and row['submitted_at_ms'] <= done['finished_at_ms'] <= sealed
                and done['finished_at_ms'] <= observed['completed_work'] + 999
                and _retained_text(done['actual_app_pod_uid']) and _retained_sha(done['http_marker_sha256'])
                and isinstance(done['terminal_build_pod_uids'], list) and done['terminal_build_pod_uids']
                and all(_retained_text(p) and p not in all_pods for p in done['terminal_build_pod_uids']),
                'actual old work result, version or terminal evidence differs')
        _retained_roles(done['roles_used'], sourcebuild, root, observation_reader,
                        build_pods=done['terminal_build_pod_uids'], source_commit=row['source_commit'])
        all_pods.update(done['terminal_build_pod_uids']); event_ids.add(row['event_id'])
    require(all_pods == {p for job in jobs for p in job['build_pod_uids']}
            and event_ids == set(admission['source_handlers']['completed_request_ids']),
            'known handlers, Jobs and terminal work inventory differ')
    verifier = _load_retained_mq_verifier()
    mq = _retained_mq(facts['mq_before'], verifier)
    require(mq['namespace']['uid'] == binding['rbd_system_uid'], 'MQ namespace UID differs')
    return {'binding': dict(binding), 'binding_sha256': binding_sha, 'raw_refs': journey['raw_refs'],
            'known_work_completed': len(accepted), 'admission': admission, 'mq': mq,
            'ready': False, 'platform_deployed': False, **dict.fromkeys(RETAINED_CLAIMS, False)}


def _retained_lossless(value):
    if value is None or type(value) in (bool, str):
        return
    if type(value) in (int, float):
        require(abs(value) < 2**53 and math.isfinite(value), 'captured number is outside lossless Helm range')
        return
    if isinstance(value, list):
        for item in value:
            _retained_lossless(item)
        return
    require(isinstance(value, dict) and all(isinstance(k, str) for k in value), 'captured JSON structure required')
    for item in value.values():
        _retained_lossless(item)


def _retained_merge(original, overlay):
    result = copy.deepcopy(original)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _retained_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _retained_live_object(value, kind, name):
    require(isinstance(value, dict) and value.get('kind') == kind and isinstance(value.get('metadata'), dict),
            'actual existing retained resource required')
    metadata = value['metadata']
    require(metadata.get('name') == name and metadata.get('namespace') == 'rbd-system'
            and _retained_text(metadata.get('uid')), 'actual retained resource identity differs')
    return value


def _retained_current_image(live, key, image, *, primary, approved_references):
    """Actual current-install Pod identities, not an assertion about expected tags."""
    proof = live.get('native_images', {}).get(key, {})
    pods = live.get('component_pods', {}).get(key)
    role = {'rbd_api': 'rbd-api', 'rbd_worker': 'rbd-worker', 'rbd_chaos': 'rbd-chaos', 'rbd_app_ui': 'rainbond'}[key]
    require(proof.get('reference') == primary and isinstance(pods, list) and pods
            and (image == primary or any(isinstance(row, dict) and row.get('role') == role
                 and row.get('reference') == image and row.get('alias_of') == primary for row in approved_references)),
            'source-bound actual current native image proof required for tag-to-pin configuration')
    digests = {proof.get('native_manifest_digest'), proof.get('config_digest')}
    require(all(isinstance(d, str) and re.fullmatch('sha256:[a-f0-9]{64}', d) for d in digests), 'original native image graph required')
    for pod in pods:
        require(pod.get('metadata', {}).get('namespace') == 'rbd-system'
                and not pod['metadata'].get('deletionTimestamp') and _retained_text(pod['metadata'].get('uid')),
                'actual current native Pod identity required')
        statuses = pod.get('status', {}).get('containerStatuses', [])
        containers = pod.get('spec', {}).get('containers', [])
        named = [row for row in containers if row.get('name') == key.replace('_', '-')]
        require(len(named) == 1, 'actual current component main container required')
        matches = [s for s in statuses if isinstance(s, dict) and s.get('name') == named[0]['name']
                   and _retained_image_digest(s.get('imageID')) in digests]
        require(len(matches) == 1 and matches[0].get('ready') is True and matches[0].get('state', {}).get('running'),
                'actual current Pod does not use the source-bound candidate native image')


def derive_retained_mq_values(blueprint, original_values, live, phase, *, scope):
    """Derive private two-phase values from original values and actual resources."""
    require(scope in ('legacy-official612', 'current-candidate') and type(phase) is int and phase in (1, 2), 'unsupported retained configuration scope or phase')
    require(isinstance(blueprint, dict) and blueprint.get('schema_version') == 1
            and blueprint.get('kind') == 'rainbond-bootstrap-blueprint'
            and blueprint.get('namespace') == 'rbd-system' and blueprint.get('release') == 'rainbond'
            and isinstance(blueprint.get('values'), dict), 'complete validated bootstrap blueprint wrapper required')
    approved_references = blueprint.get('registry_refs', [])
    blueprint = blueprint['values']
    _retained_exact(blueprint, ('Cluster', 'offlineUpgrade', 'operator', 'Component', 'mqRetention'))
    _retained_exact(blueprint['Cluster'], ('installVersion',))
    _retained_exact(blueprint['operator'], ('image',))
    _retained_exact(blueprint['mqRetention'], ('enabled',))
    keys = ('rbd_api', 'rbd_worker', 'rbd_chaos', 'rbd_app_ui')
    _retained_exact(blueprint['Component'], keys)
    offline = blueprint['offlineUpgrade']
    require(isinstance(offline, dict) and {'enabled', 'existingClaim', 'runnerImage'} <= set(offline)
            and set(offline) <= {'enabled', 'existingClaim', 'runnerImage', 'registry', 'storageGi', 'storageClass'}
            and offline['enabled'] is True and _retained_text(offline['existingClaim'])
            and blueprint['mqRetention']['enabled'] is True
            and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', blueprint['Cluster']['installVersion']), 'reviewed static retained blueprint required')
    require(isinstance(original_values, dict) and isinstance(live, dict)
            and live.get('release') == 'rainbond' and live.get('namespace') == 'rbd-system'
            and _retained_text(live.get('cluster_uid')) and _retained_text(live.get('rbd_system_uid'))
            and live['cluster_uid'] != live['rbd_system_uid'], 'actual separate Kubernetes/Rainbond namespace identities required')
    _retained_lossless(blueprint); _retained_lossless(original_values)
    for reference in (blueprint['operator']['image'], offline['runnerImage']):
        require(isinstance(reference, str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', reference), 'immutable approved configuration image required')
    for key in keys:
        _retained_exact(blueprint['Component'][key], ('image',))
        image = blueprint['Component'][key]['image']
        require(isinstance(image, str) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image), 'immutable four-role target required')
        cr = _retained_live_object(live.get('components', {}).get(key), 'RbdComponent', key.replace('_', '-'))
        if cr.get('spec', {}).get('image') != image:
            require(scope == 'current-candidate', 'legacy four-role accepted image string changed')
            role = {'rbd_api': 'rbd-api', 'rbd_worker': 'rbd-worker', 'rbd_chaos': 'rbd-chaos', 'rbd_app_ui': 'rainbond'}[key]
            originals = [row['reference'] for row in approved_references if isinstance(row, dict)
                         and row.get('role') == role and row.get('alias_of') is None]
            require(len(originals) == 1, 'exact original role reference required for current tag-to-pin configuration')
            _retained_current_image(live, key, image, primary=originals[0], approved_references=approved_references)
    component = _retained_live_object(live.get('mq_component'), 'RbdComponent', 'rbd-mq')
    deployment = _retained_live_object(live.get('mq_deployment'), 'Deployment', 'rbd-mq')
    service = _retained_live_object(live.get('mq_service'), 'Service', 'rbd-mq')
    metadata = component['metadata']
    require(metadata.get('labels', {}).get('app.kubernetes.io/managed-by') == 'Helm'
            and metadata.get('annotations', {}).get('meta.helm.sh/release-name') == 'rainbond'
            and metadata.get('annotations', {}).get('meta.helm.sh/release-namespace') == 'rbd-system', 'existing exact Helm ownership required; resource adoption is forbidden')
    spec = component.get('spec'); _retained_lossless(spec)
    require(isinstance(spec, dict), 'actual original MQ raw spec required')
    containers = deployment.get('spec', {}).get('template', {}).get('spec', {}).get('containers', [])
    require(isinstance(containers, list) and all(isinstance(c, dict) for c in containers), 'actual broker containers required')
    matches = [c for c in containers if c.get('name') == 'rbd-mq']
    if not matches:
        matches = [c for c in containers if c.get('image') == spec.get('image')]
    require(len(matches) == 1 and _retained_text(matches[0].get('name')), 'one actual original broker container required')
    name = matches[0]['name']; image = matches[0].get('image'); pods = live.get('mq_pods')
    require(_retained_text(image), 'actual original broker image string required')
    require(isinstance(pods, list) and pods, 'actual original running MQ Pods required')
    for pod in pods:
        statuses = [s for s in pod.get('status', {}).get('containerStatuses', []) if s.get('name') == name]
        require(len(statuses) == 1 and statuses[0].get('ready') is True and statuses[0].get('state', {}).get('running')
                and _retained_text(statuses[0].get('containerID')) and _retained_text(statuses[0].get('imageID')),
                'original broker must actually be running')
    result = _retained_merge(original_values, blueprint)
    require(not any(e.get('name') == 'MQ_RETENTION_CONFIG' for e in result.get('operator', {}).get('env', [])), 'duplicate MQ retention environment override forbidden')
    old_version = original_values.get('Cluster', {}).get('installVersion')
    require(_retained_text(old_version), 'actual installed Cluster version required')
    result['Cluster']['installVersion'] = old_version if phase == 1 else blueprint['Cluster']['installVersion']
    result['mqRetention'] = {'enabled': True, 'componentUID': metadata['uid'], 'deploymentUID': deployment['metadata']['uid'],
        'serviceUID': service['metadata']['uid'], 'containerName': name, 'image': image,
        'componentMetadata': {k: copy.deepcopy(metadata[k]) for k in ('labels', 'annotations', 'ownerReferences', 'finalizers') if k in metadata},
        'componentSpec': copy.deepcopy(spec)}
    return result


def _retained_documents(raw):
    """Parse private render bytes without allowing duplicate keys or excerpts."""
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA, 'bounded actual Helm render required')
    try:
        import yaml
        class Loader(yaml.SafeLoader):
            pass
        def mapping(loader, node):
            loader.flatten_mapping(node)
            pairs = loader.construct_pairs(node)
            result = {}
            for key, value in pairs:
                require(isinstance(key, str) and key not in result, 'duplicate rendered field rejected')
                result[key] = value
            return result
        Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
        documents = list(yaml.load_all(raw, Loader=Loader))
        result = []
        for document in documents:
            if document is None:
                continue
            require(isinstance(document, dict), 'rendered resource must be an object')
            if document.get('kind') == 'List':
                require(isinstance(document.get('items'), list), 'rendered List items required')
                result.extend(document['items'])
            else:
                result.append(document)
        require(result and len(result) <= 2048 and all(isinstance(item, dict) for item in result),
                'nonempty bounded resource render required')
        identities = [(item.get('apiVersion'), item.get('kind'), item.get('metadata', {}).get('namespace', ''),
                       item.get('metadata', {}).get('name')) for item in result]
        require(len(identities) == len(set(identities)), 'duplicate rendered resource rejected')
        _retained_lossless(result)
        return result
    except Exception:
        raise ValueError('actual Helm render rejected; private content withheld') from None


def _retained_wire(values):
    value = values['mqRetention']
    return {'schema_version': 1, 'namespace': 'rbd-system', 'component_uid': value['componentUID'],
        'deployment_uid': value['deploymentUID'], 'service_uid': value['serviceUID'],
        'container_name': value['containerName'], 'image': value['image']}


def _retained_operator(resource, values, *, operator_name, rendered=False):
    require(resource.get('apiVersion') == 'apps/v1' and resource.get('kind') == 'Deployment'
            and resource.get('metadata', {}).get('name') == operator_name
            and resource['metadata'].get('namespace') == 'rbd-system', 'exact operator Deployment required')
    spec = resource.get('spec', {})
    strategy = spec.get('strategy', {})
    require(spec.get('replicas') == 1 and strategy.get('type') == 'Recreate'
            and strategy.get('rollingUpdate') is None
            and (not rendered or 'rollingUpdate' in strategy),
            'operator must use one Recreate replica and explicitly clear rollingUpdate')
    containers = spec.get('template', {}).get('spec', {}).get('containers')
    require(isinstance(containers, list) and len(containers) == 1 and isinstance(containers[0], dict),
            'one reviewed operator container required')
    container = containers[0]
    require(container.get('image') == values['operator']['image'], 'rendered operator image differs')
    env = container.get('env')
    require(isinstance(env, list) and all(isinstance(row, dict) and _retained_text(row.get('name')) for row in env)
            and len({row['name'] for row in env}) == len(env), 'unique actual operator environment required')
    config = [row for row in env if row['name'] == 'MQ_RETENTION_CONFIG']
    require(len(config) == 1 and set(config[0]) == {'name', 'value'} and isinstance(config[0]['value'], str),
            'actual MQ retention configuration required')
    wire = _retained_json(config[0]['value'].encode())
    _retained_exact(wire, (*_retained_wire(values), 'spec_sha256'))
    require(type(wire['schema_version']) is int and all(wire[key] == value for key, value in _retained_wire(values).items())
            and _retained_sha(wire['spec_sha256']), 'actual rendered retention identity differs')
    # This hash is computed by the pinned Chart using Helm/Go JSON encoding.
    # It is deliberately never compared to mq_retention's Python canonical hash.
    return config[0]['value']


def _retained_render(raw, values, live, *, phase, operator_name):
    resources = _retained_documents(raw)
    operator = [row for row in resources if row.get('kind') == 'Deployment'
                and row.get('metadata', {}).get('name') == operator_name]
    require(len(operator) == 1, 'exactly one operator Deployment required')
    wire = _retained_operator(operator[0], values, operator_name=operator_name, rendered=True)
    if phase == 1:
        require(len(resources) == 1, 'phase1 may render only the operator Deployment')
        return wire
    by_key = {(row.get('kind'), row.get('metadata', {}).get('name')): row for row in resources}
    require(len(by_key) == len(resources), 'ambiguous names across rendered namespaces rejected')
    original = live['mq_component']
    mq = by_key.get(('RbdComponent', 'rbd-mq'))
    require(isinstance(mq, dict) and mq.get('metadata', {}).get('namespace') == 'rbd-system'
            and mq.get('spec') == original.get('spec'), 'full render changes or omits original MQ raw spec')
    for key in ('labels', 'annotations', 'ownerReferences', 'finalizers'):
        require(mq['metadata'].get(key) == original['metadata'].get(key), 'full render changes MQ ownership')
    require(not mq['metadata'].get('deletionTimestamp'), 'rendered MQ deletion forbidden')
    for kind, key in (('Deployment', 'mq_deployment'), ('Service', 'mq_service')):
        rendered = by_key.get((kind, 'rbd-mq'))
        if rendered is not None:
            require(rendered.get('spec') == live[key].get('spec'), 'full render changes original MQ managed resource')
            for field in ('labels', 'annotations', 'ownerReferences', 'finalizers'):
                require(rendered['metadata'].get(field) == live[key]['metadata'].get(field), 'full render changes MQ managed ownership')
    for key, target in values['Component'].items():
        item = by_key.get(('RbdComponent', key.replace('_', '-')))
        require(isinstance(item, dict) and item.get('metadata', {}).get('namespace') == 'rbd-system'
                and item.get('spec', {}).get('image') == target['image'], 'full render changes or omits an accepted four-role image')
    return wire


def _retained_capture(observe, stage, scope, binding, verifier, before=None, admission=None):
    try:
        value = observe(stage, dry_run_release=None)
        fields = ('schema_version', 'kind', 'scope', 'stage', 'observed_at', 'cluster_uid', 'rbd_system_uid', 'live', 'mq', 'operator_pods')
        _retained_exact(value, (*fields, *(['admission'] if scope == 'legacy-official612' else [])))
        require(type(value['schema_version']) is int and value['schema_version'] == 1
                and value['kind'] == 'rainbond-retained-mq-host-observation' and value['stage'] == stage
                and value['scope'] == scope and type(value['observed_at']) is int
                and 0 <= time.time() - value['observed_at'] <= 60
                and all(value[key] == binding[key] for key in ('cluster_uid', 'rbd_system_uid')),
                'fresh actual host observation binding differs')
        live = value['live']
        require(isinstance(live, dict) and all(live.get(key) == binding[key] for key in ('cluster_uid', 'rbd_system_uid')),
                'actual live resources differ from bound namespace UIDs')
        verifier.validate_snapshot(value['mq'])
        require(value['mq']['namespace']['uid'] == binding['rbd_system_uid'], 'actual MQ namespace UID differs')
        snapshot = value['mq']
        for key, source, checksum, field in (('component', 'mq_component', 'spec_sha256', 'spec'),
                                          ('deployment', 'mq_deployment', 'template_sha256', 'template')):
            raw = live[source]
            original = raw.get('spec') if field == 'spec' else raw.get('spec', {}).get('template')
            require(snapshot[key]['uid'] == raw.get('metadata', {}).get('uid')
                    and snapshot[key]['generation'] == raw.get('metadata', {}).get('generation')
                    and snapshot[key][checksum] == verifier.canonical_sha(original),
                    'actual raw MQ identity or configuration differs from captured fingerprint')
        require(type(live['mq_deployment'].get('spec', {}).get('replicas')) is int
                and live['mq_deployment']['spec']['replicas'] == len(snapshot['pods'])
                and {pod.get('metadata', {}).get('uid') for pod in live['mq_pods']} == {pod['uid'] for pod in snapshot['pods']},
                'actual complete raw MQ replica inventory differs from captured fingerprint')
        for pod in live['mq_pods']:
            recorded = next(row for row in snapshot['pods'] if row['uid'] == pod['metadata']['uid'])['container']
            statuses = [row for row in pod.get('status', {}).get('containerStatuses', []) if row.get('name') == recorded['name']]
            require(len(statuses) == 1, 'actual MQ main container differs from captured fingerprint')
            actual = statuses[0]
            require(all(actual.get(source) == recorded[target] for source, target in
                    (('containerID', 'container_id'), ('imageID', 'image_id'), ('restartCount', 'restart_count'), ('ready', 'ready')))
                    and actual.get('state', {}).get('running', {}).get('startedAt') == recorded['running_started_at'],
                    'actual raw MQ process differs from captured fingerprint')
        if before is not None:
            verifier.verify(before['mq'], value['mq'])
            for key in ('mq_component', 'mq_deployment', 'mq_service'):
                old = before['live'][key]; new = live[key]
                require(new.get('spec') == old.get('spec'), 'actual MQ raw spec or template changed')
                for field in ('uid', 'generation', 'labels', 'annotations', 'ownerReferences', 'finalizers', 'deletionTimestamp'):
                    require(new.get('metadata', {}).get(field) == old.get('metadata', {}).get(field),
                            'actual MQ identity, generation or ownership changed')
        if scope == 'legacy-official612':
            _retained_admission(value['admission'], binding['actor'], binding['cluster_uid'])
            require(value['admission'] == admission, 'original harness writer gate changed')
        require(isinstance(value['operator_pods'], list) and value['operator_pods'], 'actual operator Pod inventory required')
        return copy.deepcopy(value)
    except Exception:
        raise ValueError('trusted host observation rejected; private content withheld') from None


def _retained_new_operator(after, before, values, operator_name, wire):
    old_uids = {pod.get('metadata', {}).get('uid') for pod in before['operator_pods']}
    require(None not in old_uids and len(old_uids) == len(before['operator_pods']), 'complete actual original operator Pod inventory required')
    deployment = after['live'].get('operator_deployment')
    _retained_operator(deployment, values, operator_name=operator_name)
    uid = deployment.get('metadata', {}).get('uid')
    proof = after['live'].get('native_images', {}).get('operator', {})
    require(proof.get('reference') == values['operator']['image']
            and all(isinstance(proof.get(k), str) and re.fullmatch('sha256:[a-f0-9]{64}', proof[k])
                    for k in ('native_manifest_digest', 'config_digest')), 'source-bound operator native image graph required')
    require(_retained_text(uid) and len(after['operator_pods']) == 1
            and deployment.get('status', {}).get('observedGeneration') == deployment.get('metadata', {}).get('generation')
            and type(deployment.get('metadata', {}).get('generation')) is int
            and deployment['metadata']['generation'] > 0
            and all(deployment.get('status', {}).get(key) == 1 for key in ('replicas', 'readyReplicas', 'updatedReplicas', 'availableReplicas')),
            'actual operator rollout must reach its observed generation and one Ready replica')
    for pod in after['operator_pods']:
        metadata = pod.get('metadata', {})
        require(metadata.get('namespace') == 'rbd-system' and _retained_text(metadata.get('uid'))
                and metadata['uid'] not in old_uids and not metadata.get('deletionTimestamp'),
                'old operator Pods must actually exit before phase2')
        containers = pod.get('spec', {}).get('containers', [])
        require(len(containers) == 1 and containers[0].get('image') == values['operator']['image'], 'new actual operator Pod image differs')
        env = containers[0].get('env', [])
        require([row.get('value') for row in env if row.get('name') == 'MQ_RETENTION_CONFIG'] == [wire],
                'new actual operator Pod retention configuration differs')
        statuses = pod.get('status', {}).get('containerStatuses', [])
        require(len(statuses) == 1 and statuses[0].get('name') == containers[0].get('name')
                and statuses[0].get('ready') is True and statuses[0].get('state', {}).get('running')
                and _retained_text(statuses[0].get('containerID'))
                and _retained_image_digest(statuses[0].get('imageID')) in (proof['native_manifest_digest'], proof['config_digest']),
                'new operator must actually run the candidate native image')
        owners = [row for row in metadata.get('ownerReferences', []) if row.get('controller') is True]
        replica_sets = after['live'].get('operator_replica_sets', [])
        require(len(owners) == 1 and owners[0].get('kind') == 'ReplicaSet', 'actual new operator ReplicaSet owner required')
        matches = [row for row in replica_sets if row.get('metadata', {}).get('uid') == owners[0].get('uid')]
        require(len(matches) == 1 and any(owner.get('controller') is True and owner.get('kind') == 'Deployment'
                and owner.get('uid') == uid for owner in matches[0].get('metadata', {}).get('ownerReferences', [])),
                'actual new operator Deployment ownership differs')


def _retained_run(runner, argv):
    try:
        result = runner(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        check=False, timeout=1800)
        require(result.returncode == 0 and isinstance(result.stdout, bytes) and len(result.stdout) <= MAX_METADATA,
                'retained host command failed')
        return result.stdout
    except Exception:
        raise ValueError('retained host command failed; private output withheld') from None


def _retained_contains(actual, reviewed):
    """Allow API defaults and omitted nulls, but retain every reviewed value."""
    if isinstance(reviewed, dict):
        return isinstance(actual, dict) and all(
            (key not in actual and value is None) or (key in actual and _retained_contains(actual[key], value))
            for key, value in reviewed.items())
    if isinstance(reviewed, list):
        return isinstance(actual, list) and len(actual) == len(reviewed) and all(
            _retained_contains(left, right) for left, right in zip(actual, reviewed))
    return type(actual) is type(reviewed) and actual == reviewed


def configure_retained_capability(chart, chart_sha256, original_values, original_values_sha256,
        *, blueprint, blueprint_sha256, phase1_values, phase1_values_sha256,
        phase2_values, phase2_values_sha256, kubeconfig, expected, observation_reader,
        observe, runner=subprocess.run, scope, journey=None, current=None):
    """Apply only the reviewed operator first, then the complete retained Helm overlay."""
    require(scope in ('legacy-official612', 'current-candidate') and callable(observe), 'unsupported retained configuration scope')
    native_host()
    require(_retained_sha(blueprint_sha256), 'original blueprint byte binding required')
    # Canonical validation is shared with the producer. Runtime bindings are not
    # projected into the immutable static policy.
    module_path = regular(Path(__file__).parent / 'bootstrap_blueprint.py')
    spec = importlib.util.spec_from_file_location('_retained_static_blueprint', module_path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    try:
        module.validate(blueprint, expected, expected['platform_proof'],
                        public_trust_sha256=expected['public_trust_sha256'])
    except Exception:
        raise ValueError('original bootstrap blueprint validation failed') from None
    require(blueprint['chart_ref']['sha256'] == chart_sha256
            and expected.get('bootstrap_blueprint_sha256') == blueprint_sha256, 'original blueprint or Chart byte binding differs')
    if scope == 'legacy-official612':
        require(current is None, 'legacy scope cannot borrow a current installation')
        validated = validate_retained_612_journey(journey, expected=expected, observation_reader=observation_reader)
        binding = validated['binding']; admission = validated['admission']
    else:
        require(journey is None and isinstance(current, dict), 'current scope requires its own actual installation context')
        _retained_exact(current, ('binding', 'ownership', 'mq_before'))
        binding = current['binding']; admission = None
        require(all(binding.get(k) == expected.get(k) for k in ('acceptance_producer', 'actor', 'architecture', 'cluster_uid', 'rbd_system_uid'))
                and all(_retained_text(binding.get(k)) for k in ('cluster_uid', 'rbd_system_uid'))
                and binding['cluster_uid'] != binding['rbd_system_uid'], 'current installation bindings differ')
        _retained_ownership(current['ownership'], binding)
        producer = binding['acceptance_producer']
        require(re.fullmatch('rbacc'+str(producer['run_id'])+'a'+str(producer['attempt'])+'-[a-f0-9]{12}', binding['actor']),
                'actual full current actor required')
    producer = binding['acceptance_producer']
    native_host(binding['architecture'])
    require(os.environ.get('GITHUB_REPOSITORY') == producer['repository']
            and os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_RUN_ID') == str(producer['run_id'])
            and os.environ.get('GITHUB_RUN_ATTEMPT') == str(producer['attempt'])
            and os.environ.get('GITHUB_WORKFLOW_SHA') == producer['source_sha']
            and os.environ.get('GITHUB_WORKFLOW_REF') == producer['repository'] + '/' + producer['workflow_path'] + '@refs/heads/main',
            'actual acceptance runner identity differs')
    verifier = _load_retained_mq_verifier()
    initial = _retained_capture(observe, 'before-phase1', scope, binding, verifier, admission=admission)
    verifier.verify(validated['mq'] if scope == 'legacy-official612' else current['mq_before'], initial['mq'])
    # Snapshot every reopened input into a private directory. Observer callbacks
    # cannot replace the reviewed source path between dry-run and mutation.
    root = Path(expected['observation_root']).absolute()
    with tempfile.TemporaryDirectory(prefix='rainbond-retained-', dir=Path(tempfile.gettempdir()).resolve()) as directory:
        private = Path(directory); private.chmod(0o700)
        require(root != private and root not in private.parents, 'private inputs must remain outside public evidence')
        def snapshot(source, checksum, name, limit=MAX_METADATA):
            path = fixed(source, checksum)
            require(path.stat().st_size <= limit, 'private host input exceeds bound')
            with path.open('rb') as stream:
                raw = stream.read(limit + 1)
            require(len(raw) <= limit, 'private host input changed beyond bound')
            require(hashlib.sha256(raw).hexdigest() == checksum, 'private input changed while snapshotting')
            target = private / name
            target.write_bytes(raw); target.chmod(0o400)
            return target, raw
        chart_path, _ = snapshot(chart, chart_sha256, 'reviewed-chart.tgz', 64 * 1024**2)
        original_path, original_raw = snapshot(original_values, original_values_sha256, 'original-values')
        first_path, first_raw = snapshot(phase1_values, phase1_values_sha256, 'phase1-values')
        second_path, second_raw = snapshot(phase2_values, phase2_values_sha256, 'phase2-values')
        config_path, _ = snapshot(kubeconfig, sha_file(kubeconfig), 'kubeconfig')
        original = _retained_documents_value(original_raw)
        first = _retained_documents_value(first_raw); second = _retained_documents_value(second_raw)
        require(first == derive_retained_mq_values(blueprint, original, initial['live'], 1, scope=scope)
                and second == derive_retained_mq_values(blueprint, original, initial['live'], 2, scope=scope),
                'private phase values differ from reviewed live derivation')
        if scope == 'current-candidate':
            require(original.get('Cluster', {}).get('installVersion') == blueprint['version'], 'fresh current instance is not same-version')
        operator_name = first.get('operator', {}).get('name', 'rainbond-operator')
        require(_retained_text(operator_name), 'actual operator name required')
        def cluster():
            for name, key in (('kube-system', 'cluster_uid'), ('rbd-system', 'rbd_system_uid')):
                raw = _retained_run(runner, ['kubectl', '--kubeconfig', str(config_path), 'get', 'namespace',
                    name, '-o', 'jsonpath={.metadata.uid}'])
                require(raw.decode().strip() == binding[key], 'actual cluster namespace identity changed')
        def template(values, phase):
            arguments = ['helm', 'template', 'rainbond', str(chart_path), '--namespace', 'rbd-system',
                '--kubeconfig', str(config_path), '--is-upgrade', '--dry-run=server', '--values', str(values)]
            if phase == 1:
                arguments += ['--show-only', 'templates/deployment.yaml']
            return _retained_run(runner, arguments)
        cluster()
        raw1 = template(first_path, 1)
        wire = _retained_render(raw1, first, initial['live'], phase=1, operator_name=operator_name)
        manifest = private / 'operator.yaml'; manifest.write_bytes(raw1); manifest.chmod(0o400)
        mutation = ['kubectl', '--kubeconfig', str(config_path), '--namespace', 'rbd-system', 'apply', '-f', str(manifest)]
        admitted = _retained_documents(_retained_run(runner, mutation + ['--dry-run=server', '-o', 'json']))
        require(len(admitted) == 1 and _retained_contains(admitted[0].get('spec'), _retained_documents(raw1)[0]['spec'])
                and _retained_operator(admitted[0], first, operator_name=operator_name) == wire,
                'server dry-run changes the one reviewed operator resource')
        cluster()
        _retained_run(runner, mutation)
        after1 = _retained_capture(observe, 'after-phase1', scope, binding, verifier, initial, admission)
        _retained_new_operator(after1, initial, first, operator_name, wire)
        before2 = _retained_capture(observe, 'before-phase2', scope, binding, verifier, initial, admission)
        _retained_new_operator(before2, initial, first, operator_name, wire)
        # Recheck all accepted pins immediately before the full upgrade.
        require(second == derive_retained_mq_values(blueprint, original, before2['live'], 2, scope=scope),
                'accepted image pins or original MQ changed before phase2')
        raw2 = template(second_path, 2)
        require(_retained_render(raw2, second, initial['live'], phase=2, operator_name=operator_name) == wire,
                'phase2 changes the reviewed MQ retention configuration')
        helm = ['helm', 'upgrade', 'rainbond', str(chart_path), '--namespace', 'rbd-system',
                '--kubeconfig', str(config_path), '--values', str(second_path), '--wait', '--timeout', '30m']
        dry = _retained_json(_retained_run(runner, helm + ['--dry-run=server', '--output=json']))
        require(isinstance(dry.get('manifest'), str), 'actual server dry-run release manifest required')
        raw_dry = dry['manifest'].encode()
        require(_retained_render(raw_dry, second, initial['live'], phase=2, operator_name=operator_name) == wire,
                'server dry-run changes the reviewed MQ retention configuration')
        require(_retained_documents(raw2) == _retained_documents(raw_dry), 'actual server dry-run differs from pinned full render')
        cluster()
        _retained_run(runner, helm)
        after2 = _retained_capture(observe, 'after-phase2', scope, binding, verifier, initial, admission)
        require(_retained_operator(after2['live']['operator_deployment'], second, operator_name=operator_name) == wire,
                'actual configured operator retention binding differs')
        _retained_new_operator(after2, initial, second, operator_name, wire)
        require(derive_retained_mq_values(blueprint, original, after2['live'], 2, scope=scope) == second,
                'actual configured four-role pins or original MQ differ')
        return {'configured': True, 'scope': scope, 'transport': 'existing-helm-upgrade',
            'baseline_transport_only': True, 'signed_upgrade_passed': False, 'upgrade_passed': False,
            'rollback_passed': False, 'ready': False, 'platform_deployed': False,
            'chart_sha256': chart_sha256, 'blueprint_sha256': blueprint_sha256,
            'phase1_values_sha256': phase1_values_sha256, 'phase2_values_sha256': phase2_values_sha256,
            'phase1_render_sha256': hashlib.sha256(raw1).hexdigest(),
            'phase2_render_sha256': hashlib.sha256(raw_dry).hexdigest(),
            **dict.fromkeys(RETAINED_CLAIMS, False)}


def _retained_documents_value(raw):
    try:
        import yaml
        class Loader(yaml.SafeLoader):
            pass
        def mapping(loader, node):
            loader.flatten_mapping(node)
            result = {}
            for key, value in loader.construct_pairs(node):
                require(isinstance(key, str) and key not in result, 'duplicate private value rejected')
                result[key] = value
            return result
        Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
        value = yaml.load(raw, Loader=Loader)
        require(isinstance(value, dict), 'private Helm values object required')
        _retained_lossless(value)
        return value
    except Exception:
        raise ValueError('private Helm values rejected; content withheld') from None


def bootstrap_retained_612_capability(chart, chart_sha256, original_values, original_values_sha256,
        *, blueprint, blueprint_sha256, phase1_values, phase1_values_sha256,
        phase2_values, phase2_values_sha256, kubeconfig, journey, expected,
        observation_reader, observe, runner=subprocess.run):
    """Legacy-scope adapter to the common two-phase implementation."""
    return configure_retained_capability(chart, chart_sha256, original_values, original_values_sha256,
        blueprint=blueprint, blueprint_sha256=blueprint_sha256,
        phase1_values=phase1_values, phase1_values_sha256=phase1_values_sha256,
        phase2_values=phase2_values, phase2_values_sha256=phase2_values_sha256,
        kubeconfig=kubeconfig, journey=journey, expected=expected,
        observation_reader=observation_reader, observe=observe, runner=runner,
        scope='legacy-official612', current=None)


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

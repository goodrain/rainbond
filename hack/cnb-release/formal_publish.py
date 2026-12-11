#!/usr/bin/env python3
"""Publish formal upstream-version CNB Builder/Run pairs and publication.json.

Runs ONLY after build, Schema 3 capability labeling, dependency/TOS sync,
SDK archive packaging, native build/runtime verification, and strict security
scanning all pass. Never publishes `latest`, never uses Rainbond platform
versions as image tags, never appends `-rainbond.N`, and never overwrites an
existing formal tag with a different digest.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.request import Request

import buildkit_proof
import capabilities
import inventory
import online
import registry_auth
import release
import sdk_binding
import selectable_smoke
import upstream_builder

FORMAL_REGISTRY = 'registry.cn-hangzhou.aliyuncs.com/goodrain'
BUILDER_REPOSITORY = 'ubuntu-noble-builder'
RUN_REPOSITORY = 'ubuntu-noble-run'
KIND = 'rainbond-cnb-formal-publication'
SCHEMA_VERSION = 1

VERSION = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
SOURCE_REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
RUN_ID = re.compile(r'[1-9][0-9]*\Z')
REGISTRY_NS = re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+\Z')
TOS_PREFIX = re.compile(r'tos://[a-z0-9-]+/[A-Za-z0-9/_-]+\Z')
MAX_METADATA = 16 * 1024 * 1024

CREDENTIAL_NAMES = {
    'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD',
    'DOCKER_USERNAME', 'DOCKER_PASSWORD',
    'DOMESTIC_DOCKER_USERNAME', 'DOMESTIC_DOCKER_PASSWORD',
}

TOP_FIELDS = {
    'schema_version', 'kind', 'snapshot', 'lock_sha256',
    'dependency_mirror', 'builder', 'run', 'sdk_binding', 'evidence',
}
BUILDER_FIELDS = {
    'version', 'tag', 'repository', 'reference', 'digest',
    'architectures', 'children',
}
RUN_FIELDS = BUILDER_FIELDS | {'standard_metadata_ref'}
SDK_BINDING_FIELDS = {
    'index_url', 'index_sha256', 'manifest_url', 'manifest_sha256', 'manifest_size',
}
EVIDENCE_FIELDS = {
    'source_repository', 'source_commit', 'workflow_run_id',
    'workflow_run_attempt', 'candidate_manifest_sha256',
    'native_verified', 'security_verified',
}


class MissingImage(ValueError):
    """Raised only when a registry explicitly reports a missing formal tag."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def canonical_file_bytes(value):
    return canonical(value) + b'\n'


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON key in formal publication metadata')
        result[key] = value
    return result


def _json_object(raw, label='JSON metadata'):
    try:
        value = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError) as error:
        raise ValueError('invalid ' + label) from error
    require(isinstance(value, dict), label + ' must be an object')
    return value


def _formal_version(value, label='upstream version'):
    require(isinstance(value, str) and VERSION.fullmatch(value),
            label + ' must be a pure upstream semantic version x.y.z (no latest, v-prefix, platform tag, or -rainbond.N)')
    return value


def _formal_registry(value):
    require(isinstance(value, str) and REGISTRY_NS.fullmatch(value) and '..' not in value and '//' not in value,
            'invalid formal registry namespace')
    return value.rstrip('/')


def command(args):
    environment = {key: value for key, value in os.environ.items() if key not in CREDENTIAL_NAMES}
    try:
        result = subprocess.run(
            [str(item) for item in args],
            env=environment,
            capture_output=True,
            timeout=3600 if len(args) > 1 and args[1] == 'copy' else 900,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('formal registry command failed or timed out') from None
    if (result.returncode and len(args) > 1 and args[1] == 'digest'
            and any(marker in result.stderr for marker in (b'MANIFEST_UNKNOWN', b'NAME_UNKNOWN', b'404 Not Found'))):
        raise MissingImage('formal image tag does not exist yet')
    stderr_tail = (result.stderr or b'').decode('utf-8', errors='replace').strip()[-1000:]
    require(result.returncode == 0, 'formal registry ' + str(args[1]) + ' failed: ' + (stderr_tail or 'exit ' + str(result.returncode)))
    require(len(result.stdout) <= MAX_METADATA, 'formal registry metadata exceeds its bound')
    return result.stdout


def _digest(reference, query):
    value = query(['crane', 'digest', reference]).decode('utf-8').strip()
    require(DIGEST.fullmatch(value), 'invalid formal image digest')
    return value


def _existing(tag_reference, query):
    try:
        return _digest(tag_reference, query)
    except MissingImage:
        return None


def _document(raw, expected_digest, size=None):
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA
            and 'sha256:' + sha(raw) == expected_digest
            and (size is None or len(raw) == size),
            'OCI metadata differs from its immutable digest or size')
    return _json_object(raw, 'OCI metadata')


def _inspect_image(reference, architectures, query, *, allow_extra=False):
    """Read root manifest/index, native child manifests, and config blobs only."""
    require(isinstance(reference, str) and reference.count('@') == 1, 'pinned image reference required')
    name, expected = reference.split('@', 1)
    require(DIGEST.fullmatch(expected), 'invalid image root digest')
    repository = name.rsplit(':', 1)[0]
    root = _document(query(['crane', 'manifest', reference]), expected)
    require(root.get('schemaVersion') == 2, 'unsupported OCI image manifest schema')
    rows = root.get('manifests')
    children = {}
    if rows is None:
        require(len(architectures) == 1, 'single image cannot cover multiple architectures')
        children[architectures[0]] = (expected, root)
    else:
        require(isinstance(rows, list)
                and (len(rows) >= len(architectures) if allow_extra else len(rows) == len(architectures)),
                'image index architecture count differs')
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get('platform'), dict)
                    and type(row.get('size')) is int and row['size'] > 0,
                    'invalid OCI index descriptor')
            platform = row['platform']
            arch = platform.get('architecture')
            child_digest = row.get('digest')
            require(isinstance(child_digest, str) and DIGEST.fullmatch(child_digest),
                    'invalid child manifest digest')
            if allow_extra and (platform.get('os') != 'linux' or arch not in architectures):
                continue
            require(platform.get('os') == 'linux' and arch in architectures and arch not in children,
                    'unexpected or duplicate child platform in image index')
            children[arch] = (
                child_digest,
                _document(query(['crane', 'manifest', repository + '@' + child_digest]), child_digest, row['size']),
            )
    require(set(children) == set(architectures), 'incomplete native image architectures')
    result = {}
    for arch in sorted(children):
        child_digest, child = children[arch]
        config_desc = child.get('config')
        require(isinstance(config_desc, dict), 'child image config descriptor must be an object')
        config_digest = config_desc.get('digest')
        require(child.get('schemaVersion') == 2 and isinstance(child.get('layers'), list)
                and isinstance(config_digest, str) and DIGEST.fullmatch(config_digest)
                and type(config_desc.get('size')) is int and config_desc['size'] > 0,
                'invalid child image manifest or config descriptor')
        config = _document(
            query(['crane', 'blob', repository + '@' + config_digest]),
            config_digest,
            config_desc['size'],
        )
        require(config.get('os') == 'linux' and config.get('architecture') == arch,
                'child image config platform differs from index')
        result[arch] = {'digest': child_digest, 'config_digest': config_digest, 'config': config}
    return result


def resolve_upstream_run_version(run_image_repository, expected_digest, query):
    """Resolve a pure upstream x.y.z version tag whose digest matches expected_digest."""
    require(isinstance(run_image_repository, str) and '@' not in run_image_repository
            and ':' not in run_image_repository.rsplit('/', 1)[-1],
            'upstream Run repository without tag or digest is required')
    require(isinstance(expected_digest, str) and DIGEST.fullmatch(expected_digest),
            'expected upstream Run digest is required')
    tags = query(['crane', 'ls', run_image_repository]).decode('utf-8').splitlines()
    candidates = []
    for tag in tags:
        version_tuple = upstream_builder._version(tag)
        if version_tuple is not None:
            candidates.append((version_tuple, tag))
    require(candidates, 'upstream Run repository has no stable semantic version tags')
    matched = {}
    for version_tuple, tag in sorted(candidates, reverse=True):
        if _existing(run_image_repository + ':' + tag, query) == expected_digest:
            matched.setdefault(version_tuple, []).append(tag)
    require(matched, 'no stable upstream Run version tag matches the pristine Run digest')
    selected = max(matched)
    return '.'.join(map(str, selected))


def _resolve_builder_version(lock, explicit=None):
    if explicit is not None:
        return _formal_version(explicit, 'builder version')
    candidate = None
    if isinstance(lock.get('upstream_builder'), dict):
        candidate = lock['upstream_builder'].get('version')
    if candidate is None and isinstance(lock.get('sources'), dict) and isinstance(lock['sources'].get('builder'), dict):
        candidate = lock['sources']['builder'].get('version')
    return _formal_version(candidate, 'locked upstream builder version')


def _resolve_run_version(lock, expected_run_digest, query, explicit=None):
    if explicit is not None:
        return _formal_version(explicit, 'run version')
    if isinstance(lock.get('upstream_run'), dict) and lock['upstream_run'].get('version') is not None:
        return _formal_version(lock['upstream_run']['version'], 'locked upstream run version')
    upstream_run_ref = lock.get('base', {}).get('run') if isinstance(lock.get('base'), dict) else None
    require(isinstance(upstream_run_ref, str) and '@' in upstream_run_ref, 'locked pristine upstream Run reference required')
    facts = upstream_builder.reference_facts(upstream_run_ref)
    if facts['version'] is not None:
        return _formal_version(facts['version'], 'upstream run version')
    run_repo = upstream_run_ref.split('@', 1)[0].rsplit(':', 1)[0]
    return resolve_upstream_run_version(run_repo, expected_run_digest, query)


def _builder_standard_metadata_ref(config):
    runtime = config.get('config')
    labels = runtime.get('Labels') if isinstance(runtime, dict) else None
    raw_label = labels.get('io.buildpacks.builder.metadata') if isinstance(labels, dict) else None
    require(isinstance(raw_label, str) and raw_label, 'Builder config lacks io.buildpacks.builder.metadata')
    metadata = _json_object(raw_label.encode('utf-8'), 'io.buildpacks.builder.metadata')
    _, declarations = upstream_builder.parse_builder_metadata_runs(metadata)
    return declarations[0]['reference']


def _verify_ready_gates(manifest_raw, lock_raw, *, expected_sha256, build_id, security_verified):
    require(isinstance(manifest_raw, bytes) and isinstance(lock_raw, bytes)
            and 0 < len(manifest_raw) <= MAX_METADATA and 0 < len(lock_raw) <= MAX_METADATA,
            'bounded original finalized manifest and lock bytes are required')
    require(isinstance(expected_sha256, str) and SHA256.fullmatch(expected_sha256)
            and sha(manifest_raw) == expected_sha256,
            'manifest differs from the expected finalized SHA256')
    require(security_verified is True, 'strict security verification must pass before formal publication')
    manifest = _json_object(manifest_raw, 'finalized manifest')
    lock = _json_object(lock_raw, 'dependency lock')
    lock_sha = sha(lock_raw)
    binding = online.candidate_inputs(manifest, lock, lock_sha)
    require(binding['build_id'] == build_id and re.fullmatch(r'[1-9][0-9]*\.[1-9][0-9]*', build_id),
            'formal publication requires this exact producer run and attempt')
    inventory.validate_manifest(manifest, require_complete=True)
    expected_mirror = lock['public_base'].rstrip('/') + '/releases/' + manifest['snapshot'] + '/dependencies'
    require(manifest.get('dependency_mirror') == expected_mirror,
            'dependency_mirror must match the exact snapshot public_base')
    buildkit_proof.verify_ready(manifest)
    require(set(manifest.get('all_version_smoke', {})) == {'amd64', 'arm64'},
            'both all-version native verification receipts are required')
    if manifest.get('online_readiness'):
        online.verify_candidate(manifest, inventory, buildkit_proof, lock, lock_sha, require_native=True)
    else:
        accepted = copy.deepcopy(manifest)
        accepted.pop('generated_files', None)
        accepted.pop('console_generated_files', None)
        for arch in ('amd64', 'arm64'):
            selectable_smoke.validate_receipt(accepted, arch, manifest['all_version_smoke'][arch])
    if lock.get('noble_repair') or manifest.get('noble_repair'):
        release.verify_noble_repair(lock, manifest)
    sdk_plan = sdk_binding.build(manifest_raw)
    return manifest, lock, lock_sha, binding, sdk_plan


def validate_publication(value):
    """Strictly validate publication.json against the unified Producer->Publisher contract."""
    require(isinstance(value, dict) and set(value) == TOP_FIELDS,
            'publication.json must contain exact required top-level fields')
    require(type(value['schema_version']) is int and value['schema_version'] == SCHEMA_VERSION,
            'unsupported publication.json schema_version')
    require(value['kind'] == KIND, 'invalid publication.json kind')
    snapshot = value['snapshot']
    require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot), 'invalid publication snapshot')
    require(isinstance(value['lock_sha256'], str) and SHA256.fullmatch(value['lock_sha256']),
            'invalid publication lock_sha256')
    mirror = value['dependency_mirror']
    inventory._uri(mirror, prefix=True)
    suffix = '/releases/' + snapshot + '/dependencies'
    require(mirror.endswith(suffix), 'publication dependency_mirror differs from snapshot')
    public_base = mirror[:-len(suffix)]
    inventory._uri(public_base, prefix=True)

    for role, expected_repo_name, expected_fields in (
        ('builder', BUILDER_REPOSITORY, BUILDER_FIELDS),
        ('run', RUN_REPOSITORY, RUN_FIELDS),
    ):
        section = value[role]
        require(isinstance(section, dict) and set(section) == expected_fields,
                'invalid publication ' + role + ' section fields')
        version = _formal_version(section['version'], role + ' version')
        tag = _formal_version(section['tag'], role + ' tag')
        require(tag == version, role + ' formal tag must equal its upstream version')
        repo = section['repository']
        require(isinstance(repo, str) and repo.endswith('/' + expected_repo_name),
                role + ' repository must end with /' + expected_repo_name)
        _formal_registry(repo.rsplit('/', 1)[0])
        digest = section['digest']
        require(isinstance(digest, str) and DIGEST.fullmatch(digest), 'invalid ' + role + ' digest')
        expected_ref = repo + ':' + tag + '@' + digest
        require(section['reference'] == expected_ref, role + ' reference differs from repo:tag@digest')
        arches = section['architectures']
        require(isinstance(arches, list) and arches and len(set(arches)) == len(arches)
                and set(arches) <= inventory.ARCHES and arches == sorted(arches),
                'invalid ' + role + ' architectures')
        children = section['children']
        require(isinstance(children, dict) and set(children) == set(arches)
                and all(isinstance(d, str) and DIGEST.fullmatch(d) for d in children.values()),
                'invalid ' + role + ' children digests')
        if role == 'run':
            upstream_builder.reference_facts(section['standard_metadata_ref'])

    require(set(value['builder']['architectures']) <= set(value['run']['architectures']),
            'paired Run architectures must cover all Builder architectures')

    builder_digest_hex = value['builder']['digest'][7:]
    binding = value['sdk_binding']
    require(isinstance(binding, dict) and set(binding) == SDK_BINDING_FIELDS,
            'invalid publication sdk_binding fields')
    require(binding['index_url'] == public_base + '/images/sha256/' + builder_digest_hex + '/sdk.json',
            'sdk_binding index_url must be content-addressed by Builder digest')
    require(isinstance(binding['index_sha256'], str) and SHA256.fullmatch(binding['index_sha256']),
            'invalid sdk_binding index_sha256')
    require(isinstance(binding['manifest_sha256'], str) and SHA256.fullmatch(binding['manifest_sha256']),
            'invalid sdk_binding manifest_sha256')
    require(binding['manifest_url'] == public_base + '/releases/' + snapshot + '/manifests/'
            + binding['manifest_sha256'] + '/cnb-release.json',
            'sdk_binding manifest_url must be content-addressed by snapshot and manifest SHA256')
    require(type(binding['manifest_size']) is int and binding['manifest_size'] > 0,
            'invalid sdk_binding manifest_size')

    evidence = value['evidence']
    require(isinstance(evidence, dict) and set(evidence) == EVIDENCE_FIELDS,
            'invalid publication evidence fields')
    require(isinstance(evidence['source_repository'], str)
            and SOURCE_REPOSITORY.fullmatch(evidence['source_repository']),
            'invalid evidence source_repository')
    require(isinstance(evidence['source_commit'], str) and COMMIT.fullmatch(evidence['source_commit']),
            'invalid evidence source_commit')
    require(isinstance(evidence['workflow_run_id'], str) and RUN_ID.fullmatch(evidence['workflow_run_id']),
            'invalid evidence workflow_run_id')
    require(type(evidence['workflow_run_attempt']) is int and evidence['workflow_run_attempt'] >= 1,
            'invalid evidence workflow_run_attempt')
    require(evidence['candidate_manifest_sha256'] == binding['manifest_sha256'],
            'evidence candidate_manifest_sha256 must match sdk_binding manifest_sha256')
    require(evidence['native_verified'] is True, 'publication requires native_verified=true')
    require(evidence['security_verified'] is True, 'publication requires security_verified=true')
    return True


def plan(
    manifest_raw,
    lock_raw,
    *,
    expected_sha256,
    build_id,
    source_repository,
    source_commit,
    workflow_run_id,
    workflow_run_attempt,
    builder_version=None,
    run_version=None,
    formal_registry=FORMAL_REGISTRY,
    security_verified=True,
    query=None,
):
    """Validate all gates and build the complete formal publication plan without writes."""
    query = query or command
    registry = _formal_registry(formal_registry)
    manifest, lock, lock_sha, _, sdk_plan = _verify_ready_gates(
        manifest_raw, lock_raw,
        expected_sha256=expected_sha256,
        build_id=build_id,
        security_verified=security_verified,
    )

    builder_source = manifest['images']['builder']
    run_source = manifest['images']['run']
    builder_digest = builder_source.split('@', 1)[1]
    run_digest = run_source.split('@', 1)[1]
    upstream_run = lock.get('base', {}).get('run', '')
    require(isinstance(upstream_run, str) and '@' in upstream_run
            and upstream_run.rsplit('@', 1)[1] == run_digest,
            'paired Run must preserve the pristine upstream Run digest')

    builder_arches = sorted(manifest['image_architectures']['builder'])
    run_arches = sorted(manifest['image_architectures']['run'])
    require(set(builder_arches) <= set(run_arches), 'paired Run lacks a Builder architecture')

    for reference in (builder_source, run_source):
        tag_ref, expected = reference.split('@', 1)
        require(_digest(tag_ref, query) == expected and _digest(reference, query) == expected,
                'candidate source image tag moved before formal publication')

    resolved_builder_version = _resolve_builder_version(lock, explicit=builder_version)
    resolved_run_version = _resolve_run_version(lock, run_digest, query, explicit=run_version)

    # Inspect Run and Builder metadata/config blobs (never downloading layers).
    run_children_info = _inspect_image(run_source, run_arches, query, allow_extra=True)
    builder_children_info = _inspect_image(builder_source, builder_arches, query, allow_extra=False)

    standard_refs = set()
    for arch, info in sorted(builder_children_info.items()):
        cap = capabilities.read_config(info['config'], identity=manifest, architecture=arch)
        require(cap['schema_version'] == 3 and cap['snapshot'] == manifest['snapshot'],
                'formal publication requires Schema 3 Builder capability labels')
        standard_refs.add(_builder_standard_metadata_ref(info['config']))
    require(len(standard_refs) == 1, 'Builder architectures declare conflicting io.buildpacks.builder.metadata Run refs')
    standard_metadata_ref = standard_refs.pop()

    builder_sdk_index = next(
        (row for row in sdk_plan['indexes'] if json.loads(row['body'])['builder']['digest'] == builder_digest),
        None,
    )
    require(builder_sdk_index is not None, 'sdk_binding index missing for formal Builder digest')

    public_base = manifest['dependency_mirror'].removesuffix('/releases/' + manifest['snapshot'] + '/dependencies')
    builder_repo = registry + '/' + BUILDER_REPOSITORY
    run_repo = registry + '/' + RUN_REPOSITORY

    publication = {
        'schema_version': SCHEMA_VERSION,
        'kind': KIND,
        'snapshot': manifest['snapshot'],
        'lock_sha256': lock_sha,
        'dependency_mirror': manifest['dependency_mirror'],
        'builder': {
            'version': resolved_builder_version,
            'tag': resolved_builder_version,
            'repository': builder_repo,
            'reference': builder_repo + ':' + resolved_builder_version + '@' + builder_digest,
            'digest': builder_digest,
            'architectures': builder_arches,
            'children': {arch: info['digest'] for arch, info in sorted(builder_children_info.items())},
        },
        'run': {
            'version': resolved_run_version,
            'tag': resolved_run_version,
            'repository': run_repo,
            'reference': run_repo + ':' + resolved_run_version + '@' + run_digest,
            'digest': run_digest,
            'standard_metadata_ref': standard_metadata_ref,
            'architectures': run_arches,
            'children': {arch: info['digest'] for arch, info in sorted(run_children_info.items())},
        },
        'sdk_binding': {
            'index_url': builder_sdk_index['url'],
            'index_sha256': builder_sdk_index['sha256'],
            'manifest_url': sdk_plan['manifest']['url'],
            'manifest_sha256': sdk_plan['manifest']['sha256'],
            'manifest_size': sdk_plan['manifest']['size'],
        },
        'evidence': {
            'source_repository': source_repository,
            'source_commit': source_commit,
            'workflow_run_id': str(workflow_run_id),
            'workflow_run_attempt': workflow_run_attempt,
            'candidate_manifest_sha256': sha(manifest_raw),
            'native_verified': True,
            'security_verified': True,
        },
    }
    validate_publication(publication)

    pub_body = canonical_file_bytes(publication)
    pub_url = public_base + '/images/sha256/' + builder_digest[7:] + '/publication.json'
    pub_object = {'url': pub_url, 'sha256': sha(pub_body), 'size': len(pub_body), 'body': pub_body}

    return {
        'publication': publication,
        'public_base': public_base,
        'copies': {
            'run': {
                'source': run_source,
                'target_tag': run_repo + ':' + resolved_run_version,
                'reference': publication['run']['reference'],
                'digest': run_digest,
                'architectures': run_arches,
                'children': {arch: {'digest': info['digest'], 'config_digest': info['config_digest']}
                             for arch, info in sorted(run_children_info.items())},
            },
            'builder': {
                'source': builder_source,
                'target_tag': builder_repo + ':' + resolved_builder_version,
                'reference': publication['builder']['reference'],
                'digest': builder_digest,
                'architectures': builder_arches,
                'children': {arch: {'digest': info['digest'], 'config_digest': info['config_digest']}
                             for arch, info in sorted(builder_children_info.items())},
            },
        },
        'objects': {
            'manifest': sdk_plan['manifest'],
            'sdk_index': builder_sdk_index,
            'publication': pub_object,
        },
    }


def _verify_published_image(copy_spec, query, *, allow_extra=False, expected_snapshot=None, expected_standard_ref=None):
    target_tag = copy_spec['target_tag']
    expected_digest = copy_spec['digest']
    require(_digest(target_tag, query) == expected_digest,
            'published formal image tag digest differs: ' + target_tag)
    actual = _inspect_image(copy_spec['reference'], copy_spec['architectures'], query, allow_extra=allow_extra)
    for arch, expected_child in copy_spec['children'].items():
        require(actual[arch]['digest'] == expected_child['digest']
                and actual[arch]['config_digest'] == expected_child['config_digest'],
                'published formal child digest or config differs for ' + arch)
        if expected_snapshot is not None:
            cap = capabilities.read_config(actual[arch]['config'], identity={'snapshot': expected_snapshot}, architecture=arch)
            require(cap['schema_version'] == 3, 'published formal Builder lost Schema 3 capability label')
        if expected_standard_ref is not None:
            require(_builder_standard_metadata_ref(actual[arch]['config']) == expected_standard_ref,
                    'published formal Builder standard Run metadata ref differs')


def _tos_destination(tos_prefix, public_base, url):
    prefix = tos_prefix.rstrip('/')
    require(TOS_PREFIX.fullmatch(prefix), 'invalid immutable TOS prefix')
    base = public_base.rstrip('/') + '/'
    require(url.startswith(base), 'object URL does not belong to the locked public_base')
    relative = url[len(base):]
    inventory._path(relative)
    return prefix + '/' + relative


def _tos_config_text(environment):
    endpoint = environment.get('TOS_ENDPOINT', '').strip()
    region = environment.get('TOS_REGION', '').strip()
    ak = environment.get('TOS_ACCESS_KEY', '').strip()
    sk = environment.get('TOS_SECRET_KEY', '').strip()
    require(endpoint and region and ak and sk,
            'TOS credentials and endpoint/region are required for CAS object publication')
    require(all('\n' not in value and '\r' not in value for value in (endpoint, region, ak, sk)),
            'invalid TOS configuration value')
    return (
        'endpoint=' + endpoint + '\n'
        'region=' + region + '\n'
        'ak=' + ak + '\n'
        'sk=' + sk + '\n'
        'utilLogPath=/dev/null\n'
    )


def default_upload_object(tos_prefix, public_base, tosutil, *, environment=None):
    """Upload an immutable content-addressed JSON object to TOS and verify public readback."""
    def upload(descriptor):
        url = descriptor['url']
        body = descriptor['body']
        expected = descriptor['sha256']
        require(sha(body) == expected and len(body) == descriptor['size'],
                'content-addressed object bytes differ from descriptor')
        destination = _tos_destination(tos_prefix, public_base, url)
        env = os.environ if environment is None else environment
        previous_config = os.environ.get('TOSUTIL_CONFIG')
        with tempfile.TemporaryDirectory(prefix='cnb-formal-obj-') as folder:
            os.chmod(folder, 0o700)
            source = Path(folder) / 'object.json'
            source.write_bytes(body)
            created_config = False
            if not env.get('TOSUTIL_CONFIG'):
                config_path = Path(folder) / 'tos.config'
                config_path.write_text(_tos_config_text(env), encoding='utf-8')
                os.chmod(config_path, 0o600)
                os.environ['TOSUTIL_CONFIG'] = str(config_path)
                created_config = True
            elif previous_config != env.get('TOSUTIL_CONFIG'):
                os.environ['TOSUTIL_CONFIG'] = env['TOSUTIL_CONFIG']
                created_config = True
            try:
                release.upload_verified(source, destination, tosutil)
            finally:
                if created_config:
                    if previous_config is None:
                        os.environ.pop('TOSUTIL_CONFIG', None)
                    else:
                        os.environ['TOSUTIL_CONFIG'] = previous_config
        with inventory._safe_open(Request(url), timeout=120) as response:
            observed = hashlib.file_digest(response, 'sha256').hexdigest()
            require(observed == expected, 'public object checksum differs after TOS upload: ' + url)
        return {'url': url, 'destination': destination, 'sha256': expected, 'size': len(body)}
    return upload


def authenticate(environment, formal_registry=FORMAL_REGISTRY):
    """Authenticate only with scoped domestic registry credentials."""
    registry = _formal_registry(formal_registry)
    selected = {key: value for key, value in environment.items() if key not in CREDENTIAL_NAMES}
    selected.update(
        CNB_REGISTRY_USERNAME=environment.get('DOMESTIC_DOCKER_USERNAME', ''),
        CNB_REGISTRY_PASSWORD=environment.get('DOMESTIC_DOCKER_PASSWORD', ''),
    )
    return registry_auth.login(registry, selected)


def publish(
    manifest_raw,
    lock_raw,
    *,
    expected_sha256,
    build_id,
    source_repository,
    source_commit,
    workflow_run_id,
    workflow_run_attempt,
    builder_version=None,
    run_version=None,
    formal_registry=FORMAL_REGISTRY,
    security_verified=True,
    query=None,
    authenticate_fn=None,
    upload_object=None,
):
    """Execute final-stage formal publication with pre-flight conflict checks and idempotency."""
    query = query or command
    planned = plan(
        manifest_raw,
        lock_raw,
        expected_sha256=expected_sha256,
        build_id=build_id,
        source_repository=source_repository,
        source_commit=source_commit,
        workflow_run_id=workflow_run_id,
        workflow_run_attempt=workflow_run_attempt,
        builder_version=builder_version,
        run_version=run_version,
        formal_registry=formal_registry,
        security_verified=security_verified,
        query=query,
    )
    require(authenticate_fn is not None, 'formal publication requires domestic registry authentication')
    require(upload_object is not None, 'formal publication requires verified CAS object publication')
    authenticate_fn()

    run_copy = planned['copies']['run']
    builder_copy = planned['copies']['builder']

    # Pre-flight idempotency and conflict check BEFORE any external write.
    for label, spec in (('run', run_copy), ('builder', builder_copy)):
        observed = _existing(spec['target_tag'], query)
        if observed is not None and observed != spec['digest']:
            raise ValueError('refusing to overwrite existing formal ' + label + ' tag with different digest: ' + spec['target_tag'])

    # Publish pristine Run before Builder so no formal Builder points to an absent Run.
    run_observed = _existing(run_copy['target_tag'], query)
    if run_observed is not None and run_observed != run_copy['digest']:
        raise ValueError('formal run tag changed before copy: ' + run_copy['target_tag'])
    if run_observed is None:
        query(['crane', 'copy', run_copy['source'], run_copy['target_tag']])
    _verify_published_image(run_copy, query, allow_extra=True)

    builder_observed = _existing(builder_copy['target_tag'], query)
    if builder_observed is not None and builder_observed != builder_copy['digest']:
        raise ValueError('formal builder tag changed before copy: ' + builder_copy['target_tag'])
    if builder_observed is None:
        query(['crane', 'copy', builder_copy['source'], builder_copy['target_tag']])
    _verify_published_image(
        builder_copy,
        query,
        allow_extra=False,
        expected_snapshot=planned['publication']['snapshot'],
        expected_standard_ref=planned['publication']['run']['standard_metadata_ref'],
    )

    # Publish content-addressed manifest, sdk.json, and publication.json in dependency order.
    for key in ('manifest', 'sdk_index', 'publication'):
        descriptor = planned['objects'][key]
        receipt = upload_object(descriptor)
        if isinstance(receipt, dict):
            require(receipt.get('sha256') == descriptor['sha256'] and receipt.get('url') == descriptor['url'],
                    'uploaded formal CAS object receipt differs for ' + key)

    return planned['publication']


def _read_regular(path):
    path = Path(path)
    require(not any(part.is_symlink() for part in (path, *path.parents))
            and path.is_file() and path.stat().st_size <= MAX_METADATA,
            'bounded unlinked regular input file is required')
    return path.read_bytes()


def _write_fresh(path, raw):
    path = Path(path)
    require(not path.exists() and not any(part.is_symlink() for part in (path, *path.parents))
            and path.parent.is_dir(),
            'formal publication output must be a fresh unlinked path in an existing directory')
    with path.open('xb') as stream:
        stream.write(raw)


def _decode_expected_sha(args):
    if args.expected_sha256_ap is not None:
        require(re.fullmatch(r'[A-P]{64}', args.expected_sha256_ap),
                'expected-sha256-ap must use 64 A-P characters')
        return args.expected_sha256_ap.translate(str.maketrans('ABCDEFGHIJKLMNOP', '0123456789abcdef'))
    require(isinstance(args.expected_sha256, str) and SHA256.fullmatch(args.expected_sha256),
            'expected-sha256 must be a 64-char lowercase hex SHA256')
    return args.expected_sha256


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)

    for cmd in ('plan', 'publish'):
        sub = subparsers.add_parser(cmd)
        for name in ('manifest', 'lock', 'build-id', 'source-repository', 'source-commit',
                     'workflow-run-id', 'output'):
            sub.add_argument('--' + name, required=True)
        sub.add_argument('--workflow-run-attempt', required=True, type=int)
        sha_group = sub.add_mutually_exclusive_group(required=True)
        sha_group.add_argument('--expected-sha256-ap')
        sha_group.add_argument('--expected-sha256')
        sub.add_argument('--builder-version')
        sub.add_argument('--run-version')
        sub.add_argument('--formal-registry', default=FORMAL_REGISTRY)
        sub.add_argument('--sdk-binding-output')
        if cmd == 'publish':
            sub.add_argument('--tos-prefix', required=True)
            sub.add_argument('--tosutil', required=True)

    val = subparsers.add_parser('validate')
    val.add_argument('--file', required=True)

    args = parser.parse_args(argv)
    if args.command == 'validate':
        document = _json_object(_read_regular(args.file), 'publication.json')
        validate_publication(document)
        return document

    expected = _decode_expected_sha(args)
    manifest_raw = _read_regular(args.manifest)
    lock_raw = _read_regular(args.lock)
    common = dict(
        expected_sha256=expected,
        build_id=args.build_id,
        source_repository=args.source_repository,
        source_commit=args.source_commit,
        workflow_run_id=args.workflow_run_id,
        workflow_run_attempt=args.workflow_run_attempt,
        builder_version=args.builder_version,
        run_version=args.run_version,
        formal_registry=args.formal_registry,
        security_verified=True,
    )
    if args.command == 'plan':
        planned = plan(manifest_raw, lock_raw, **common)
        _write_fresh(args.output, planned['objects']['publication']['body'])
        if args.sdk_binding_output:
            _write_fresh(args.sdk_binding_output, planned['objects']['sdk_index']['body'])
        return planned['publication']

    # Publish mode: resolve public_base via dry plan only inside publish() and configure TOS uploader.
    manifest_obj = _json_object(manifest_raw, 'finalized manifest')
    snapshot = manifest_obj.get('snapshot', '')
    mirror = manifest_obj.get('dependency_mirror', '')
    require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot)
            and isinstance(mirror, str) and mirror.endswith('/releases/' + snapshot + '/dependencies'),
            'invalid manifest snapshot or dependency_mirror')
    public_base = mirror.removesuffix('/releases/' + snapshot + '/dependencies')
    result = publish(
        manifest_raw,
        lock_raw,
        **common,
        authenticate_fn=lambda: authenticate(dict(os.environ), formal_registry=args.formal_registry),
        upload_object=default_upload_object(args.tos_prefix, public_base, args.tosutil),
    )
    _write_fresh(args.output, canonical_file_bytes(result))
    if args.sdk_binding_output:
        sdk_plan = sdk_binding.build(manifest_raw)
        builder_digest = result['builder']['digest']
        sdk_index = next(row for row in sdk_plan['indexes'] if json.loads(row['body'])['builder']['digest'] == builder_digest)
        _write_fresh(args.sdk_binding_output, sdk_index['body'])
    return result


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError):
        raise SystemExit('formal CNB publication failed; no publication receipt was produced') from None

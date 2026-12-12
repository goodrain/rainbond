#!/usr/bin/env python3
"""Formal CNB Builder/Run qualification, pre-compile freeze verification, and ROI binding.

Connects Producer's formal upstream-version publication receipt (`publication.json`)
and standard CNB Builder metadata (`io.buildpacks.builder.metadata`) to Platform
pre-compile source freezing and ROI 3-tuple / binary provenance verification.
"""
import argparse
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
import urllib.error
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from cnb_standard_pair import _reference as validate_standard_ref, run_reference
from cnb_version_pair import (
    BUILDER_REPOSITORY,
    METADATA_LIMIT,
    RUN_REPOSITORY,
    _Budget,
    _digest,
    _graph,
    _parts,
)
from cnb_version_tags import MAX_TAGS, ordered_versions, parse_tag


PUBLICATION_KIND = 'rainbond-cnb-formal-publication'
PUBLICATION_SCHEMA_VERSION = 1
FROZEN_SELECTION_KIND = 'rainbond-cnb-frozen-selection'
FROZEN_SELECTION_SCHEMA_VERSION = 1
SDK_BINDING_KIND = 'rainbond-cnb-snapshot-sdk-binding'
CAPABILITY_LABEL = 'io.rainbond.cnb.capabilities'
TRUSTED_SOURCE_REPOSITORY = 'goodrain/rainbond'
DEFAULT_PUBLIC_BASE = 'https://buildpack.rainbond.com/cnb'
ACTIVE_REVIEWED_ROI_SHA = '57d9151e997c87ca861d53c7867badd3939f0028'
ACTIVE_REVIEWED_ROI_DISPATCH_REF = 'roi-reviewed-57d9151e997c'
ROI_MODULE_PATH = 'github.com/rainbond/rainbond-offline-installer'
ROI_VERSION_PKG = ROI_MODULE_PATH + '/pkg/version'

ARCHES = ('amd64', 'arm64')
ARCH_SET = frozenset(ARCHES)
LANGUAGES = frozenset(('java', 'nodejs', 'python', 'golang', 'dotnet', 'php'))
MAX_LABEL_BYTES = 64 * 1024
MAX_BINARY_BYTES = 256 * 1024 * 1024

VERSION_RE = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
DIGEST_RE = re.compile(r'sha256:[0-9a-f]{64}\Z')
SHA256_RE = re.compile(r'[0-9a-f]{64}\Z')
SNAPSHOT_RE = re.compile(r'[0-9a-f]{16}\Z')
COMMIT_RE = re.compile(r'[0-9a-f]{40}\Z')
RUN_ID_RE = re.compile(r'[1-9][0-9]*\Z')
SOURCE_REPO_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
REGISTRY_NS_RE = re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+\Z')
IMAGE_REF_RE = re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[0-9a-f]{64}\Z')
RELEASE_TAG_RE = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+-release\Z')
DISPATCH_TAG_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
CAP_RELEASE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}\Z')
WORKFLOW_NAME_RE = re.compile(r'[A-Za-z0-9_.-]+\.ya?ml\Z')

PUBLICATION_TOP_FIELDS = frozenset((
    'schema_version', 'kind', 'snapshot', 'lock_sha256',
    'dependency_mirror', 'builder', 'run', 'sdk_binding', 'evidence',
))
PUBLICATION_BUILDER_FIELDS = frozenset((
    'version', 'tag', 'repository', 'reference', 'digest',
    'architectures', 'children',
))
PUBLICATION_RUN_FIELDS = PUBLICATION_BUILDER_FIELDS | frozenset(('standard_metadata_ref',))
SDK_BINDING_FIELDS = frozenset((
    'index_url', 'index_sha256', 'manifest_url', 'manifest_sha256', 'manifest_size',
))
EVIDENCE_FIELDS = frozenset((
    'source_repository', 'source_commit', 'workflow_run_id',
    'workflow_run_attempt', 'candidate_manifest_sha256',
    'native_verified', 'security_verified',
))
CAP_FIELDS_V1 = frozenset(('schema_version', 'release', 'snapshot', 'architecture', 'languages'))
CAP_FIELDS_V2 = CAP_FIELDS_V1 | frozenset(('image_role', 'upstream', 'paired_run'))
CAP_FIELDS_V3 = frozenset(('schema_version', 'snapshot', 'architecture', 'languages'))

SENSITIVE_ENV_VARS = frozenset((
    'GH_TOKEN', 'GITHUB_TOKEN', 'CROSS_REPO_RELEASE_TOKEN', 'E2E_READ_TOKEN',
    'TOS_ACCESS_KEY', 'TOS_SECRET_KEY',
    'DOCKER_USERNAME', 'DOCKER_PASSWORD',
    'DOMESTIC_DOCKER_USERNAME', 'DOMESTIC_DOCKER_PASSWORD',
    'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD',
    'CNB_TRANSFER_SSH_PASSWORD', 'REGISTRY_SYNC_SSH_KEY',
))

MUTABLE_TAGS = frozenset(('latest', 'main', 'master'))


class PublicationNotFound(ValueError):
    """Raised only when a remote publication.json explicitly does not exist (HTTP 404)."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256_hex(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8') + b'\n'


def _strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON key in CNB metadata')
        result[key] = value
    return result


def _reject_nonfinite(_token):
    raise ValueError('nonfinite JSON number in CNB metadata')


def parse_json_object(raw, label='CNB JSON metadata'):
    require(isinstance(raw, (bytes, bytearray)) and 0 < len(raw) <= METADATA_LIMIT,
            'bounded ' + label + ' bytes required')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_strict_pairs, parse_constant=_reject_nonfinite)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError('invalid ' + label) from error
    require(isinstance(value, dict), label + ' must be a JSON object')
    return value


def read_regular_file(path, *, limit=METADATA_LIMIT, label='input file', root=None):
    path = Path(path)
    if root is not None:
        resolved_root = Path(root).resolve()
        candidate = path if path.is_absolute() else resolved_root / path
        require(not any(part.is_symlink() for part in (candidate, *candidate.parents)
                        if part != resolved_root and resolved_root in part.parents),
                'symlinked ' + label + ' rejected')
        target = candidate
    else:
        require(not path.is_symlink(), 'symlinked ' + label + ' rejected')
        target = path
    require(target.is_file() and 0 < target.stat().st_size <= limit,
            'bounded unlinked regular ' + label + ' required')
    return target.read_bytes()


def checked_https_url(url, *, label='URL'):
    require(isinstance(url, str) and 0 < len(url) <= 2048
            and not any(ch.isspace() or ord(ch) < 32 for ch in url),
            label + ' must be a bounded HTTPS URL')
    parsed = urlsplit(url)
    require(parsed.scheme == 'https' and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.fragment and not parsed.query,
            label + ' must be HTTPS without credentials, query, or fragment')
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    require(address is None or address.is_global, label + ' must target a public host')
    return url.rstrip('/')


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise ValueError('HTTPS destination resolved to a non-public address')
        last_error = None
        for family, socktype, proto, _, address in addresses:
            candidate = socket.socket(family, socktype, proto)
            try:
                candidate.settimeout(self.timeout)
                candidate.connect(address)
                self.sock = self._context.wrap_socket(candidate, server_hostname=self.host)
                return
            except OSError as error:
                candidate.close()
                last_error = error
        raise OSError('could not connect to public HTTPS host') from last_error


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_PublicHTTPSConnection, request, context=ssl.create_default_context())


class _PublicHTTPSRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        checked_https_url(newurl, label='redirect URL')
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def fetch_https_bytes(url, *, limit=METADATA_LIMIT, timeout=120):
    """Fetch bounded bytes from a public HTTPS URL; 404 raises PublicationNotFound."""
    checked_https_url(url, label='remote metadata URL')
    request = Request(url, headers={
        'User-Agent': 'rainbond-cnb-formal-selector/1',
        'Cache-Control': 'no-cache',
    })
    opener = build_opener(ProxyHandler({}), _PublicHTTPSHandler(), _PublicHTTPSRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise PublicationNotFound('remote metadata not found (HTTP 404): ' + url) from None
        raise ValueError('remote metadata fetch failed with HTTP ' + str(error.code)) from None
    except OSError:
        raise ValueError('remote metadata fetch failed') from None
    require(0 < len(raw) <= limit, 'remote metadata exceeds byte bound')
    return raw


def _safe_command_env(environment=None):
    base = os.environ if environment is None else environment
    return {key: value for key, value in base.items() if key not in SENSITIVE_ENV_VARS}


class CraneReader:
    """Read-only OCI metadata/tag reader backed by crane (injectable for unit tests)."""

    def __init__(self, runner=None, environment=None, crane_bin='crane'):
        self._runner = runner
        self._env = environment
        self._crane = crane_bin

    def _run(self, subcommand, target):
        argv = [self._crane, subcommand, target]
        if self._runner is not None:
            raw = self._runner(argv)
            require(isinstance(raw, bytes) and len(raw) <= METADATA_LIMIT,
                    'registry reader returned unbounded or non-bytes data')
            return raw
        try:
            done = subprocess.run(
                argv,
                env=_safe_command_env(self._env),
                capture_output=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('crane ' + subcommand + ' failed or timed out') from None
        require(done.returncode == 0, 'crane ' + subcommand + ' failed for ' + target)
        require(len(done.stdout) <= METADATA_LIMIT, 'crane ' + subcommand + ' output exceeds bound')
        return done.stdout

    def list_tags(self, repository):
        raw = self._run('ls', repository)
        tags = [line.strip() for line in raw.decode('utf-8').splitlines() if line.strip()]
        require(len(tags) <= MAX_TAGS, 'registry tag listing exceeds bounded limit')
        return tags

    def get_digest(self, reference):
        value = self._run('digest', reference).decode('utf-8').strip()
        require(DIGEST_RE.fullmatch(value), 'invalid OCI digest returned by registry')
        return value

    def get_manifest(self, reference):
        return self._run('manifest', reference)

    def get_blob(self, reference):
        return self._run('blob', reference)


def validate_capabilities(config, expected_arch):
    """Validate Builder Config.Labels['io.rainbond.cnb.capabilities'] for Schema 3, 2, or 1."""
    require(isinstance(config, dict) and isinstance(config.get('config'), dict),
            'Builder image config object is required')
    labels = config['config'].get('Labels')
    require(isinstance(labels, dict), 'Builder config Labels are missing')
    raw_label = labels.get(CAPABILITY_LABEL)
    require(isinstance(raw_label, str) and raw_label, 'Builder capability label is missing')
    raw_bytes = raw_label.encode('utf-8')
    require(len(raw_bytes) <= MAX_LABEL_BYTES, 'Builder capability label exceeds 64 KiB bound')
    cap = parse_json_object(raw_bytes, CAPABILITY_LABEL)

    schema = cap.get('schema_version')
    require(type(schema) is int and schema in (1, 2, 3),
            'unsupported io.rainbond.cnb.capabilities schema_version')
    expected_fields = {1: CAP_FIELDS_V1, 2: CAP_FIELDS_V2, 3: CAP_FIELDS_V3}[schema]
    require(set(cap) == expected_fields,
            'io.rainbond.cnb.capabilities fields do not match schema ' + str(schema))

    snapshot = cap['snapshot']
    require(isinstance(snapshot, str) and SNAPSHOT_RE.fullmatch(snapshot),
            'invalid capability snapshot')
    if schema in (1, 2):
        release_val = cap['release']
        require(isinstance(release_val, str) and CAP_RELEASE_RE.fullmatch(release_val),
                'invalid legacy capability release')

    arch = cap['architecture']
    require(isinstance(arch, str) and arch in ARCH_SET and arch == expected_arch,
            'capability architecture differs from OCI image platform')

    languages = cap['languages']
    require(isinstance(languages, dict) and languages and set(languages) <= LANGUAGES,
            'capability languages must be a non-empty subset of supported CNB languages')
    for language, versions in languages.items():
        require(isinstance(versions, list) and versions,
                'capability language ' + language + ' must declare at least one version')
        seen_versions = set()
        default_count = 0
        for row in versions:
            require(isinstance(row, dict) and set(row) == {'version', 'default'},
                    'invalid capability version entry for ' + language)
            ver = row['version']
            is_default = row['default']
            require(isinstance(ver, str) and 0 < len(ver) <= 64 and ver not in seen_versions
                    and not any(ch.isspace() for ch in ver),
                    'invalid or duplicate capability version for ' + language)
            require(type(is_default) is bool, 'capability default flag must be boolean')
            seen_versions.add(ver)
            if is_default:
                default_count += 1
        require(default_count == 1,
                'capability language ' + language + ' must have exactly one default version')
    return cap


def _formal_version(value, label):
    require(isinstance(value, str) and VERSION_RE.fullmatch(value),
            label + ' must be a pure upstream semantic version x.y.z')
    return value


def _formal_registry(value):
    require(isinstance(value, str) and REGISTRY_NS_RE.fullmatch(value)
            and '..' not in value and '//' not in value,
            'invalid formal registry namespace')
    return value.rstrip('/')


def validate_publication(document, *, trusted_source_repo=TRUSTED_SOURCE_REPOSITORY):
    """Strictly validate Producer's publication.json against the unified contract."""
    require(isinstance(document, dict) and set(document) == PUBLICATION_TOP_FIELDS,
            'publication.json must contain exact required top-level fields')
    require(type(document['schema_version']) is int and document['schema_version'] == PUBLICATION_SCHEMA_VERSION,
            'unsupported publication.json schema_version')
    require(document['kind'] == PUBLICATION_KIND, 'invalid publication.json kind')

    snapshot = document['snapshot']
    require(isinstance(snapshot, str) and SNAPSHOT_RE.fullmatch(snapshot), 'invalid publication snapshot')
    require(isinstance(document['lock_sha256'], str) and SHA256_RE.fullmatch(document['lock_sha256']),
            'invalid publication lock_sha256')

    mirror = checked_https_url(document['dependency_mirror'], label='publication dependency_mirror')
    suffix = '/releases/' + snapshot + '/dependencies'
    require(mirror.endswith(suffix), 'publication dependency_mirror must end with /releases/<snapshot>/dependencies')
    public_base = checked_https_url(mirror[:-len(suffix)], label='publication public_base')

    for role, expected_tail, expected_fields in (
        ('builder', 'ubuntu-noble-builder', PUBLICATION_BUILDER_FIELDS),
        ('run', 'ubuntu-noble-run', PUBLICATION_RUN_FIELDS),
    ):
        section = document[role]
        require(isinstance(section, dict) and set(section) == expected_fields,
                'invalid publication ' + role + ' section fields')
        version = _formal_version(section['version'], role + ' version')
        tag = _formal_version(section['tag'], role + ' tag')
        require(tag == version, role + ' formal tag must equal its upstream version')
        repo = section['repository']
        require(isinstance(repo, str) and repo.endswith('/' + expected_tail),
                role + ' repository must end with /' + expected_tail)
        _formal_registry(repo.rsplit('/', 1)[0])
        digest = section['digest']
        require(isinstance(digest, str) and DIGEST_RE.fullmatch(digest), 'invalid ' + role + ' digest')
        require(section['reference'] == repo + ':' + tag + '@' + digest,
                role + ' reference differs from repository:tag@digest')
        arches = section['architectures']
        require(isinstance(arches, list) and arches and len(set(arches)) == len(arches)
                and set(arches) <= ARCH_SET and arches == sorted(arches),
                'invalid ' + role + ' architectures')
        children = section['children']
        require(isinstance(children, dict) and set(children) == set(arches)
                and all(isinstance(d, str) and DIGEST_RE.fullmatch(d) for d in children.values()),
                'invalid ' + role + ' children digests')
        if role == 'run':
            validate_standard_ref(section['standard_metadata_ref'])

    require(set(document['builder']['architectures']) <= set(document['run']['architectures']),
            'paired Run architectures must cover all Builder architectures')

    builder_digest_hex = document['builder']['digest'][7:]
    binding = document['sdk_binding']
    require(isinstance(binding, dict) and set(binding) == SDK_BINDING_FIELDS,
            'invalid publication sdk_binding fields')
    require(binding['index_url'] == public_base + '/images/sha256/' + builder_digest_hex + '/sdk.json',
            'sdk_binding index_url must be content-addressed by Builder digest')
    require(isinstance(binding['index_sha256'], str) and SHA256_RE.fullmatch(binding['index_sha256']),
            'invalid sdk_binding index_sha256')
    require(isinstance(binding['manifest_sha256'], str) and SHA256_RE.fullmatch(binding['manifest_sha256']),
            'invalid sdk_binding manifest_sha256')
    require(binding['manifest_url'] == public_base + '/releases/' + snapshot + '/manifests/'
            + binding['manifest_sha256'] + '/cnb-release.json',
            'sdk_binding manifest_url must be content-addressed by snapshot and manifest SHA256')
    require(type(binding['manifest_size']) is int and binding['manifest_size'] > 0,
            'invalid sdk_binding manifest_size')

    evidence = document['evidence']
    require(isinstance(evidence, dict) and set(evidence) == EVIDENCE_FIELDS,
            'invalid publication evidence fields')
    require(isinstance(evidence['source_repository'], str)
            and SOURCE_REPO_RE.fullmatch(evidence['source_repository'])
            and evidence['source_repository'] == trusted_source_repo,
            'publication evidence source_repository is untrusted')
    require(isinstance(evidence['source_commit'], str) and COMMIT_RE.fullmatch(evidence['source_commit']),
            'invalid publication evidence source_commit')
    require(isinstance(evidence['workflow_run_id'], str) and RUN_ID_RE.fullmatch(evidence['workflow_run_id']),
            'invalid publication evidence workflow_run_id')
    require(type(evidence['workflow_run_attempt']) is int and evidence['workflow_run_attempt'] >= 1,
            'invalid publication evidence workflow_run_attempt')
    require(evidence['candidate_manifest_sha256'] == binding['manifest_sha256'],
            'evidence candidate_manifest_sha256 must match sdk_binding manifest_sha256')
    require(evidence['native_verified'] is True, 'publication requires native_verified=true')
    require(evidence['security_verified'] is True, 'publication requires security_verified=true')
    return public_base


def validate_sdk_index(sdk_raw, publication):
    """Verify fetched sdk.json matches publication.json's sdk_binding and Builder digest."""
    binding = publication['sdk_binding']
    require(sha256_hex(sdk_raw) == binding['index_sha256'],
            'fetched sdk.json SHA256 differs from publication sdk_binding.index_sha256')
    sdk = parse_json_object(sdk_raw, 'sdk.json')
    require(sdk.get('schema_version') == 1 and sdk.get('kind') == SDK_BINDING_KIND,
            'invalid sdk.json schema_version or kind')
    require(sdk.get('snapshot') == publication['snapshot'],
            'sdk.json snapshot differs from publication.json')
    builder_info = sdk.get('builder')
    require(isinstance(builder_info, dict)
            and builder_info.get('digest') == publication['builder']['digest']
            and builder_info.get('architectures') == publication['builder']['architectures'],
            'sdk.json builder digest or architectures differ from publication.json')
    manifest_ref = sdk.get('manifestRef')
    expected_ref = {
        'url': binding['manifest_url'],
        'sha256': binding['manifest_sha256'],
        'size': binding['manifest_size'],
    }
    require(manifest_ref == expected_ref, 'sdk.json manifestRef differs from publication sdk_binding')
    return sdk


def _verify_pinned_ref(ref, label='image reference'):
    require(isinstance(ref, str) and IMAGE_REF_RE.fullmatch(ref),
            label + ' must be a complete tag@sha256:<64-hex> reference')
    tag = ref.split('@', 1)[0].rsplit(':', 1)[1]
    require(tag not in MUTABLE_TAGS, label + ' cannot use a mutable tag: ' + tag)
    return ref


def select(
    builder_repository=BUILDER_REPOSITORY,
    public_base=DEFAULT_PUBLIC_BASE,
    *,
    reader=None,
    fetch=None,
    trusted_source_repo=TRUSTED_SOURCE_REPOSITORY,
    verify_sdk_index=True,
    expected_run_repository=None,
):
    """Select the highest formal Builder semver tag qualified by Producer's publication.json.

    Tag existence alone NEVER qualifies a Builder. Never enumerates Run tags or
    independently picks a Run version; the paired Run is resolved exclusively via
    Builder's standard io.buildpacks.builder.metadata + verified publication.json.
    """
    require(isinstance(builder_repository, str) and builder_repository.endswith('/ubuntu-noble-builder'),
            'canonical ubuntu-noble-builder repository is required')
    _formal_registry(builder_repository.rsplit('/', 1)[0])
    public_base = checked_https_url(public_base, label='public_base')
    run_repo_expected = expected_run_repository or (builder_repository.rsplit('/', 1)[0] + '/ubuntu-noble-run')
    reader = reader or CraneReader()
    fetch = fetch or fetch_https_bytes

    tags = reader.list_tags(builder_repository)
    version_groups = ordered_versions(tags)
    require(version_groups, 'no formal semantic version Builder tags exist in ' + builder_repository)

    budget = _Budget()
    for aliases in version_groups:
        # Every equal-version alias MUST resolve to identical root digest.
        root_raw = None
        root_digest = None
        for alias in aliases:
            tag_ref = builder_repository + ':' + alias
            tag_digest = reader.get_digest(tag_ref)
            require(DIGEST_RE.fullmatch(tag_digest), 'invalid Builder tag digest')
            raw = budget.add(reader.get_manifest(tag_ref))
            actual_digest = _digest(raw)
            require(actual_digest == tag_digest, 'Builder tag manifest bytes differ from tag digest')
            require(root_digest is None or actual_digest == root_digest,
                    'equal-version Builder aliases resolve to conflicting digests')
            root_digest = actual_digest
            if root_raw is None:
                root_raw = raw

        # Walk Builder OCI graph (manifests + configs only; no layers downloaded).
        builder_ref_initial = builder_repository + ':' + aliases[0] + '@' + root_digest
        builder_graph, builder_configs = _graph(builder_ref_initial, reader, root_raw, budget)

        # Verify Builder capabilities (Schema 3/2/1) and cross-arch consistency + standard Run pointer.
        caps_by_arch = {}
        standard_refs = set()
        for arch in builder_graph['architectures']:
            cap = validate_capabilities(builder_configs[arch], arch)
            caps_by_arch[arch] = cap
            standard_refs.add(run_reference(builder_configs[arch]))
        require(len(standard_refs) == 1,
                'Builder architectures declare conflicting io.buildpacks.builder.metadata Run refs')
        declared_standard_run_ref = standard_refs.pop()

        cap_schemas = {cap['schema_version'] for cap in caps_by_arch.values()}
        cap_snapshots = {cap['snapshot'] for cap in caps_by_arch.values()}
        require(len(cap_schemas) == 1, 'Builder architectures disagree on capability schema_version')
        require(len(cap_snapshots) == 1, 'Builder architectures disagree on capability snapshot')
        cap_schema = cap_schemas.pop()
        cap_snapshot = cap_snapshots.pop()
        if cap_schema in (1, 2):
            cap_releases = {cap['release'] for cap in caps_by_arch.values()}
            require(len(cap_releases) == 1, 'Builder architectures disagree on legacy capability release')

        # Fetch Producer's content-addressed publication.json for this exact Builder root digest.
        pub_url = public_base + '/images/sha256/' + root_digest[7:] + '/publication.json'
        try:
            pub_raw = fetch(pub_url)
        except PublicationNotFound:
            # Tag existence alone NEVER qualifies a Builder; try next older formal version.
            continue

        publication = parse_json_object(pub_raw, 'publication.json')
        pub_base = validate_publication(publication, trusted_source_repo=trusted_source_repo)
        require(pub_base == public_base,
                'publication.json dependency_mirror public_base differs from configured public_base')
        require(publication['snapshot'] == cap_snapshot,
                'publication.json snapshot differs from Builder capability label snapshot')

        # Cross-verify publication.json builder section against fetched Builder OCI index/children.
        pub_builder = publication['builder']
        require(pub_builder['repository'] == builder_repository,
                'publication.json builder repository differs from selected repository')
        require(pub_builder['tag'] in aliases and parse_tag(pub_builder['tag']) == parse_tag(aliases[0]),
                'publication.json builder tag does not match selected formal tag group')
        require(pub_builder['digest'] == root_digest,
                'publication.json builder digest differs from fetched Builder OCI root')
        expected_builder_ref = builder_repository + ':' + pub_builder['tag'] + '@' + root_digest
        require(pub_builder['reference'] == expected_builder_ref,
                'publication.json builder reference differs from selected formal Builder')
        actual_builder_children = {
            arch: row['manifest_digest'] for arch, row in sorted(builder_graph['native'].items())
        }
        require(pub_builder['architectures'] == builder_graph['architectures']
                and pub_builder['children'] == actual_builder_children,
                'publication.json builder children differ from fetched Builder OCI index')

        # Cross-verify Run binding: standard metadata ref MUST match; never enumerate Run tags!
        pub_run = publication['run']
        require(pub_run['standard_metadata_ref'] == declared_standard_run_ref,
                'publication.json run.standard_metadata_ref differs from Builder io.buildpacks.builder.metadata')
        require(pub_run['repository'] == run_repo_expected,
                'publication.json run repository differs from canonical ubuntu-noble-run repository')
        _, pinned_std_digest = _parts(declared_standard_run_ref)
        if pinned_std_digest is not None:
            require(pinned_std_digest == pub_run['digest'],
                    'pinned standard Run metadata digest differs from publication.json run.digest')

        # Resolve paired Run directly from publication.json reference and verify tag + OCI graph.
        run_tag_ref = pub_run['repository'] + ':' + pub_run['tag']
        observed_run_digest = reader.get_digest(run_tag_ref)
        require(observed_run_digest == pub_run['digest'],
                'formal Run tag digest differs from publication.json run.digest')
        run_raw = budget.add(reader.get_manifest(pub_run['reference']))
        require(_digest(run_raw) == pub_run['digest'],
                'fetched Run manifest bytes differ from publication.json run.digest')
        run_graph, _ = _graph(pub_run['reference'], reader, run_raw, budget)
        actual_run_children = {
            arch: row['manifest_digest'] for arch, row in sorted(run_graph['native'].items())
        }
        require(pub_run['architectures'] == run_graph['architectures']
                and pub_run['children'] == actual_run_children,
                'publication.json run children differ from fetched Run OCI index')
        require(set(builder_graph['architectures']) <= set(run_graph['architectures']),
                'fetched Run architectures do not cover Builder architectures')

        # Optionally verify content-addressed sdk.json binding.
        if verify_sdk_index:
            sdk_raw = fetch(publication['sdk_binding']['index_url'])
            validate_sdk_index(sdk_raw, publication)

        frozen = {
            'schema_version': FROZEN_SELECTION_SCHEMA_VERSION,
            'kind': FROZEN_SELECTION_KIND,
            'snapshot': publication['snapshot'],
            'lock_sha256': publication['lock_sha256'],
            'dependency_mirror': publication['dependency_mirror'],
            'builder': {
                **pub_builder,
                'aliases': [builder_repository + ':' + alias + '@' + root_digest for alias in aliases],
                'capability_schema_version': cap_schema,
            },
            'run': dict(pub_run),
            'sdk_binding': dict(publication['sdk_binding']),
            'evidence': dict(publication['evidence']),
            'publication_url': pub_url,
            'publication_sha256': sha256_hex(pub_raw),
            'roi_inputs': {
                'cnb_manifest_sha256': publication['sdk_binding']['manifest_sha256'],
                'cnb_expected_builder': pub_builder['reference'],
                'cnb_expected_run': pub_run['reference'],
            },
        }
        return frozen

    raise ValueError('no formal CNB Builder version has verified producer publication evidence')


def parse_generated_go_constants(go_bytes):
    """Extract string const assignments from util/constants/cnb_release_generated.go."""
    text = go_bytes.decode('utf-8')
    constants = {}
    for match in re.finditer(r'^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*"([^"\n]*)"\s*$', text, re.MULTILINE):
        name, value = match.group(1), match.group(2)
        require(name not in constants, 'duplicate generated Go constant: ' + name)
        constants[name] = value
    return constants


def _validate_frozen_selection_doc(selection, *, trusted_source_repo=TRUSTED_SOURCE_REPOSITORY):
    require(isinstance(selection, dict)
            and selection.get('schema_version') == FROZEN_SELECTION_SCHEMA_VERSION
            and selection.get('kind') == FROZEN_SELECTION_KIND,
            'invalid cnb-frozen-selection.json header')
    builder_full = selection.get('builder')
    require(isinstance(builder_full, dict), 'frozen selection missing builder section')
    pub_projection = {
        'schema_version': PUBLICATION_SCHEMA_VERSION,
        'kind': PUBLICATION_KIND,
        'snapshot': selection.get('snapshot'),
        'lock_sha256': selection.get('lock_sha256'),
        'dependency_mirror': selection.get('dependency_mirror'),
        'builder': {k: builder_full.get(k) for k in PUBLICATION_BUILDER_FIELDS},
        'run': selection.get('run'),
        'sdk_binding': selection.get('sdk_binding'),
        'evidence': selection.get('evidence'),
    }
    validate_publication(pub_projection, trusted_source_repo=trusted_source_repo)
    require(isinstance(selection.get('publication_sha256'), str)
            and SHA256_RE.fullmatch(selection['publication_sha256']),
            'frozen selection missing valid publication_sha256')
    checked_https_url(selection.get('publication_url'), label='frozen selection publication_url')
    roi = selection.get('roi_inputs')
    expected_roi = {
        'cnb_manifest_sha256': selection['sdk_binding']['manifest_sha256'],
        'cnb_expected_builder': pub_projection['builder']['reference'],
        'cnb_expected_run': selection['run']['reference'],
    }
    require(roi == expected_roi, 'frozen selection roi_inputs diverge from frozen Builder/Run/SDK binding')
    return selection


def _same_image_identity(go_ref, manifest_ref):
    """Compare Go default image ref and manifest image ref (exact digest + repo tail + tag)."""
    _verify_pinned_ref(go_ref, 'generated Go image reference')
    _verify_pinned_ref(manifest_ref, 'manifest image reference')
    go_tail = go_ref.rsplit('/', 1)[-1]
    manifest_tail = manifest_ref.rsplit('/', 1)[-1]
    return go_tail == manifest_tail and go_ref.split('@', 1)[1] == manifest_ref.split('@', 1)[1]


def verify_frozen(
    repo_root,
    *,
    selection_path=None,
    expected_manifest_sha256=None,
    expected_lock_sha256=None,
    context_path=None,
    require_clean_git=True,
    trusted_source_repo=TRUSTED_SOURCE_REPOSITORY,
    git_runner=None,
):
    """Verify frozen CNB manifest, generated Go constants, and optional selection before compile.

    Prevents post-E2E late overwrites, version drift, missing Run/SDK bindings,
    and dirty generated files before native compilation begins.
    """
    repo_root = Path(repo_root).resolve()
    require(repo_root.is_dir(), 'repository root directory does not exist')

    if context_path is not None:
        context = parse_json_object(read_regular_file(context_path, label='release context'), 'release context')
        ctx_manifest_sha = context.get('online_manifest_sha256')
        ctx_lock_sha = context.get('lock_sha256')
        require(isinstance(ctx_manifest_sha, str) and SHA256_RE.fullmatch(ctx_manifest_sha),
                'release context missing valid online_manifest_sha256')
        require(isinstance(ctx_lock_sha, str) and SHA256_RE.fullmatch(ctx_lock_sha),
                'release context missing valid lock_sha256')
        if expected_manifest_sha256 is not None:
            require(expected_manifest_sha256 == ctx_manifest_sha,
                    'expected manifest SHA256 differs from release context')
        expected_manifest_sha256 = ctx_manifest_sha
        if expected_lock_sha256 is not None:
            require(expected_lock_sha256 == ctx_lock_sha,
                    'expected lock SHA256 differs from release context')
        expected_lock_sha256 = ctx_lock_sha

    manifest_path = repo_root / 'hack/cnb-release/cnb-release.json'
    manifest_raw = read_regular_file(manifest_path, label='hack/cnb-release/cnb-release.json', root=repo_root)
    actual_manifest_sha = sha256_hex(manifest_raw)
    if expected_manifest_sha256 is not None:
        require(SHA256_RE.fullmatch(expected_manifest_sha256), 'invalid expected_manifest_sha256')
        require(actual_manifest_sha == expected_manifest_sha256,
                'frozen cnb-release.json SHA256 differs from expected exact-source hash')
    manifest = parse_json_object(manifest_raw, 'cnb-release.json')

    snapshot = manifest.get('snapshot')
    require(isinstance(snapshot, str) and SNAPSHOT_RE.fullmatch(snapshot),
            'frozen cnb-release.json missing valid snapshot')
    manifest_lock_sha = manifest.get('lock_sha256')
    require(isinstance(manifest_lock_sha, str) and SHA256_RE.fullmatch(manifest_lock_sha),
            'frozen cnb-release.json missing valid lock_sha256')

    lock_path = repo_root / 'hack/cnb-release/lock.json'
    if lock_path.exists() or expected_lock_sha256 is not None:
        lock_raw = read_regular_file(lock_path, label='hack/cnb-release/lock.json', root=repo_root)
        actual_lock_sha = sha256_hex(lock_raw)
        require(actual_lock_sha == manifest_lock_sha,
                'hack/cnb-release/lock.json SHA256 differs from cnb-release.json lock_sha256')
        if expected_lock_sha256 is not None:
            require(SHA256_RE.fullmatch(expected_lock_sha256) and actual_lock_sha == expected_lock_sha256,
                    'hack/cnb-release/lock.json SHA256 differs from expected exact-source lock hash')

    mirror = checked_https_url(manifest.get('dependency_mirror'), label='cnb-release.json dependency_mirror')
    require(mirror.endswith('/releases/' + snapshot + '/dependencies'),
            'cnb-release.json dependency_mirror differs from snapshot')

    images = manifest.get('images')
    require(isinstance(images, dict) and 'builder' in images and 'run' in images,
            'frozen cnb-release.json must bind both builder and run images')
    builder_ref = _verify_pinned_ref(images['builder'], 'cnb-release.json images.builder')
    run_ref = _verify_pinned_ref(images['run'], 'cnb-release.json images.run')

    generated = manifest.get('generated_files')
    require(isinstance(generated, dict) and 0 < len(generated) <= 64,
            'frozen cnb-release.json must list non-empty generated_files')
    require('util/constants/cnb_release_generated.go' in generated,
            'frozen cnb-release.json must cover util/constants/cnb_release_generated.go')

    checked_files = ['hack/cnb-release/cnb-release.json', 'util/constants/cnb_release_generated.go']
    if lock_path.exists():
        checked_files.append('hack/cnb-release/lock.json')
    for rel_path, expected_file_sha in generated.items():
        require(isinstance(rel_path, str) and re.fullmatch(r'[A-Za-z0-9_./-]+', rel_path)
                and all(part not in ('', '.', '..') for part in rel_path.split('/')),
                'unsafe generated_files path: ' + str(rel_path))
        require(isinstance(expected_file_sha, str) and SHA256_RE.fullmatch(expected_file_sha),
                'invalid generated_files SHA256 for ' + rel_path)
        actual_bytes = read_regular_file(repo_root / rel_path, label=rel_path, root=repo_root)
        require(sha256_hex(actual_bytes) == expected_file_sha,
                'generated source file modified or out of sync with cnb-release.json: ' + rel_path)
        if rel_path not in checked_files:
            checked_files.append(rel_path)

    go_bytes = read_regular_file(repo_root / 'util/constants/cnb_release_generated.go',
                                 label='util/constants/cnb_release_generated.go', root=repo_root)
    go_consts = parse_generated_go_constants(go_bytes)
    require(go_consts.get('CNBDependencyMirror') == manifest['dependency_mirror'],
            'CNBDependencyMirror in generated Go differs from cnb-release.json')
    require(go_consts.get('CNBReleaseLockSHA256') == manifest_lock_sha,
            'CNBReleaseLockSHA256 in generated Go differs from cnb-release.json')
    require(_same_image_identity(go_consts.get('CNBBuilderImage'), builder_ref),
            'CNBBuilderImage in generated Go differs from cnb-release.json')
    require(_same_image_identity(go_consts.get('CNBRunImage'), run_ref),
            'CNBRunImage in generated Go differs from cnb-release.json')

    # Check frozen selection receipt if explicitly passed or committed in repo.
    default_selection = repo_root / 'hack/cnb-release/cnb-frozen-selection.json'
    resolved_selection_path = Path(selection_path) if selection_path is not None else (
        default_selection if default_selection.exists() else None
    )
    selection = None
    if resolved_selection_path is not None:
        selection_raw = read_regular_file(resolved_selection_path, label='cnb-frozen-selection.json')
        selection = _validate_frozen_selection_doc(
            parse_json_object(selection_raw, 'cnb-frozen-selection.json'),
            trusted_source_repo=trusted_source_repo,
        )
        require(selection['snapshot'] == snapshot,
                'frozen selection snapshot differs from cnb-release.json')
        require(selection['lock_sha256'] == manifest_lock_sha,
                'frozen selection lock_sha256 differs from cnb-release.json')
        require(selection['dependency_mirror'] == manifest['dependency_mirror'],
                'frozen selection dependency_mirror differs from cnb-release.json')
        require(go_consts.get('CNBBuilderImage') == selection['builder']['reference'],
                'CNBBuilderImage in generated Go differs from frozen formal Builder reference')
        require(go_consts.get('CNBRunImage') == selection['run']['reference'],
                'CNBRunImage in generated Go differs from frozen formal Run reference')
        require(builder_ref == selection['builder']['reference'],
                'cnb-release.json images.builder differs from frozen formal Builder reference')
        require(run_ref == selection['run']['reference'],
                'cnb-release.json images.run differs from frozen formal Run reference')
        try:
            rel_sel = resolved_selection_path.resolve().relative_to(repo_root).as_posix()
            if rel_sel not in checked_files:
                checked_files.append(rel_sel)
        except ValueError:
            pass

    if require_clean_git and (repo_root / '.git').exists():
        argv = ['git', '-C', str(repo_root), 'status', '--porcelain', '--', *checked_files]
        if git_runner is not None:
            status_out = git_runner(argv)
        else:
            try:
                done = subprocess.run(argv, env=_safe_command_env(), capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                raise ValueError('git cleanliness check failed') from None
            require(done.returncode == 0, 'git status check failed on frozen CNB files')
            status_out = done.stdout
        require(not status_out.strip(),
                'frozen CNB manifest or generated Go files have uncommitted modifications (post-E2E overwrite rejected)')

    return {
        'verified': True,
        'snapshot': snapshot,
        'manifest_sha256': actual_manifest_sha,
        'lock_sha256': manifest_lock_sha,
        'builder': go_consts['CNBBuilderImage'],
        'run': go_consts['CNBRunImage'],
        'dependency_mirror': manifest['dependency_mirror'],
        'selection_verified': selection is not None,
        'roi_inputs': {
            'cnb_manifest_sha256': actual_manifest_sha,
            'cnb_expected_builder': builder_ref,
            'cnb_expected_run': run_ref,
        },
    }


def extract_roi_inputs(
    manifest_path,
    *,
    selection_path=None,
    expected_manifest_sha256=None,
    generated_go_path=None,
    trusted_source_repo=TRUSTED_SOURCE_REPOSITORY,
):
    """Extract the exact 3 required ROI CNB bindings from one frozen release."""
    manifest_raw = read_regular_file(manifest_path, label='cnb-release.json')
    manifest_sha = sha256_hex(manifest_raw)
    if expected_manifest_sha256 is not None:
        require(SHA256_RE.fullmatch(expected_manifest_sha256) and manifest_sha == expected_manifest_sha256,
                'cnb-release.json SHA256 differs from expected frozen manifest SHA256')
    manifest = parse_json_object(manifest_raw, 'cnb-release.json')
    images = manifest.get('images')
    require(isinstance(images, dict) and 'builder' in images and 'run' in images,
            'cnb-release.json must provide pinned builder and run references for ROI')
    expected_builder = _verify_pinned_ref(images['builder'], 'cnb_expected_builder')
    expected_run = _verify_pinned_ref(images['run'], 'cnb_expected_run')

    if selection_path is not None:
        selection = _validate_frozen_selection_doc(
            parse_json_object(read_regular_file(selection_path, label='cnb-frozen-selection.json'),
                              'cnb-frozen-selection.json'),
            trusted_source_repo=trusted_source_repo,
        )
        require(selection['builder']['reference'] == expected_builder,
                'cnb-release.json builder differs from cnb-frozen-selection.json')
        require(selection['run']['reference'] == expected_run,
                'cnb-release.json run differs from cnb-frozen-selection.json')

    if generated_go_path is not None:
        go_consts = parse_generated_go_constants(
            read_regular_file(generated_go_path, label='cnb_release_generated.go')
        )
        require(_same_image_identity(go_consts.get('CNBBuilderImage'), expected_builder),
                'generated Go CNBBuilderImage differs from cnb-release.json')
        require(_same_image_identity(go_consts.get('CNBRunImage'), expected_run),
                'generated Go CNBRunImage differs from cnb-release.json')

    return {
        'cnb_manifest_sha256': manifest_sha,
        'cnb_expected_builder': expected_builder,
        'cnb_expected_run': expected_run,
    }


def verify_elf_linux(path, expected_arch):
    """Verify binary is an ELF64 little-endian Linux executable for amd64 or arm64."""
    require(expected_arch in ARCH_SET, 'unsupported ROI binary architecture')
    path = Path(path)
    require(path.is_file() and not path.is_symlink() and 64 <= path.stat().st_size <= MAX_BINARY_BYTES,
            'bounded regular ROI binary file required')
    with path.open('rb') as stream:
        header = stream.read(64)
    expected_machine = {'amd64': 62, 'arm64': 183}[expected_arch]
    require(header[:6] == b'\x7fELF\x02\x01' and int.from_bytes(header[18:20], 'little') == expected_machine,
            'ROI binary ELF header does not match Linux ' + expected_arch)


def parse_go_version_m(output_text):
    """Parse `go version -m <binary>` output into structured module and build settings."""
    require(isinstance(output_text, str) and output_text.strip(), 'empty go version -m output')
    module_path = None
    settings = {}
    for line in output_text.splitlines():
        parts = line.split('\t')
        if len(parts) >= 3 and parts[0] == '':
            kind = parts[1]
            if kind == 'path' and module_path is None:
                module_path = parts[2].strip()
            elif kind == 'build':
                entry = parts[2].strip()
                if '=' in entry:
                    key, value = entry.split('=', 1)
                    settings[key] = value
                else:
                    settings[entry] = 'true'
    return {'path': module_path, 'settings': settings}


def verify_roi_binary_buildinfo(
    binary_path,
    expected_commit,
    expected_arch,
    *,
    release_version=None,
    expected_sha256=None,
    require_trimpath=True,
    runner=None,
    go_bin='go',
):
    """Verify Linux ELF, SHA256, and `go version -m` buildinfo (vcs.revision, vcs.modified=false)."""
    require(isinstance(expected_commit, str) and COMMIT_RE.fullmatch(expected_commit),
            'full 40-hex reviewed ROI commit SHA required')
    verify_elf_linux(binary_path, expected_arch)
    binary_path = Path(binary_path)
    digest_hex = hashlib.sha256()
    with binary_path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest_hex.update(chunk)
    actual_sha = digest_hex.hexdigest()
    if expected_sha256 is not None:
        require(SHA256_RE.fullmatch(expected_sha256) and actual_sha == expected_sha256,
                'ROI binary SHA256 differs from expected digest')

    argv = [go_bin, 'version', '-m', str(binary_path)]
    if runner is not None:
        done_stdout = runner(argv)
        text = done_stdout.decode('utf-8') if isinstance(done_stdout, bytes) else str(done_stdout)
    else:
        try:
            done = subprocess.run(argv, env=_safe_command_env(), capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('go version -m execution failed') from None
        require(done.returncode == 0, 'go version -m failed for ROI binary')
        text = done.stdout.decode('utf-8', errors='replace')

    parsed = parse_go_version_m(text)
    settings = parsed['settings']
    require(settings.get('GOOS') == 'linux', 'ROI binary GOOS must be linux')
    require(settings.get('GOARCH') == expected_arch, 'ROI binary GOARCH differs from ' + expected_arch)
    require(settings.get('vcs') == 'git', 'ROI binary missing git VCS buildinfo')
    require(settings.get('vcs.revision') == expected_commit,
            'ROI binary vcs.revision differs from reviewed ROI commit')
    require(settings.get('vcs.modified') == 'false',
            'ROI binary was built from a dirty source tree (vcs.modified != false)')
    if require_trimpath:
        require(settings.get('-trimpath') == 'true', 'ROI binary must be built with -trimpath')
    if parsed['path'] is not None:
        require(parsed['path'] == ROI_MODULE_PATH, 'ROI binary module path differs from ' + ROI_MODULE_PATH)
    if release_version is not None and '-ldflags' in settings:
        ldflags = settings['-ldflags']
        expected_rbd = ROI_VERSION_PKG + '.RainbondVersion=' + release_version
        expected_git = ROI_VERSION_PKG + '.GitCommit=' + expected_commit
        require(expected_rbd in ldflags,
                'ROI binary -ldflags missing exact RainbondVersion=' + release_version)
        require(expected_git in ldflags,
                'ROI binary -ldflags missing exact GitCommit=' + expected_commit)
    return {
        'architecture': expected_arch,
        'sha256': actual_sha,
        'size': binary_path.stat().st_size,
        'vcs_revision': settings['vcs.revision'],
        'vcs_modified': False,
        'goos': settings['GOOS'],
        'goarch': settings['GOARCH'],
        'module_path': parsed['path'],
    }


def _default_gh_api(method, path, body=None):
    require(path.startswith('repos/') and '..' not in path and '\\' not in path, 'invalid GitHub API path')
    argv = ['gh', 'api', '-X', method, '-H', 'X-GitHub-Api-Version: 2026-03-10', path]
    raw_in = None
    if body is not None:
        argv.extend(['--input', '-'])
        raw_in = canonical_bytes(body)
    try:
        done = subprocess.run(argv, input=raw_in, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('GitHub API request failed or timed out') from None
    require(done.returncode == 0 and len(done.stdout) <= METADATA_LIMIT,
            'GitHub API request failed for ' + path)
    return json.loads(done.stdout.decode('utf-8')) if done.stdout.strip() else {}


def _default_watch_run(roi_repo, run_id):
    done = subprocess.run(
        ['gh', 'run', 'watch', str(run_id), '--repo', roi_repo, '--interval', '30', '--exit-status'],
        capture_output=True,
        timeout=5400,
    )
    require(done.returncode == 0, 'ROI release workflow run failed: ' + str(run_id))


def _check_published_roi_pair(urls, roi_sha, release_tag, *, fetch=None, buildinfo_runner=None, go_bin='go'):
    fetch = fetch or (lambda url: fetch_https_bytes(url, limit=MAX_BINARY_BYTES))
    results = {}
    with tempfile.TemporaryDirectory(prefix='roi-binary-verify-') as folder:
        for arch in ARCHES:
            url = checked_https_url(urls[arch], label='ROI public URL (' + arch + ')')
            raw = fetch(url)
            target = Path(folder) / ('roi-' + arch)
            target.write_bytes(raw)
            results[arch] = verify_roi_binary_buildinfo(
                target,
                roi_sha,
                arch,
                release_version=release_tag,
                runner=buildinfo_runner,
                go_bin=go_bin,
            )
    require(results['amd64']['sha256'] != results['arm64']['sha256'],
            'published amd64 and arm64 ROI binaries cannot be identical')
    return results


def dispatch_roi_release(
    *,
    roi_repo,
    roi_workflow,
    roi_sha,
    release_tag,
    manifest_path,
    public_urls,
    expected_manifest_sha256=None,
    dispatch_ref=None,
    api=None,
    watch_run=None,
    fetch_binary=None,
    buildinfo_runner=None,
    go_bin='go',
    verify_after_dispatch=True,
):
    """Verify or dispatch ROI release from the exact reviewed ROI commit with 3 frozen CNB inputs.

    Never dispatches mutable `--ref main`, never uses timestamp run lookup, and
    never uses `strings(TAG)` as a skip check.
    """
    require(isinstance(roi_repo, str) and SOURCE_REPO_RE.fullmatch(roi_repo), 'invalid ROI repository')
    require(isinstance(roi_workflow, str) and WORKFLOW_NAME_RE.fullmatch(roi_workflow), 'invalid ROI workflow filename')
    require(isinstance(roi_sha, str) and COMMIT_RE.fullmatch(roi_sha), 'exact 40-hex reviewed ROI SHA required')
    require(isinstance(release_tag, str) and RELEASE_TAG_RE.fullmatch(release_tag),
            'formal Rainbond release tag vX.Y.Z-release required')
    require(isinstance(public_urls, dict) and set(public_urls) == ARCH_SET,
            'both amd64 and arm64 ROI public URLs are required')
    require(isinstance(dispatch_ref, str) and dispatch_ref,
            'immutable ROI tag --dispatch-ref is required (GitHub workflow_dispatch rejects raw commit SHAs)')
    target_ref = dispatch_ref
    require(target_ref not in ('main', 'master', 'HEAD')
            and not target_ref.startswith('refs/')
            and '..' not in target_ref
            and DISPATCH_TAG_RE.fullmatch(target_ref)
            and not COMMIT_RE.fullmatch(target_ref),
            'refusing mutable or non-tag ROI dispatch ref; an immutable reviewed tag name is required')

    cnb_inputs = extract_roi_inputs(
        manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )

    # Skip ONLY when BOTH published amd64 and arm64 binaries already prove exact
    # ELF + go version -m (vcs.revision == roi_sha, vcs.modified=false, RainbondVersion == release_tag).
    try:
        already_published = _check_published_roi_pair(
            public_urls, roi_sha, release_tag,
            fetch=fetch_binary, buildinfo_runner=buildinfo_runner, go_bin=go_bin,
        )
        return {
            'schema_version': 1,
            'kind': 'rainbond-roi-publish-receipt',
            'status': 'already_published',
            'roi_repository': roi_repo,
            'roi_source_commit': roi_sha,
            'dispatch_ref': target_ref,
            'tag': release_tag,
            'cnb_inputs': cnb_inputs,
            'run_id': None,
            'run_url': '',
            'binaries': already_published,
        }
    except (ValueError, OSError):
        pass

    api = api or _default_gh_api
    watch_run = watch_run or _default_watch_run

    # Verify exact reviewed ROI commit exists, workflow is active, and dispatch_ref is an actual tag resolving to roi_sha.
    commit_obj = api('GET', 'repos/' + roi_repo + '/commits/' + roi_sha, None)
    require(isinstance(commit_obj, dict) and commit_obj.get('sha') == roi_sha,
            'reviewed ROI commit not found in ' + roi_repo)
    wf_obj = api('GET', 'repos/' + roi_repo + '/actions/workflows/' + roi_workflow, None)
    require(isinstance(wf_obj, dict)
            and wf_obj.get('path') == '.github/workflows/' + roi_workflow
            and wf_obj.get('state') == 'active',
            'ROI release workflow is not installed/active')

    tag_ref = api('GET', 'repos/' + roi_repo + '/git/ref/tags/' + target_ref, None)
    require(isinstance(tag_ref, dict) and tag_ref.get('ref') == 'refs/tags/' + target_ref,
            'ROI dispatch ref is not an existing tag in ' + roi_repo + ': ' + target_ref)
    resolved = api('GET', 'repos/' + roi_repo + '/commits/' + target_ref, None)
    require(isinstance(resolved, dict) and resolved.get('sha') == roi_sha,
            'ROI dispatch ref no longer resolves to reviewed commit ' + roi_sha)

    payload = {
        'ref': target_ref,
        'inputs': {
            'tag': release_tag,
            'cnb_manifest_sha256': cnb_inputs['cnb_manifest_sha256'],
            'cnb_expected_builder': cnb_inputs['cnb_expected_builder'],
            'cnb_expected_run': cnb_inputs['cnb_expected_run'],
        },
        'return_run_details': True,
    }
    receipt = api('POST', 'repos/' + roi_repo + '/actions/workflows/' + roi_workflow + '/dispatches', payload)
    run_id = receipt.get('workflow_run_id') if isinstance(receipt, dict) else None
    require(type(run_id) is int and run_id > 0,
            'ROI workflow dispatch did not return exact workflow_run_id (timestamp lookup refused)')

    run_info = api('GET', 'repos/' + roi_repo + '/actions/runs/' + str(run_id), None)
    require(isinstance(run_info, dict)
            and run_info.get('head_sha') == roi_sha
            and run_info.get('event') == 'workflow_dispatch'
            and run_info.get('path') == '.github/workflows/' + roi_workflow,
            'dispatched ROI run head_sha or workflow differs from reviewed commit')

    watch_run(roi_repo, run_id)

    final_run = api('GET', 'repos/' + roi_repo + '/actions/runs/' + str(run_id), None)
    require(isinstance(final_run, dict)
            and final_run.get('head_sha') == roi_sha
            and final_run.get('status') == 'completed'
            and final_run.get('conclusion') == 'success',
            'ROI release run did not complete successfully at the reviewed commit')

    binaries = None
    if verify_after_dispatch:
        binaries = _check_published_roi_pair(
            public_urls, roi_sha, release_tag,
            fetch=fetch_binary, buildinfo_runner=buildinfo_runner, go_bin=go_bin,
        )

    return {
        'schema_version': 1,
        'kind': 'rainbond-roi-publish-receipt',
        'status': 'dispatched',
        'roi_repository': roi_repo,
        'roi_source_commit': roi_sha,
        'dispatch_ref': target_ref,
        'tag': release_tag,
        'cnb_inputs': cnb_inputs,
        'run_id': run_id,
        'run_url': 'https://github.com/' + roi_repo + '/actions/runs/' + str(run_id),
        'binaries': binaries,
    }


def _write_output(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(value))


def _emit_github_output(mapping):
    out = os.environ.get('GITHUB_OUTPUT')
    if not out:
        return
    with open(out, 'a', encoding='utf-8') as stream:
        for key, value in mapping.items():
            text = str(value)
            require('\n' not in text and '\r' not in text, 'multiline GitHub output value rejected: ' + key)
            stream.write(key + '=' + text + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)

    sel = subparsers.add_parser('select', help='Resolve latest qualified formal Builder + paired Run')
    sel.add_argument('--builder-repository', default=BUILDER_REPOSITORY)
    sel.add_argument('--public-base', default=DEFAULT_PUBLIC_BASE)
    sel.add_argument('--trusted-source-repo', default=TRUSTED_SOURCE_REPOSITORY)
    sel.add_argument('--skip-sdk-index', action='store_true')
    sel.add_argument('--output', required=True)

    vf = subparsers.add_parser('verify-frozen', help='Verify committed/frozen CNB selection before native compile')
    vf.add_argument('--repo', default='.')
    vf.add_argument('--selection')
    vf.add_argument('--context')
    vf.add_argument('--expected-manifest-sha256')
    vf.add_argument('--expected-lock-sha256')
    vf.add_argument('--no-git-check', action='store_true')
    vf.add_argument('--trusted-source-repo', default=TRUSTED_SOURCE_REPOSITORY)
    vf.add_argument('--output')

    ri = subparsers.add_parser('roi-inputs', help='Extract exact 3 required ROI CNB bindings from frozen release')
    ri.add_argument('--manifest', required=True)
    ri.add_argument('--selection')
    ri.add_argument('--generated-go')
    ri.add_argument('--expected-manifest-sha256')
    ri.add_argument('--format', choices=('json', 'github-output'), default='json')
    ri.add_argument('--output')

    vb = subparsers.add_parser('verify-roi-binary', help='Verify Linux ROI ELF + go version -m buildinfo')
    vb.add_argument('--binary', required=True)
    vb.add_argument('--expected-commit', required=True)
    vb.add_argument('--architecture', choices=ARCHES, required=True)
    vb.add_argument('--release-version')
    vb.add_argument('--expected-sha256')
    vb.add_argument('--output')

    dr = subparsers.add_parser('dispatch-roi', help='Verify or dispatch exact-commit ROI release with 3 frozen CNB inputs')
    dr.add_argument('--roi-repo', required=True)
    dr.add_argument('--roi-workflow', default='release-from-rainbond.yml')
    dr.add_argument('--roi-sha', required=True)
    dr.add_argument('--tag', required=True)
    dr.add_argument('--manifest', required=True)
    dr.add_argument('--expected-manifest-sha256')
    dr.add_argument('--public-url-amd64', required=True)
    dr.add_argument('--public-url-arm64', required=True)
    dr.add_argument('--dispatch-ref', required=True)
    dr.add_argument('--output')

    args = parser.parse_args(argv)
    if args.command == 'select':
        result = select(
            args.builder_repository,
            args.public_base,
            trusted_source_repo=args.trusted_source_repo,
            verify_sdk_index=not args.skip_sdk_index,
        )
        _write_output(args.output, result)
        return result

    if args.command == 'verify-frozen':
        result = verify_frozen(
            args.repo,
            selection_path=args.selection,
            expected_manifest_sha256=args.expected_manifest_sha256,
            expected_lock_sha256=args.expected_lock_sha256,
            context_path=args.context,
            require_clean_git=not args.no_git_check,
            trusted_source_repo=args.trusted_source_repo,
        )
        if args.output:
            _write_output(args.output, result)
        return result

    if args.command == 'roi-inputs':
        result = extract_roi_inputs(
            args.manifest,
            selection_path=args.selection,
            expected_manifest_sha256=args.expected_manifest_sha256,
            generated_go_path=args.generated_go,
        )
        if args.output:
            _write_output(args.output, result)
        if args.format == 'github-output':
            _emit_github_output(result)
            for key, value in sorted(result.items()):
                print(key + '=' + value)
        else:
            print(canonical_bytes(result).decode('utf-8'), end='')
        return result

    if args.command == 'verify-roi-binary':
        result = verify_roi_binary_buildinfo(
            args.binary,
            args.expected_commit,
            args.architecture,
            release_version=args.release_version,
            expected_sha256=args.expected_sha256,
        )
        if args.output:
            _write_output(args.output, result)
        print(canonical_bytes(result).decode('utf-8'), end='')
        return result

    result = dispatch_roi_release(
        roi_repo=args.roi_repo,
        roi_workflow=args.roi_workflow,
        roi_sha=args.roi_sha,
        release_tag=args.tag,
        manifest_path=args.manifest,
        public_urls={'amd64': args.public_url_amd64, 'arm64': args.public_url_arm64},
        expected_manifest_sha256=args.expected_manifest_sha256,
        dispatch_ref=args.dispatch_ref,
    )
    if args.output:
        _write_output(args.output, result)
    _emit_github_output({
        'url': result['run_url'],
        'status': result['status'],
        'roi_sha': result['roi_source_commit'],
    })
    print(canonical_bytes(result).decode('utf-8'), end='')
    return result


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit('CNB formal selector rejected: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None

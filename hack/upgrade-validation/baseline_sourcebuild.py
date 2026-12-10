"""Verify original official-6.12 Dockerfile inputs; never claim platform success.

The inventory hash is SHA256 of canonical JSON (sorted keys, compact separators)
for archive_ref.file -> {sha256, size}. OCI layers are hashed in bounded chunks;
only graph metadata is read into memory. Downloads belong to the assets helper.
"""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT/'hack/cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire

BASELINE = 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
BUILDKIT = 'registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.12.0'
SOURCE_PATH = 'config/configs/rbdcomponent/chaos_config.go'
TEMPLATE_PATH = 'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in'
APP_BASE_TOKEN = b'@@APP_BASE@@'
IMAGE = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
LAYER = 'application/vnd.oci.image.layer.v1.tar'
INDEX_TYPES = {'application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE_TYPES = {IMAGE, 'application/vnd.docker.distribution.manifest.v2+json'}
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
PIN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}\Z')
MAX_ARCHIVE = 40 * 1024**3
MAX_METADATA = 4 * 1024**2
MAX_NODES = 50000
MAX_GRAPH_METADATA = 64 * 1024**2


class Blocked(ValueError):
    """Fixed, non-sensitive diagnostics suitable for public evidence."""


def require(value, reason='baseline sourcebuild materials rejected'):
    if not value: raise Blocked(reason)


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
def sha(raw): return hashlib.sha256(raw).hexdigest()


def _json(raw):
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA, 'bounded original sourcebuild metadata required')
    def pairs(rows):
        value = {}
        for key, item in rows:
            require(key not in value, 'duplicate sourcebuild metadata fields rejected'); value[key] = item
        return value
    value = json.loads(raw, object_pairs_hook=pairs)
    require(isinstance(value, dict), 'original sourcebuild metadata object required')
    return value


def _path(value):
    path = Path(value).absolute()
    require('..' not in path.parts and not any(p.is_symlink() for p in (path, *path.parents)),
            'linked sourcebuild paths rejected')
    require(path.resolve() == path, 'canonical sourcebuild path required')
    return path


def _file_sha(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for body in iter(lambda: stream.read(1024**2), b''): value.update(body)
    return value.hexdigest()


def _baseline_source():
    environment = dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0')
    result = subprocess.run(['git', '--no-replace-objects', '-C', str(ROOT), 'show', BASELINE+':'+SOURCE_PATH],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, timeout=20)
    require(result.returncode == 0 and 0 < len(result.stdout) <= MAX_METADATA,
            'fixed official 6.12 source object unavailable')
    return result.stdout


def _recipe_source(candidate):
    require(c.commit(candidate), 'reviewed candidate recipe source required')
    path = _path(ROOT/TEMPLATE_PATH)
    require(path.is_file() and path.stat().st_nlink == 1 and 0 < path.stat().st_size <= MAX_METADATA,
            'bounded regular candidate recipe template required')
    raw = path.read_bytes()
    environment = dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0')
    result = subprocess.run(['git', '--no-replace-objects', '-C', str(ROOT), 'show', candidate+':'+TEMPLATE_PATH],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, timeout=20)
    require(result.returncode == 0 and raw == result.stdout, 'recipe template differs from reviewed candidate source')
    return raw


def _recipe(value, app_base, candidate):
    c.exact(value, ('template_path', 'template_sha256', 'app_base_reference', 'original_dockerfile_sha256'))
    require(value['template_path'] == TEMPLATE_PATH and c.digest(value['template_sha256'])
            and c.digest(value['original_dockerfile_sha256']) and value['app_base_reference'] == app_base,
            'exact original sourcebuild recipe identity required')
    template = _recipe_source(candidate)
    require(isinstance(template, bytes) and 0 < len(template) <= MAX_METADATA
            and sha(template) == value['template_sha256'], 'original sourcebuild recipe template hash differs')
    require(template.count(APP_BASE_TOKEN) == 1 and template.splitlines()[0] == b'FROM @@APP_BASE@@'
            and re.findall(rb'(?im)^[ \t]*FROM[ \t]+([^\r\n]+)', template) == [APP_BASE_TOKEN],
            'one exact application-base FROM token required')
    rendered = template.replace(APP_BASE_TOKEN, app_base.encode('ascii'))
    require(b'@@' not in rendered and sha(rendered) == value['original_dockerfile_sha256'],
            'original Dockerfile rendering or placeholders differ')
    return copy.deepcopy(value)


def _assets_helper():
    path = _path(ROOT/'hack/offline-acceptance-assets/assets.py')
    require(path.is_file(), 'canonical sourcebuild asset helper unavailable')
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location('_baseline_sourcebuild_assets', path)
    require(spec is not None and spec.loader is not None, 'canonical sourcebuild asset helper unavailable')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    require(callable(getattr(getattr(module, 'artifact_metadata', None), 'read', None))
            and callable(getattr(module, 'original_job', None)) and callable(getattr(module, 'download_binary', None)),
            'canonical bounded sourcebuild asset helper unavailable')
    return module


def _caller(expected, environment):
    candidate = expected.get('source_commits', {}).get('rainbond')
    require(c.commit(candidate) and environment.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
            and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and environment.get('GITHUB_REF') == 'refs/heads/main'
            and environment.get('GITHUB_SHA') == environment.get('GITHUB_WORKFLOW_SHA') == candidate,
            'official current-candidate sourcebuild caller required')
    require(all(re.fullmatch('[1-9][0-9]*', environment.get(key, '')) for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')),
            'actual sourcebuild caller run and attempt required')
    allowed = environment.get('OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS', '')
    workflows = re.split(r'[\s,]+', allowed.strip()) if isinstance(allowed, str) else []
    require(0 < len(workflows) <= 16 and all(re.fullmatch(r'\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml', row) for row in workflows),
            'explicit baseline sourcebuild workflow allowlist required')
    return candidate, set(workflows)


def _reference(reference, maximum=MAX_METADATA):
    c.validate_ref(reference, max_bytes=maximum)
    require(reference['kind'] == 'github_artifact' and reference['repository'] == 'goodrain/rainbond',
            'original official sourcebuild artifact required')


def _profile(value, reference, expected, architecture, environment, reader, helper):
    c.exact(value, ('schema_version', 'kind', 'complete', 'core_commit', 'architecture', 'strategy', 'producer',
                    'job_id', 'folder_inventory_sha256', 'sdk_inventory_sha256', 'images', 'archives', 'recipe'))
    candidate, workflows = _caller(expected, environment)
    require(type(value['schema_version']) is int and value['schema_version'] == 1
            and value['kind'] == 'rainbond-official612-sourcebuild-materials' and value['complete'] is True
            and value['core_commit'] == BASELINE and architecture in ('amd64', 'arm64')
            and value['architecture'] == architecture and value['strategy'] == 'dockerfile'
            and value['sdk_inventory_sha256'] is None and c.digest(value['folder_inventory_sha256']),
            'complete official 6.12 Dockerfile sourcebuild profile required')
    producer = value['producer']; c.validate_identity(producer)
    require(producer['repository'] == 'goodrain/rainbond' and producer['source_sha'] == candidate
            and producer['workflow_path'] in workflows and c.positive(value['job_id']),
            'original sourcebuild producer differs from reviewed candidate')
    require(all(reference[key] == producer[key] for key in ('repository', 'run_id', 'attempt')),
            'sourcebuild receipt belongs to another producer attempt')
    require(producer['run_id'] != int(environment['GITHUB_RUN_ID']), 'sourcebuild caller cannot be its own completed producer')
    records = reader.records(producer)
    require(records['run'].get('head_branch') == 'main', 'original sourcebuild producer must run on main')
    c.validate_jobs(records, producer, {'sourcebuild-materials': value['job_id']}, final_parent=True)
    images = value['images']; c.exact(images, ('buildkit', 'app-base'))
    for role, image in images.items():
        c.exact(image, ('reference', 'native_manifest_digest', 'config_digest', *(['configured_reference'] if role == 'buildkit' else [])))
        require(isinstance(image['reference'], str) and PIN.fullmatch(image['reference'])
                and all(isinstance(image[key], str) and DIGEST.fullmatch(image[key])
                        for key in ('native_manifest_digest', 'config_digest')), 'immutable independent sourcebuild image profiles required')
    _recipe(value['recipe'], images['app-base']['reference'], candidate)
    old = _baseline_source()
    defaults = re.findall(rb'BuildKitImage,\s*"buildkit-image",\s*"([^"\r\n]+)"', old)
    require(defaults == [BUILDKIT.encode()] and images['buildkit']['configured_reference'] == BUILDKIT
            and images['buildkit']['reference'].split('@', 1)[0] == BUILDKIT,
            'BuildKit must match the fixed official 6.12 source default')
    require(images['app-base']['reference'].split('@', 1)[0] != BUILDKIT,
            'application base must have its own independent immutable reference')
    archives = value['archives']; require(isinstance(archives, list) and 0 < len(archives) <= 2, 'bounded original OCI archives required')
    inventory = {}; archive_identity = None
    for row in archives:
        c.exact(row, ('archive_ref', 'sha256', 'size')); archive_ref = row['archive_ref']; _reference(archive_ref, MAX_ARCHIVE)
        require(archive_ref['file'].endswith('.tar') and row['sha256'] == archive_ref['sha256']
                and type(row['size']) is int and row['size'] == archive_ref['size'], 'original plain OCI tar identity differs')
        require(all(archive_ref[key] == producer[key] for key in ('repository', 'run_id', 'attempt'))
                and archive_ref['artifact_id'] != reference['artifact_id'] and archive_ref['file'] not in inventory,
                'two-phase sourcebuild archives must retain the exact original producer attempt')
        identity = tuple(archive_ref[key] for key in ('repository', 'run_id', 'attempt', 'artifact_id', 'name'))
        require(archive_identity is None or identity == archive_identity, 'sourcebuild archive artifact identity differs')
        archive_identity = identity
        # GitHub typed artifact refs do not carry a job ID. The reviewed producer
        # workflow binds the common original job; repeating a self-declared job
        # in each row would not prove an artifact-to-job relation via the API.
        helper.original_job({'producer': producer, 'job_id': value['job_id'], 'archive_ref': archive_ref}, reader)
        inventory[archive_ref['file']] = {'sha256': row['sha256'], 'size': row['size']}
    require(sha(canonical(inventory)) == value['folder_inventory_sha256'], 'original sourcebuild folder inventory differs')
    return {'repository': 'https://github.com/goodrain/rainbond', 'commit': BASELINE, 'path': SOURCE_PATH, 'sha256': sha(old)}


def _oci(path, images, architecture):
    """Hash every tar byte member; seek only bounded JSON metadata in plain tar."""
    blobs = {}; small = {}; names = set(); total = 0
    # Parse fixed USTAR headers before reading payloads. tarfile's iterator reads
    # PAX/GNU extension payloads before yielding, so it cannot bound hostile ones.
    with path.open('rb') as archive:
        while True:
            header = archive.read(512)
            require(len(header) == 512, 'OCI tar terminator missing')
            if header == bytes(512):
                require(archive.read(512) == bytes(512), 'complete OCI tar terminator required')
                for tail in iter(lambda: archive.read(1024**2), b''):
                    require(not any(tail), 'data after OCI tar terminator rejected')
                break
            member = tarfile.TarInfo.frombuf(header, 'utf-8', 'strict')
            name = member.name.rstrip('/') if member.isdir() else member.name
            c.relative(name)
            require(name not in names and len(names) < MAX_NODES and member.sparse is None,
                    'duplicate or extended OCI tar members rejected')
            names.add(name)
            if member.isdir():
                require(name in ('blobs', 'blobs/sha256') and member.size == 0, 'extra OCI tar directories rejected'); continue
            require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and 0 <= member.size <= MAX_ARCHIVE,
                    'only bounded regular OCI tar members accepted')
            total += member.size; require(total <= MAX_ARCHIVE, 'OCI expanded byte bound exceeded')
            require(name in ('index.json', 'oci-layout') or re.fullmatch(r'blobs/sha256/[a-f0-9]{64}', name), 'extra OCI tar members rejected')
            if name in ('index.json', 'oci-layout'): require(member.size <= MAX_METADATA, 'bounded OCI root metadata required')
            offset = archive.tell(); remaining = member.size; checksum = hashlib.sha256(); body = bytearray()
            while remaining:
                chunk = archive.read(min(1024**2, remaining)); require(chunk, 'OCI tar member truncated')
                remaining -= len(chunk); checksum.update(chunk)
                if name in ('index.json', 'oci-layout'): body.extend(chunk)
            padding = (-member.size) % 512
            require(archive.read(padding) == bytes(padding), 'OCI tar padding differs')
            if name.startswith('blobs/'):
                require(checksum.hexdigest() == name.rsplit('/', 1)[1], 'OCI blob SHA256 differs from its name')
                blobs['sha256:'+checksum.hexdigest()] = (offset, member.size)
            else: small[name] = _json(bytes(body))
    require(set(small) == {'index.json', 'oci-layout'} and small['oci-layout'] == {'imageLayoutVersion': '1.0.0'},
            'complete standard OCI layout required')
    index = small['index.json']; rows = index.get('manifests')
    require(type(index.get('schemaVersion')) is int and index['schemaVersion'] == 2
            and isinstance(rows, list) and 0 < len(rows) <= 2, 'bounded original OCI root index required')
    used = set(); visiting = set(); documents = {}; leaves = {}; metadata_bytes = 0; visits = 0
    def descriptor(value):
        require(isinstance(value, dict) and isinstance(value.get('digest'), str) and DIGEST.fullmatch(value['digest'])
                and type(value.get('size')) is int and value['size'] >= 0 and not value.get('urls')
                and value['digest'] in blobs and blobs[value['digest']][1] == value['size'], 'complete local OCI descriptor required')
        used.add(value['digest']); return value['digest']
    def document(value):
        nonlocal metadata_bytes
        name = descriptor(value)
        if name not in documents:
            offset, size = blobs[name]; metadata_bytes += size
            require(0 < size <= MAX_METADATA and metadata_bytes <= MAX_GRAPH_METADATA, 'bounded OCI graph metadata required')
            with path.open('rb') as stream:
                stream.seek(offset); body = stream.read(size)
            require(len(body) == size and sha(body) == name[7:], 'OCI metadata bytes changed during verification')
            documents[name] = _json(body)
        return documents[name]
    def walk(value, depth=0):
        nonlocal visits
        visits += 1
        require(depth <= 32 and visits <= MAX_NODES, 'OCI graph traversal bound exceeded'); name = descriptor(value)
        require(name not in visiting, 'cyclic OCI graph rejected')
        body = document(value); kind = value.get('mediaType'); visiting.add(name)
        require(type(body.get('schemaVersion')) is int and body['schemaVersion'] == 2
                and body.get('mediaType', kind) == kind, 'OCI manifest schema or type differs')
        found = []
        if kind in INDEX_TYPES:
            children = body.get('manifests'); require(isinstance(children, list) and 0 < len(children) <= 64, 'bounded complete OCI index required')
            for child in children: found.extend(walk(child, depth+1))
        elif kind in IMAGE_TYPES:
            config = body.get('config'); config_name = descriptor(config); actual = document(config)
            require(config.get('mediaType') in (CONFIG, 'application/vnd.docker.container.image.v1+json'), 'actual image config descriptor required')
            platform = value.get('platform')
            require(platform is None or isinstance(platform, dict) and (platform.get('os'), platform.get('architecture')) ==
                    (actual.get('os'), actual.get('architecture')), 'OCI claimed platform differs from actual config')
            layers = body.get('layers'); require(isinstance(layers, list) and len(layers) <= MAX_NODES, 'complete OCI layer closure required')
            for layer in layers: descriptor(layer)
            found.append((name, config_name, actual.get('os'), actual.get('architecture')))
        else: raise Blocked('unsupported original sourcebuild OCI manifest type')
        if 'subject' in body: walk(body['subject'], depth+1)
        visiting.remove(name); return found
    selected = set()
    for root in rows:
        matching = [role for role, image in images.items() if image['reference'].split('@', 1)[1] == root.get('digest')]
        require(len(matching) == 1 and matching[0] not in selected, 'OCI root differs from exact sourcebuild image profiles')
        role = matching[0]; selected.add(role); image = images[role]; reference = image['reference'].split('@', 1)[0]
        annotations = root.get('annotations', {})
        labels = [annotations[key] for key in ('org.opencontainers.image.ref.name', 'io.containerd.image.name') if key in annotations]
        require(labels and all(label == reference for label in labels), 'OCI import reference differs from the locked image')
        leaves[role] = walk(root)
        native = [entry for entry in leaves[role] if entry[0] == image['native_manifest_digest']]
        require(len(native) == 1 and native[0][1:] == (image['config_digest'], 'linux', architecture),
                'locked native sourcebuild manifest or config architecture differs')
    require(used == set(blobs), 'OCI archive contains unreferenced or missing blobs')
    return selected


def materialize(reference_ap, expected, architecture, output, environment=None, *, reader=None, assets_helper=None):
    """Materialize verified original public bytes; helper injection is for unit tests."""
    created = []; target = None; metadata_cache = None; stage = 'metadata'
    try:
        environment = dict(os.environ if environment is None else environment)
        _caller(expected, environment)
        reference = offline_wire.decode_ref(reference_ap); _reference(reference)
        helper = assets_helper if assets_helper is not None else _assets_helper()
        target = _path(output)
        require(target != ROOT and ROOT not in target.parents and target.parent.is_dir(),
                'sourcebuild output must have an independent existing parent outside candidate source')
        if reader is None:
            # Resolver persists verified metadata. Keep that cache beside the
            # caller's output, not in the tracked execution-source checkout.
            metadata_cache = tempfile.TemporaryDirectory(prefix='sourcebuild-metadata-', dir=target.parent)
            reader = offline_inputs.Resolver(Path(metadata_cache.name), environment)
        body = helper.artifact_metadata.read(reader, reference)
        require(isinstance(body, bytes) and len(body) == reference['size'] and sha(body) == reference['sha256'],
                'original sourcebuild receipt bytes differ')
        value = _json(body); origin = _profile(value, reference, expected, architecture, environment, reader, helper)
        stage = 'output'; target = _path(output)
        if target.exists(): require(target.is_dir() and not any(target.iterdir()), 'empty dedicated sourcebuild output required')
        else: target.mkdir(mode=0o700, parents=False)
        stage = 'archive'; archives = []; selected = set()
        for number, row in enumerate(value['archives']):
            destination = target/('archive-'+str(number)+'.tar'); created.append(destination)
            helper.download_binary(row['archive_ref'], destination, reader)
            require(destination.is_file() and not destination.is_symlink() and destination.stat().st_nlink == 1
                    and destination.stat().st_size == row['size'] and _file_sha(destination) == row['sha256'],
                    'whole original sourcebuild archive bytes differ')
            roles = _oci(destination, value['images'], architecture)
            require(not selected.intersection(roles), 'duplicate sourcebuild image roots across archives rejected'); selected.update(roles)
            archives.append({'path': str(destination), 'sha256': row['sha256'], 'size': row['size'],
                             'archive_ref': copy.deepcopy(row['archive_ref'])})
        require(selected == {'buildkit', 'app-base'}, 'complete independent BuildKit and application base closure required')
        stage = 'receipt'; receipt = target/'sourcebuild-receipt.json'; created.append(receipt)
        with receipt.open('xb') as stream: stream.write(body)
        profiles = {}
        for role, image in value['images'].items():
            profiles[role] = {**copy.deepcopy(image), 'digests': sorted({image['reference'].split('@', 1)[1],
                image['native_manifest_digest'], image['config_digest']})}
        return {'complete': True, 'baseline_core_sha': BASELINE, 'strategy': 'dockerfile', 'architecture': architecture,
            'archives': archives, 'buildkit': profiles['buildkit'], 'app_base': profiles['app-base'],
            'receipt_path': str(receipt), 'receipt_sha256': reference['sha256'], 'original_profile': copy.deepcopy(value),
            'recipe': copy.deepcopy(value['recipe']),
            'folder_inventory_sha256': value['folder_inventory_sha256'], 'sdk_inventory_sha256': None,
            'baseline_source_origin': origin, 'closure_only': True, 'platform_deployed': False}
    except Exception as error:
        try:
            for path in reversed(created):
                if path.is_file() or path.is_symlink(): path.unlink()
        except OSError:
            raise Blocked('baseline sourcebuild owned-output cleanup failed') from None
        if isinstance(error, Blocked): raise
        raise Blocked('baseline sourcebuild '+stage+' verification failed') from None
    finally:
        if metadata_cache is not None:
            try:
                metadata_cache.cleanup()
            except OSError:
                raise Blocked('baseline sourcebuild metadata cleanup failed') from None

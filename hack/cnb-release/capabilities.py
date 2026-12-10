"""Deterministic Builder capabilities in image config, independent of image digests.

Only completed Buildpack metadata is inspected. OCI mutation reads config and
manifest metadata, never filesystem layers, and preserves all other image data.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import inventory

LABEL = 'io.rainbond.cnb.capabilities'
FIELDS = {'schema_version', 'release', 'snapshot', 'architecture', 'languages'}
FIELDS_V2 = FIELDS | {'image_role', 'upstream', 'paired_run'}
FIELDS_V3 = {'schema_version', 'snapshot', 'architecture', 'languages'}
DEFAULT_SCHEMA_VERSION = 3
ROLES = {'builder', 'php_builder'}
DAILY_REGISTRY = 'registry.cn-hangzhou.aliyuncs.com/goodrain'
DAILY_REPOSITORIES = {'builder': 'ubuntu-noble-builder', 'run': 'ubuntu-noble-run',
                      'php_builder': 'builder-jammy-full', 'php_run': 'run-jammy-full'}
RUN_REPOSITORIES = {'builder': DAILY_REPOSITORIES['run'], 'php_builder': DAILY_REPOSITORIES['php_run']}
BUILD_ID = re.compile(r'[A-Za-z0-9_.-]{1,40}\Z')
RECIPE_PATH = 'builders/builder/builder.toml'
IMAGE_TYPES = {'application/vnd.oci.image.manifest.v1+json',
               'application/vnd.docker.distribution.manifest.v2+json'}
CONFIG_TYPES = {'application/vnd.oci.image.config.v1+json',
                'application/vnd.docker.container.image.v1+json'}
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')
RELEASE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}\Z')
PRODUCER_RELEASE = re.compile(r'v\d+\.\d+\.\d+-release\Z')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
SOURCE_REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
IMAGE_TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z')
IMAGE_COMPONENT = re.compile(r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*\Z')
REGISTRY = re.compile(r'(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?|\[[0-9a-f:]+\])(?::[0-9]{1,5})?\Z')
MAX_LABEL_BYTES = 64 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _snapshot(value):
    _require(isinstance(value, dict), 'capability snapshot identity must be an object')
    snapshot = value.get('snapshot')
    _require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot), 'invalid capability snapshot')
    return snapshot


def _identity(value):
    _require(isinstance(value, dict), 'capability release identity must be an object')
    release, snapshot = value.get('release'), value.get('snapshot')
    _require(isinstance(release, str) and RELEASE.fullmatch(release), 'invalid capability release')
    _require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot), 'invalid capability snapshot')
    return {'release': release, 'snapshot': snapshot}


def _object(value, label):
    _require(isinstance(value, dict), label + ' must be an object')
    return value


def _image_record(reference):
    _require(isinstance(reference, str) and len(reference) <= 1024 and reference.count('@') == 1
             and not any(character.isspace() or ord(character) < 32 for character in reference),
             'upstream image requires its complete original SHA256 pin')
    name, digest = reference.rsplit('@', 1)
    _require(DIGEST.fullmatch(digest) and name and not any(mark in name for mark in ('://', '?', '#', '\\')),
             'invalid upstream image reference or digest')
    components = name.split('/')
    last = components[-1]
    tag = None
    if ':' in last:
        last, tag = last.rsplit(':', 1)
        _require(IMAGE_TAG.fullmatch(tag), 'invalid upstream image tag')
        components[-1] = last
    has_registry = len(components) > 1 and (components[0] == 'localhost'
                                           or any(mark in components[0] for mark in ('.', ':', '[')))
    if has_registry:
        registry = components.pop(0)
        _require(REGISTRY.fullmatch(registry), 'invalid upstream image registry')
        if ':' in registry and not registry.endswith(']'):
            _require(1 <= int(registry.rsplit(':', 1)[1]) <= 65535, 'invalid upstream registry port')
    _require(components and all(IMAGE_COMPONENT.fullmatch(item) for item in components),
             'invalid upstream image repository')
    return {'kind': 'image', 'reference': reference, 'tag': tag, 'digest': digest}


def _validate_image(value):
    _require(isinstance(value, dict) and set(value) == {'kind', 'reference', 'tag', 'digest'},
             'invalid upstream image identity fields')
    _require(value == _image_record(value['reference']), 'upstream image ref, tag or digest differs')


def _validate_repair(value):
    _require(isinstance(value, dict) and set(value) == {'recipe_version', 'recipe_sha256', 'go_image'},
             'invalid upstream repair identity fields')
    _require(isinstance(value['recipe_version'], str) and RELEASE.fullmatch(value['recipe_version']),
             'invalid upstream repair recipe version')
    _require(isinstance(value['recipe_sha256'], str) and SHA256.fullmatch(value['recipe_sha256']),
             'invalid upstream repair recipe SHA256')
    _image_record(value['go_image'])


def _validate_upstream(value, role):
    _require(isinstance(value, dict) and set(value) == {'builder', 'run'},
             'upstream must identify the actual Builder and Run pair')
    _validate_image(value['run'])
    builder = _object(value['builder'], 'upstream Builder identity')
    if role == 'builder':
        _require(set(builder) == {'kind', 'repository', 'commit', 'recipe_path', 'build_image', 'lifecycle_image'}
                 and builder['kind'] == 'source', 'ordinary Builder requires its source recipe identity')
        _require(isinstance(builder['repository'], str) and SOURCE_REPOSITORY.fullmatch(builder['repository']),
                 'invalid Builder recipe source repository')
        _require(isinstance(builder['commit'], str) and COMMIT.fullmatch(builder['commit']),
                 'invalid Builder recipe source commit')
        _require(builder['recipe_path'] == RECIPE_PATH, 'invalid Builder recipe path')
        _validate_image(builder['build_image'])
        _validate_image(builder['lifecycle_image'])
    elif builder.get('kind') == 'derived_image':
        _require(set(builder) == {'kind', 'source', 'repair'}, 'invalid derived Builder identity fields')
        _validate_image(builder['source'])
        _validate_repair(builder['repair'])
    else:
        _validate_image(builder)


def image_provenance(lock, role):
    """Project only original locked inputs, never a fabricated upstream Builder.

    The Builder records both actual upstream sources. A source recipe is
    distinct from an image source; repaired PHP retains the real
    upstream image and its independent locked repair identity.
    """
    _require(isinstance(role, str) and role in ROLES, 'invalid capability image role')
    lock = _object(lock, 'dependency lock')
    if role == 'builder':
        source = _object(_object(lock.get('sources'), 'locked sources').get('builder'), 'locked Builder source')
        base = _object(lock.get('base'), 'locked base images')
        lifecycle = _object(lock.get('lifecycle'), 'locked lifecycle')
        builder = {'kind': 'source', 'repository': source.get('repository'), 'commit': source.get('commit'),
                   'recipe_path': RECIPE_PATH, 'build_image': _image_record(base.get('build')),
                   'lifecycle_image': _image_record(lifecycle.get('image'))}
        run = _image_record(base.get('run'))
    else:
        php = _object(lock.get('php'), 'locked PHP images')
        builder = _image_record(php.get('builder'))
        if 'repair' in php:
            repair = _object(php['repair'], 'locked PHP repair')
            builder = {'kind': 'derived_image', 'source': builder,
                       'repair': {key: copy.deepcopy(repair.get(key))
                                  for key in ('recipe_version', 'recipe_sha256', 'go_image')}}
        run = _image_record(php.get('run'))
    result = {'builder': builder, 'run': run}
    _validate_upstream(result, role)
    return result


def _paired_tag_prefix(identity):
    return identity['release'].removeprefix('v').removesuffix('-release') + '-cnb.' + identity['snapshot'] + '.'


def paired_run_reference(lock, role, build_id):
    """Plan the exact Run copy before PHP scanning, without altering the image.

    The candidate tag is only a producer/run identity. It makes no claim that a
    day-to-day prepared image has been published as a Rainbond platform release.
    """
    _require(isinstance(role, str) and role in ROLES, 'paired Run requires a Builder image role')
    identity = _identity(lock)
    _require(PRODUCER_RELEASE.fullmatch(identity['release']), 'invalid producer release identity')
    _require(isinstance(build_id, str) and BUILD_ID.fullmatch(build_id), 'invalid paired Run build id')
    registry = lock.get('registry')
    _require(isinstance(registry, str) and re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+', registry)
             and '..' not in registry, 'invalid paired Run registry namespace')
    origin = image_provenance(lock, role)['run']
    reference = (registry + '/' + RUN_REPOSITORIES[role] + ':' + _paired_tag_prefix(identity)
                 + build_id + '@' + origin['digest'])
    _image_record(reference)
    return reference


def paired_run_identity(role, reference):
    """Keep the immutable producer source and its actual daily Run destination."""
    _require(isinstance(role, str) and role in ROLES, 'paired Run requires a Builder image role')
    source = _image_record(reference)
    latest = DAILY_REGISTRY + '/' + RUN_REPOSITORIES[role] + ':latest@' + source['digest']
    return {**source, 'latest': latest}


def _validate_paired_run(value, identity, role, upstream):
    _require(isinstance(value, dict) and set(value) == {'kind', 'reference', 'tag', 'digest', 'latest'},
             'invalid paired Run source and distribution fields')
    _validate_image({key: value[key] for key in ('kind', 'reference', 'tag', 'digest')})
    _require(value['latest'] == paired_run_identity(role, value['reference'])['latest'],
             'paired Run latest destination must preserve its digest in the configured daily registry')
    tag = value['tag']
    prefix = _paired_tag_prefix(identity)
    _require(isinstance(tag, str) and tag.startswith(prefix) and BUILD_ID.fullmatch(tag[len(prefix):]),
             'paired Run tag differs from its immutable producer identity')
    repository = value['reference'].split('@')[0].rsplit(':', 1)[0]
    _require(repository.rsplit('/', 1)[-1] == RUN_REPOSITORIES[role], 'paired Run repository differs from Builder role')
    _require(value['digest'] == upstream['run']['digest'], 'paired Run must preserve the original upstream digest')


def _version_key(version):
    return inventory._sort_version(version), version


def validate(value, identity=None, architecture=None):
    """Read schemas 1, 2 and 3, optionally binding identity and platform."""
    _require(isinstance(value, dict) and type(value.get('schema_version')) is int
             and value['schema_version'] in (1, 2, 3), 'unsupported capability schema')
    schema = value['schema_version']
    expected_fields = {1: FIELDS, 2: FIELDS_V2, 3: FIELDS_V3}[schema]
    _require(set(value) == expected_fields, 'invalid capability fields')
    if schema in (1, 2):
        actual_identity = _identity(value)
        if identity is not None:
            _require(actual_identity == _identity(identity), 'capability release identity differs')
    else:
        actual_snapshot = _snapshot(value)
        if identity is not None:
            _require(actual_snapshot == _snapshot(identity), 'capability snapshot identity differs')
    actual_arch = value['architecture']
    _require(isinstance(actual_arch, str) and actual_arch in inventory.ARCHES,
             'invalid capability architecture')
    if architecture is not None:
        _require(actual_arch == architecture, 'capability architecture differs from image config')
    role = None
    if schema == 2:
        role = value['image_role']
        _require(isinstance(role, str) and role in ROLES, 'invalid capability image role')
        _validate_upstream(value['upstream'], role)
        _validate_paired_run(value['paired_run'], actual_identity, role, value['upstream'])
    languages = value['languages']
    _require(isinstance(languages, dict) and set(languages) <= set(inventory.LANGUAGES),
             'invalid capability languages')
    _require(languages, 'empty Builder capability languages')
    if schema in (1, 2):
        _require('php' not in languages or len(languages) == 1, 'PHP requires its separate Builder capability')
        if role == 'builder':
            _require('php' not in languages, 'ordinary Builder cannot declare PHP capabilities')
        elif role == 'php_builder':
            _require(set(languages) == {'php'}, 'PHP Builder must declare only actual PHP capabilities')
    for language, entries in languages.items():
        _require(isinstance(entries, list) and entries and len(entries) <= 2048,
                 'invalid or empty capability language versions')
        versions = []
        defaults = 0
        for entry in entries:
            _require(isinstance(entry, dict) and set(entry) == {'version', 'default'},
                     'invalid capability version fields')
            version = entry['version']
            _require(isinstance(version, str) and len(version) <= 128
                     and inventory._version(version, language) == version,
                     'invalid or non-normalized capability runtime version')
            _require(type(entry['default']) is bool, 'invalid capability default')
            versions.append(version)
            defaults += entry['default']
        _require(defaults == 1, 'each capability language requires exactly one default')
        _require(len(set(versions)) == len(versions)
                 and versions == sorted(versions, key=_version_key),
                 'capability versions must be unique and deterministically sorted')
    _require(len(canonical(value)) <= MAX_LABEL_BYTES, 'capability label exceeds its bound')
    return True


def _capability_value(identity, architecture, role, languages, provenance, paired_run):
    identity = _identity(identity)
    result = {'schema_version': 2, **identity, 'architecture': architecture, 'image_role': role,
              'languages': languages, 'upstream': copy.deepcopy(provenance),
              'paired_run': paired_run_identity(role, paired_run)}
    validate(result)
    return result


def _capability_value_v3(identity, architecture, languages):
    result = {'schema_version': 3, 'snapshot': _snapshot(identity),
              'architecture': architecture, 'languages': languages}
    validate(result)
    return result


def generate(root_key, root, identity, defaults, *, schema_version=DEFAULT_SCHEMA_VERSION, provenance=None, paired_run=None):
    """Use one actual child root and the already selected release defaults.

    New Builder images default to Schema 3 (exact 4 keys: schema_version,
    snapshot, architecture, languages; PHP may coexist on the shared Noble
    Builder). Pass ``schema_version=2`` with ``provenance`` and ``paired_run``
    only for legacy Schema 2 compatibility.

    The full release inventory intentionally intersects architectures. Inspecting
    each root independently retains additional versions actually supported by
    that child, while applying the same reviewed release default.
    """
    _require(type(schema_version) is int and schema_version in (2, 3),
             'unsupported generated capability schema version')
    _require(isinstance(root_key, str), 'invalid Builder root key')
    php = root_key.endswith('-php')
    architecture = root_key[:-4] if php else root_key
    _require(architecture in inventory.ARCHES, 'invalid Builder root architecture')
    _require(isinstance(defaults, dict) and set(defaults) <= set(inventory.LANGUAGES)
             and all(isinstance(item, str) for item in defaults.values()),
             'invalid selected release defaults')
    if schema_version == 3:
        _require(provenance is None and paired_run is None,
                 'schema 3 capabilities must not include legacy provenance or paired_run fields')
    else:
        _require(provenance is not None and paired_run is not None,
                 'schema 2 capabilities require explicit provenance and paired_run')
    inspected = inventory.inspect_roots({root_key: root})
    languages = {}
    for language, entries in inspected['languages'].items():
        if not entries:
            continue
        chosen = defaults.get(language)
        _require(chosen in {entry['version'] for entry in entries},
                 language + ': selected release default is absent from actual Builder metadata')
        languages[language] = [
            {'version': entry['version'], 'default': entry['version'] == chosen}
            for entry in sorted(entries, key=lambda entry: _version_key(entry['version']))]
    if schema_version == 3:
        return _capability_value_v3(identity, architecture, languages)
    return _capability_value(identity, architecture, 'php_builder' if php else 'builder', languages, provenance, paired_run)


def _actual_architecture(config, architecture=None):
    _require(isinstance(config, dict) and config.get('os') == 'linux'
             and isinstance(config.get('architecture'), str)
             and config['architecture'] in inventory.ARCHES,
             'actual supported Linux image config architecture is required')
    actual = config['architecture']
    _require(architecture is None or architecture == actual, 'requested image config architecture differs')
    return actual


def _labels(config):
    runtime = config.get('config')
    _require(isinstance(runtime, dict), 'image runtime config must be an object')
    labels = runtime.get('Labels', {})
    _require(isinstance(labels, dict)
             and all(isinstance(key, str) and isinstance(item, str) for key, item in labels.items()),
             'image config Labels must be a string map')
    return labels


def _pairs(pairs):
    result = {}
    for key, item in pairs:
        _require(key not in result, 'duplicate JSON metadata key')
        result[key] = item
    return result


def _json(raw):
    try:
        result = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError) as error:
        raise ValueError('invalid JSON metadata: ' + str(error)) from error
    _require(isinstance(result, dict), 'JSON metadata must be an object')
    return result


def read_config(config, identity=None, architecture=None):
    """Read capabilities from image config alone; no image execution or layers."""
    actual = _actual_architecture(config, architecture)
    label = _labels(config).get(LABEL)
    _require(isinstance(label, str) and len(label.encode()) <= MAX_LABEL_BYTES,
             'missing or oversized Builder capability label')
    result = _json(label)
    validate(result, identity=identity, architecture=actual)
    return result


def label_config(config, value):
    """Copy image config and replace only the capability label."""
    actual = _actual_architecture(config)
    validate(value, architecture=actual)
    labels = _labels(config)
    result = copy.deepcopy(config)
    result['config']['Labels'] = {**copy.deepcopy(labels), LABEL: canonical(value).decode()}
    return result


def _unlinked(path):
    path = Path(path).absolute()
    _require(not any(part.is_symlink() for part in (path, *path.parents)),
             'OCI metadata paths must not contain symbolic links')
    return path


def _metadata(path):
    path = _unlinked(path)
    try:
        info = path.stat()
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_METADATA_BYTES,
                 'bounded regular OCI metadata file is required')
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError('OCI metadata is missing or unreadable') from error
    return raw, _json(raw)


def _descriptor(value):
    _require(isinstance(value, dict) and isinstance(value.get('digest'), str)
             and DIGEST.fullmatch(value['digest']) and type(value.get('size')) is int
             and value['size'] >= 0 and isinstance(value.get('mediaType'), str)
             and value['mediaType'] and 'data' not in value,
             'OCI descriptor requires a SHA256, size and media type without inline data')


def _blob(layout, descriptor):
    _descriptor(descriptor)
    raw, document = _metadata(layout / 'blobs/sha256' / descriptor['digest'][7:])
    _require(len(raw) == descriptor['size']
             and 'sha256:' + hashlib.sha256(raw).hexdigest() == descriptor['digest'],
             'OCI metadata blob digest or size differs from its descriptor')
    return document


def _write_blob(layout, document, descriptor):
    raw = canonical(document)
    _require(len(raw) <= MAX_METADATA_BYTES, 'OCI metadata exceeds its bound')
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    path = _unlinked(layout / 'blobs/sha256' / digest[7:])
    try:
        with path.open('xb') as stream:
            stream.write(raw)
    except FileExistsError:
        existing, _ = _metadata(path)
        _require(existing == raw, 'existing OCI metadata blob differs')
    return {**copy.deepcopy(descriptor), 'digest': digest, 'size': len(raw)}


def label_layout(layout, value):
    """Label a single child image OCI layout and return its final manifest digest.

    This deliberately accepts one image manifest, never a multi-architecture
    index. The caller labels each actual child and assembles the final index
    afterwards. Layers may be absent: their descriptors remain unchanged and no
    layer file is opened. Existing metadata blobs remain available by digest.
    """
    validate(value)
    layout = _unlinked(layout)
    _require(layout.is_dir(), 'OCI layout directory is required')
    _, standard = _metadata(layout / 'oci-layout')
    _require(standard == {'imageLayoutVersion': '1.0.0'}, 'standard OCI layout is required')
    _, index = _metadata(layout / 'index.json')
    _require(type(index.get('schemaVersion')) is int and index['schemaVersion'] == 2
             and index.get('mediaType', 'application/vnd.oci.image.index.v1+json')
             == 'application/vnd.oci.image.index.v1+json'
             and isinstance(index.get('manifests'), list) and len(index['manifests']) == 1,
             'OCI layout must select exactly one child image manifest')
    descriptor = index['manifests'][0]
    _descriptor(descriptor)
    _require(descriptor['mediaType'] in IMAGE_TYPES, 'single image manifest media type is required')
    manifest = _blob(layout, descriptor)
    _require(type(manifest.get('schemaVersion')) is int and manifest['schemaVersion'] == 2
             and manifest.get('mediaType', descriptor['mediaType']) == descriptor['mediaType'],
             'image manifest schema or media type differs')
    config_descriptor = manifest.get('config')
    _descriptor(config_descriptor)
    _require(config_descriptor['mediaType'] in CONFIG_TYPES, 'image config media type is required')
    config = _blob(layout, config_descriptor)
    actual = _actual_architecture(config)
    platform = descriptor.get('platform')
    _require(platform is None or isinstance(platform, dict)
             and (platform.get('os'), platform.get('architecture')) == ('linux', actual),
             'OCI descriptor platform differs from image config')
    _require(isinstance(manifest.get('layers'), list), 'image manifest layer descriptors are required')
    for layer in manifest['layers']:
        _descriptor(layer)
    replacement = label_config(config, value)
    manifest['config'] = _write_blob(layout, replacement, config_descriptor)
    index['manifests'][0] = _write_blob(layout, manifest, descriptor)
    # Publish the new root only after the complete metadata graph is available.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=layout, prefix='.capabilities-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(canonical(index))
        os.replace(temporary, layout / 'index.json')
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return index['manifests'][0]['digest']

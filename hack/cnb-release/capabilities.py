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
IMAGE_TYPES = {'application/vnd.oci.image.manifest.v1+json',
               'application/vnd.docker.distribution.manifest.v2+json'}
CONFIG_TYPES = {'application/vnd.oci.image.config.v1+json',
                'application/vnd.docker.container.image.v1+json'}
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')
RELEASE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}\Z')
MAX_LABEL_BYTES = 64 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _identity(value):
    _require(isinstance(value, dict), 'capability release identity must be an object')
    release, snapshot = value.get('release'), value.get('snapshot')
    _require(isinstance(release, str) and RELEASE.fullmatch(release), 'invalid capability release')
    _require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot), 'invalid capability snapshot')
    return {'release': release, 'snapshot': snapshot}


def _version_key(version):
    return inventory._sort_version(version), version


def validate(value, identity=None, architecture=None):
    """Validate schema 1, optionally binding it to a release and actual platform."""
    _require(isinstance(value, dict) and set(value) == FIELDS, 'invalid capability fields')
    _require(type(value['schema_version']) is int and value['schema_version'] == 1,
             'unsupported capability schema')
    actual_identity = _identity(value)
    if identity is not None:
        _require(actual_identity == _identity(identity), 'capability release identity differs')
    actual_arch = value['architecture']
    _require(isinstance(actual_arch, str) and actual_arch in inventory.ARCHES,
             'invalid capability architecture')
    if architecture is not None:
        _require(actual_arch == architecture, 'capability architecture differs from image config')
    languages = value['languages']
    _require(isinstance(languages, dict) and languages and set(languages) <= set(inventory.LANGUAGES),
             'invalid or empty capability languages')
    _require('php' not in languages or len(languages) == 1, 'PHP requires its separate Builder capability')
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


def generate(root_key, root, identity, defaults):
    """Use one actual child root and the already selected release defaults.

    The full release inventory intentionally intersects architectures. Inspecting
    each root independently retains additional versions actually supported by
    that child, while applying the same reviewed release default.
    """
    _require(isinstance(root_key, str), 'invalid Builder root key')
    php = root_key.endswith('-php')
    architecture = root_key[:-4] if php else root_key
    _require(architecture in inventory.ARCHES, 'invalid Builder root architecture')
    _require(isinstance(defaults, dict) and set(defaults) <= set(inventory.LANGUAGES)
             and all(isinstance(item, str) for item in defaults.values()),
             'invalid selected release defaults')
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
    result = {'schema_version': 1, **_identity(identity), 'architecture': architecture,
              'languages': languages}
    validate(result)
    return result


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

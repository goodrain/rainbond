"""Plan immutable SDK metadata for a fixed Builder identity; never publish Ready.

The original manifest is the sole snapshot-aggregate SDK inventory and package
catalog. Its language fields are compatibility metadata, not another API language
source. One small image-digest index points to those exact original bytes. This
module does no network, resource download, package construction or publication.
"""
import hashlib
import json
import re

import capabilities
import inventory

BUILDER_RUN = {'builder': 'run', 'php_builder': 'php_run'}
IMAGE_ROLES = {'builder', 'run', 'php_builder', 'php_run', 'buildkit'}
MAX_METADATA = 16 * 1024 * 1024
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
SNAPSHOT = re.compile(r'[0-9a-f]{16}\Z')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode() + b'\n'


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate SDK manifest JSON key')
        result[key] = value
    return result


def _load(raw):
    _require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA,
             'bounded original SDK manifest bytes are required')
    try:
        manifest = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError) as error:
        raise ValueError('invalid SDK manifest JSON') from error
    _require(isinstance(manifest, dict), 'SDK manifest must be an object')
    inventory.validate_manifest(manifest, require_complete=True)
    _require(manifest['artifacts'] and all(isinstance(item.get('sha256'), str)
             and SHA256.fullmatch(item['sha256']) for item in manifest['artifacts']),
             'complete verified SDK artifact SHA256 values are required')
    inventory._required_text(manifest.get('release'), 'SDK producer release identity')
    _require(isinstance(manifest.get('lock_sha256'), str)
             and SHA256.fullmatch(manifest['lock_sha256']), 'fixed SDK dependency lock SHA256 is required')
    return manifest


def _prefix(manifest):
    snapshot = manifest.get('snapshot')
    _require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot), 'invalid SDK snapshot identity')
    mirror = manifest.get('dependency_mirror')
    inventory._uri(mirror, prefix=True)
    suffix = '/releases/' + snapshot + '/dependencies'
    _require(mirror.endswith(suffix), 'SDK dependency mirror differs from its fixed snapshot')
    public = mirror[:-len(suffix)]
    inventory._uri(public, prefix=True)
    return public


def _architectures(value):
    _require(isinstance(value, list) and value and all(isinstance(item, str) for item in value)
             and len(set(value)) == len(value) and set(value) <= inventory.ARCHES,
             'actual supported SDK image architecture scope is required')
    return tuple(sorted(value))


def _sources(manifest, builder_images):
    images, scopes = manifest.get('images'), manifest.get('image_architectures')
    _require(isinstance(images, dict) and {'builder', 'run'} <= set(images)
             and set(images) <= IMAGE_ROLES and isinstance(scopes, dict) and set(scopes) == set(images),
             'fixed Builder/Run images and complete actual architecture scopes are required')
    _require(('php_builder' in images) == ('php_run' in images), 'PHP Builder and Run must be paired')
    records = {role: capabilities._image_record(reference) for role, reference in images.items()}
    architectures = {role: _architectures(value) for role, value in scopes.items()}
    roles = [role for role in BUILDER_RUN if role in images]
    if builder_images is not None:
        _require(isinstance(builder_images, dict) and set(builder_images) == set(roles),
                 'formal Builder aliases must cover exactly the original Builder roles')
        for role, reference in builder_images.items():
            alias = capabilities._image_record(reference)
            _require(alias['digest'] == records[role]['digest'], 'formal Builder alias changed the verified source root')
    grouped = {}
    for role in roles:
        run = BUILDER_RUN[role]
        scope = architectures[role]
        _require(set(scope) <= set(architectures[run]), 'paired Run lacks a Builder architecture')
        digest = records[role]['digest']
        pair = (records[run]['digest'], architectures[run])
        if digest in grouped:
            previous = grouped[digest]
            _require(previous['architectures'] == scope and previous['pair'] == pair,
                     'one Builder root cannot have conflicting architectures or Run pair identities')
            previous['roles'].append(role)
        else:
            grouped[digest] = {'architectures': scope, 'pair': pair, 'roles': [role]}
    supported = set().union(*(set(row['architectures']) for row in grouped.values()))
    resource_scope = set().union(*(set(item['architectures']) for item in manifest['artifacts']))
    _require(resource_scope == supported and all(row['arch'] in supported for row in manifest['buildpacks']),
             'snapshot SDK inventory architecture scope differs from its actual Builders')
    return grouped, supported


def _packages(manifest, public, supported):
    packages = manifest.get('packages')
    _require(isinstance(packages, list), 'immutable SDK architecture packages are required')
    seen = set()
    native = set()
    prefix = public + '/releases/' + manifest['snapshot'] + '/packages/'
    for item in packages:
        _require(isinstance(item, dict), 'invalid SDK package descriptor')
        kind, arch = item.get('kind'), item.get('architecture')
        _require(isinstance(kind, str) and isinstance(arch, str), 'invalid SDK package selector')
        selector = kind, arch
        _require(selector not in seen, 'duplicate SDK package selector')
        seen.add(selector)
        if kind == 'dependencies':
            _require(arch in supported, 'SDK package architecture exceeds actual Builder scope')
            name = 'cnb-packages-' + arch + '.tar.gz'
            native.add(arch)
        else:
            _require(selector == ('images', 'all'), 'only the existing offline image package is optional')
            name = 'cnb-images-all.tar.gz'
        checksum = item.get('sha256')
        _require(isinstance(checksum, str) and SHA256.fullmatch(checksum)
                 and type(item.get('size')) is int and item['size'] > 0 and item.get('name') == name,
                 'SDK package requires its actual name, SHA256 and byte size')
        url = item.get('url')
        inventory._uri(url)
        _require(url == prefix + checksum + '/' + name,
                 'SDK packages require fixed snapshot content-addressed URLs')
    _require(native == supported, 'every actual Builder architecture requires its verified SDK package')


def _descriptor(url, body):
    return {'url': url, 'sha256': _sha(body), 'size': len(body), 'body': body}


def build(manifest_raw, *, builder_images=None):
    """Plan original manifest and image-digest indexes, without claiming Ready.

    ``builder_images`` permits only same-digest formal tags or mirror aliases.
    Alias names never enter index bytes. A shared root is deduplicated only when
    the declared Builder architectures and actual Run byte identities agree.
    All selected SDK packages cover the snapshot aggregate, not a minimal SDK
    subset owned exclusively by one Builder role. Upload/readback and production
    acceptance remain the caller's responsibility.
    """
    manifest = _load(manifest_raw)
    public = _prefix(manifest)
    grouped, supported = _sources(manifest, builder_images)
    _packages(manifest, public, supported)
    manifest_url = (public + '/releases/' + manifest['snapshot'] + '/manifests/'
                    + _sha(manifest_raw) + '/cnb-release.json')
    original = _descriptor(manifest_url, manifest_raw)
    reference = {key: original[key] for key in ('url', 'sha256', 'size')}
    indexes = []
    for digest, row in sorted(grouped.items()):
        body = _canonical({'schema_version': 1, 'kind': 'rainbond-cnb-snapshot-sdk-binding',
                           'builder': {'digest': digest, 'roles': sorted(row['roles']),
                                       'architectures': list(row['architectures'])},
                           'snapshot': manifest['snapshot'], 'manifestRef': reference})
        url = public + '/images/sha256/' + digest[7:] + '/sdk.json'
        indexes.append(_descriptor(url, body))
    return {'scope': 'snapshot-aggregate', 'manifest': original, 'indexes': indexes}

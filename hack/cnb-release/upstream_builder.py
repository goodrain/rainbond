"""Lock one official Builder edition and its original recipe/config facts.

All I/O is injected. Registry reads are limited to tags, manifests and config
blobs; this module never downloads filesystem layers, changes a recipe, chooses
an independent Buildpack release, resolves a Run version or publishes images.
"""
import base64
import copy
import hashlib
import json
import re
import tomllib
from urllib.error import HTTPError

API = 'https://api.github.com/repos/'
RECIPE_PATH = 'builders/builder/builder.toml'
VERSION = re.compile(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z')
COMPONENT = re.compile(r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*\Z')
REGISTRY = re.compile(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?\Z')
MAX_METADATA = 16 * 1024 * 1024
MAX_RECIPE = 2 * 1024 * 1024
IMAGE_TYPES = {'application/vnd.oci.image.manifest.v1+json',
               'application/vnd.docker.distribution.manifest.v2+json'}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _version(tag):
    match = VERSION.fullmatch(tag) if isinstance(tag, str) else None
    return tuple(map(int, match.groups())) if match else None


def reference_facts(reference):
    """Describe an image declaration without resolving a floating tag.

    A distro label or the recipe's Build version is never a Run version. The
    version field exists only when the declaration itself contains x.y.z/vx.y.z.
    """
    _require(isinstance(reference, str) and 0 < len(reference) <= 1024
             and not any(character.isspace() or ord(character) < 32 for character in reference)
             and not any(mark in reference for mark in ('://', '?', '#', '\\'))
             and reference.count('@') <= 1, 'invalid declared image reference')
    name, separator, checksum = reference.partition('@')
    _require(not separator or DIGEST.fullmatch(checksum), 'invalid declared image digest')
    parts = name.split('/')
    tag = None
    if ':' in parts[-1]:
        parts[-1], tag = parts[-1].rsplit(':', 1)
        _require(TAG.fullmatch(tag), 'invalid declared image tag')
    if len(parts) > 1 and (parts[0] == 'localhost' or '.' in parts[0] or ':' in parts[0]):
        registry = parts.pop(0)
        _require(REGISTRY.fullmatch(registry), 'invalid declared image registry')
        if ':' in registry:
            _require(1 <= int(registry.rsplit(':', 1)[1]) <= 65535, 'invalid declared registry port')
    _require(parts and all(COMPONENT.fullmatch(part) for part in parts), 'invalid declared image repository')
    version = _version(tag)
    kind = 'versioned' if version else 'digest' if separator else 'floating' if tag in (None, 'latest') else 'tagged'
    return {'reference': reference, 'kind': kind, 'tag': tag,
            'version': '.'.join(map(str, version)) if version else None,
            'digest': checksum if separator else None}


def _raw(value, limit=MAX_METADATA):
    if isinstance(value, str):
        value = value.encode()
    _require(isinstance(value, bytes) and 0 < len(value) <= limit, 'bounded original metadata bytes are required')
    return value


def _text(value):
    try:
        return _raw(value).decode('utf-8')
    except UnicodeError:
        raise ValueError('invalid metadata text encoding') from None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate metadata key')
        result[key] = value
    return result


def _json(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError):
        raise ValueError('invalid JSON metadata') from None
    _require(isinstance(value, dict), 'metadata must be an object')
    return value


def _document(raw, checksum, size=None):
    raw = _raw(raw)
    _require(DIGEST.fullmatch(str(checksum)) and 'sha256:' + hashlib.sha256(raw).hexdigest() == checksum
             and (size is None or len(raw) == size), 'metadata differs from its immutable digest or size')
    return _json(raw)


def _descriptor(value):
    _require(isinstance(value, dict) and DIGEST.fullmatch(str(value.get('digest')))
             and type(value.get('size')) is int and value['size'] > 0,
             'invalid native image metadata descriptor')


def _declarations(rows):
    _require(isinstance(rows, list) and rows, 'native Run declaration list is required')
    result = []
    for row in rows:
        _require(isinstance(row, dict), 'invalid native Run declaration')
        value = reference_facts(row.get('image'))
        mirrors = row.get('mirrors')
        if mirrors is None:
            mirrors = []
        _require(isinstance(mirrors, list) and all(isinstance(item, str) for item in mirrors),
                 'invalid native Run mirrors')
        for mirror in mirrors:
            reference_facts(mirror)
        _require(len(set(mirrors)) == len(mirrors), 'duplicate native Run mirrors')
        result.append({**value, 'mirrors': copy.deepcopy(mirrors)})
    _require(len({row['reference'] for row in result}) == len(result), 'duplicate native Run declaration')
    return result


def _recipe(raw):
    raw = _raw(raw, MAX_RECIPE)
    try:
        value = tomllib.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError):
        raise ValueError('invalid upstream Builder source recipe') from None
    _require(isinstance(value.get('build'), dict), 'upstream Build image recipe is required')
    reference_facts(value['build'].get('image'))
    _require(isinstance(value.get('run'), dict), 'upstream Run image recipe is required')
    declarations = _declarations(value['run'].get('images'))
    lifecycle = value.get('lifecycle')
    _require(isinstance(lifecycle, dict) and _version(lifecycle.get('version')) is not None,
             'exact upstream lifecycle version is required')
    packs = value.get('buildpacks')
    _require(isinstance(packs, list) and packs, 'exact upstream Buildpack recipe is required')
    for pack in packs:
        _require(isinstance(pack, dict) and isinstance(pack.get('uri'), str)
                 and pack['uri'].startswith('docker://') and isinstance(pack.get('version'), str)
                 and pack['version'], 'invalid upstream Buildpack recipe identity')
        reference_facts(pack['uri'].removeprefix('docker://'))
    order = value.get('order')
    _require(isinstance(order, list) and order, 'exact upstream order recipe is required')
    for row in order:
        _require(isinstance(row, dict) and isinstance(row.get('group'), list) and row['group'],
                 'invalid upstream recipe order')
        for pack in row['group']:
            _require(isinstance(pack, dict) and isinstance(pack.get('id'), str) and pack['id']
                     and isinstance(pack.get('version'), str) and pack['version']
                     and ('optional' not in pack or type(pack['optional']) is bool),
                     'invalid upstream order Buildpack identity')
    try:
        canonical = _canonical(value)
    except (TypeError, ValueError):
        raise ValueError('unsupported source recipe metadata type') from None
    return value, declarations, hashlib.sha256(raw).hexdigest(), hashlib.sha256(canonical).hexdigest()


def _formal_release(repository, tag, version, request):
    for candidate in dict.fromkeys((tag, 'v' + version, version)):
        try:
            value = request(API + repository + '/releases/tags/' + candidate)
        except HTTPError as error:
            if error.code == 404:
                continue
            raise
        if value is None:
            continue
        _require(isinstance(value, dict) and value.get('draft') is False and value.get('prerelease') is False
                 and value.get('tag_name') == candidate and _version(candidate) == _version(version),
                 'matching formal GitHub release is required')
        return candidate
    raise ValueError('the selected registry version has no formal GitHub release')


def _tag_commit(repository, tag, request):
    value = request(API + repository + '/git/ref/tags/' + tag)
    seen = set()
    for _ in range(8):
        obj = value.get('object') if isinstance(value, dict) else None
        _require(isinstance(obj, dict) and COMMIT.fullmatch(str(obj.get('sha'))), 'invalid actual release tag object')
        checksum = obj['sha']
        if obj.get('type') == 'commit':
            return checksum
        _require(obj.get('type') == 'tag' and checksum not in seen, 'invalid or cyclic annotated release tag')
        seen.add(checksum)
        value = request(API + repository + '/git/tags/' + checksum)
    raise ValueError('annotated release tag exceeds its bound')


def _source(repository, commit, request, source_reader):
    if source_reader is not None:
        value = source_reader(repository, commit, RECIPE_PATH)
        _require(isinstance(value, dict) and value.get('repository') == repository
                 and value.get('commit') == commit and value.get('path') == RECIPE_PATH,
                 'recipe reader returned a different source identity')
        return _raw(value.get('content'), MAX_RECIPE)
    value = request(API + repository + '/contents/' + RECIPE_PATH + '?ref=' + commit)
    _require(isinstance(value, dict) and value.get('type') == 'file' and value.get('path') == RECIPE_PATH
             and value.get('encoding') == 'base64' and isinstance(value.get('content'), str)
             and len(value['content']) <= 2 * MAX_RECIPE and COMMIT.fullmatch(str(value.get('sha'))),
             'exact-commit upstream recipe bytes are required')
    try:
        raw = base64.b64decode(''.join(value['content'].split()), validate=True)
    except (ValueError, UnicodeError):
        raise ValueError('invalid original recipe encoding') from None
    raw = _raw(raw, MAX_RECIPE)
    blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    _require(value['sha'] == blob, 'recipe bytes differ from the Git source blob identity')
    return raw


def parse_builder_metadata_runs(metadata):
    """Parse standard CNB io.buildpacks.builder.metadata Run image declarations.

    Per the Buildpacks / pack Builder specification, modern builders declare
    ``images`` (``images[0].image`` as default Run) and legacy builders declare
    ``stack.runImage.image``. Conflicting modern/legacy declarations are rejected.
    """
    _require(isinstance(metadata, dict), 'native CNB Builder metadata must be an object')
    modern = metadata.get('images')
    stack = metadata.get('stack')
    _require(stack is None or isinstance(stack, dict), 'invalid legacy stack metadata')
    legacy = stack.get('runImage') if isinstance(stack, dict) else None
    if modern is not None:
        declarations = _declarations(modern)
        if legacy is not None:
            legacy_declarations = _declarations([legacy])
            _require(declarations[0] == legacy_declarations[0], 'conflicting native Run metadata formats')
        return 'images', declarations
    if legacy is not None:
        return 'stack.runImage', _declarations([legacy])
    raise ValueError('native Run declaration list is required')


def _native_runs(image, checksum, architectures, recipe, query):
    repository = image.split('@')[0].rsplit(':', 1)[0]
    root = _document(query(['crane', 'manifest', image]), checksum)
    _require(root.get('schemaVersion') == 2, 'unsupported Builder manifest schema')
    rows = root.get('manifests')
    children = {}
    if rows is None:
        _require(len(architectures) == 1, 'single Builder image cannot cover both target architectures')
        children[architectures[0]] = (checksum, root)
    else:
        _require(isinstance(rows, list) and rows, 'Builder index descriptors are required')
        for row in rows:
            _descriptor(row)
            platform = row.get('platform')
            _require(isinstance(platform, dict), 'Builder index platform is required')
            arch = platform.get('architecture')
            if platform.get('os') != 'linux' or arch not in architectures:
                continue
            _require(arch not in children, 'duplicate Builder native architecture')
            children[arch] = (row['digest'], _document(query(['crane', 'manifest', repository + '@' + row['digest']]),
                                                       row['digest'], row['size']))
    _require(set(children) == set(architectures), 'actual Builder target architectures are incomplete')
    result = {}
    common = None
    for arch, (child_digest, child) in sorted(children.items()):
        config = child.get('config')
        _descriptor(config)
        _require(child.get('schemaVersion') == 2 and isinstance(child.get('layers'), list)
                 and child.get('mediaType', 'application/vnd.oci.image.manifest.v1+json') in IMAGE_TYPES,
                 'invalid native Builder image manifest')
        value = _document(query(['crane', 'blob', repository + '@' + config['digest']]), config['digest'], config['size'])
        _require(value.get('os') == 'linux' and value.get('architecture') == arch,
                 'Builder config architecture differs from its actual child')
        runtime = value.get('config')
        labels = runtime.get('Labels') if isinstance(runtime, dict) else None
        label = labels.get('io.buildpacks.builder.metadata') if isinstance(labels, dict) else None
        _require(isinstance(label, str), 'native CNB Builder metadata label is required')
        metadata = _json(_raw(label))
        source, declarations = parse_builder_metadata_runs(metadata)
        lifecycle = metadata.get('lifecycle')
        _require(isinstance(lifecycle, dict) and lifecycle.get('version') == recipe['lifecycle']['version'],
                 'native Builder lifecycle differs from its exact release recipe')
        _require(common is None or declarations == common, 'native Run declarations differ across Builder architectures')
        common = declarations
        result[arch] = {'child_digest': child_digest, 'config_digest': config['digest'],
                        'source': source, 'declarations': declarations, 'lifecycle_version': lifecycle['version']}
    return {'declarations': common, 'by_architecture': result}


def capture(repository, image_repository, *, query, request, source_reader=None, architectures=('amd64', 'arm64')):
    """Return a fact lock for the highest stable registry Builder version.

    ``query(argv)`` must preserve raw metadata bytes. ``request(url)`` reads
    GitHub JSON and may return None (or HTTP 404) for a missing release alias.
    An injected source reader returns repository/commit/path/content identities.
    No Run latest-to-version policy is decided here; native declarations remain
    explicit facts, including a floating latest reference when upstream uses it.
    """
    _require(isinstance(repository, str) and REPOSITORY.fullmatch(repository), 'invalid official source repository')
    _require(isinstance(image_repository, str), 'invalid official Builder image repository')
    reference_facts(image_repository + ':capture')
    _require('@' not in image_repository and ':' not in image_repository.rsplit('/', 1)[-1],
             'Builder registry input must be a repository without tag or digest')
    _require(isinstance(architectures, (tuple, list)) and architectures
             and all(isinstance(item, str) for item in architectures)
             and len(set(architectures)) == len(architectures) and set(architectures) <= {'amd64', 'arm64'},
             'explicit supported target architectures are required')
    architectures = sorted(architectures)
    tags = _text(query(['crane', 'ls', image_repository])).splitlines()
    versions = [(value, _version(value)) for value in tags if _version(value) is not None]
    _require(versions, 'no stable Builder registry version exists')
    selected = max(value for _, value in versions)
    aliases = sorted({tag for tag, value in versions if value == selected}, key=lambda tag: (tag.startswith('v'), tag))
    version = '.'.join(map(str, selected))
    pinned = {}
    for tag in aliases:
        checksum = _text(query(['crane', 'digest', image_repository + ':' + tag])).strip()
        _require(DIGEST.fullmatch(checksum), 'invalid official Builder image digest')
        pinned[tag] = checksum
    _require(len(set(pinned.values())) == 1, 'registry aliases for one Builder version differ')
    tag = aliases[0]
    checksum = pinned[tag]
    image = image_repository + ':' + tag + '@' + checksum
    release_tag = _formal_release(repository, tag, version, request)
    commit = _tag_commit(repository, release_tag, request)
    document, recipe_runs, source_sha, canonical_sha = _recipe(_source(repository, commit, request, source_reader))
    native_runs = _native_runs(image, checksum, architectures, document, query)
    _require(native_runs['declarations'] == recipe_runs, 'native Builder Run declaration differs from its release recipe')
    _require(_tag_commit(repository, release_tag, request) == commit, 'release source tag moved during capture')
    for alias, expected in pinned.items():
        actual = _text(query(['crane', 'digest', image_repository + ':' + alias])).strip()
        _require(actual == expected, 'Builder registry version tag moved during capture')
    return {'schema_version': 1, 'version': version, 'tag': tag, 'image': image, 'architectures': architectures,
            'release': {'repository': repository, 'tag': release_tag, 'commit': commit},
            'recipe': {'repository': repository, 'commit': commit, 'path': RECIPE_PATH,
                       'source_sha256': source_sha, 'canonical_sha256': canonical_sha, 'document': document},
            'native_run': native_runs}

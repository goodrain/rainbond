"""Select immutable CNB pair metadata from formal versioned Builder tags.

This is a read-only selection core, not a production qualifier or receipt. Its
mandatory callback must verify original successful main-run, native, dependency
and security evidence for the exact pair. Without that real producer contract,
no production workflow may treat synthetic metadata tests as qualified images.
No layer is downloaded, no image is executed, and no tag or config is changed.
"""
import copy
import hashlib
import json
import re

from cnb_standard_pair import run_reference
from cnb_version_tags import ordered_versions, parse_tag


BUILDER_REPOSITORY = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder'
RUN_REPOSITORY = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run'
INDEX_TYPES = {'application/vnd.oci.image.index.v1+json',
               'application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE_TYPES = {'application/vnd.oci.image.manifest.v1+json',
               'application/vnd.docker.distribution.manifest.v2+json'}
CONFIG_TYPES = {'application/vnd.oci.image.config.v1+json',
                'application/vnd.docker.container.image.v1+json'}
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
METADATA_LIMIT = 16 * 1024 ** 2
TOTAL_METADATA_LIMIT = 64 * 1024 ** 2


def _require(value, message):
    if not value:
        raise ValueError(message)


def _digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


class _Budget:
    def __init__(self):
        self.size = 0
        self.reads = 0

    def add(self, raw):
        _require(isinstance(raw, bytes) and 0 < len(raw) <= METADATA_LIMIT,
                 'bounded original OCI metadata bytes required')
        self.size += len(raw)
        self.reads += 1
        _require(self.size <= TOTAL_METADATA_LIMIT and self.reads <= 4096,
                 'complete pair OCI metadata exceeds its bounded budget')
        return raw


def _json(raw):
    def pairs(rows):
        result = {}
        for key, value in rows:
            _require(key not in result, 'duplicate original OCI metadata key')
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('invalid original OCI metadata JSON') from None
    _require(isinstance(value, dict), 'original OCI metadata object required')
    return value


def _parts(reference):
    _require(isinstance(reference, str) and 0 < len(reference) <= 1024
             and reference.count('@') <= 1, 'bounded explicit OCI reference required')
    name, checksum = reference, None
    if '@' in reference:
        name, checksum = reference.rsplit('@', 1)
        _require(DIGEST.fullmatch(checksum), 'complete original OCI SHA256 required')
    repository = name.rsplit(':', 1)[0] if ':' in name.rsplit('/', 1)[-1] else name
    return repository, checksum


def _descriptor(value, *, metadata=True):
    _require(isinstance(value, dict) and DIGEST.fullmatch(str(value.get('digest', '')))
             and type(value.get('size')) is int
             and (0 < value['size'] <= METADATA_LIMIT if metadata
                  else 0 <= value['size'] <= 64 * 1024 ** 3)
             and isinstance(value.get('mediaType'), str) and value['mediaType']
             and not value.get('urls') and 'data' not in value,
             'bounded local OCI descriptor required')


def _graph(reference, reader, root_raw, budget):
    repository, checksum = _parts(reference)
    _require(checksum is not None and _digest(root_raw) == checksum,
             'original image root digest differs')
    documents, native, configs = {}, {}, {}
    active, visited = set(), set()

    def document(wanted, kind, size=None):
        _require(isinstance(wanted, str) and DIGEST.fullmatch(wanted),
                 'complete original OCI metadata SHA256 required')
        if wanted not in documents:
            raw = root_raw if wanted == checksum else budget.add(
                reader.get_blob(repository + '@' + wanted) if kind == 'blob'
                else reader.get_manifest(repository + '@' + wanted))
            _require(_digest(raw) == wanted, 'original OCI metadata digest differs')
            documents[wanted] = (_json(raw), len(raw), kind)
        value, length, original_kind = documents[wanted]
        _require(original_kind == kind and (size is None or size == length),
                 'original OCI metadata kind or descriptor size differs')
        return value

    def walk(wanted, media_type=None, size=None, platform=None, depth=0, discover=True):
        _require(depth <= 32 and wanted not in active,
                 'cyclic or excessively deep original OCI metadata graph')
        body = document(wanted, 'manifest', size)
        actual_type = body.get('mediaType', media_type)
        _require(type(body.get('schemaVersion')) is int and body['schemaVersion'] == 2
                 and actual_type in INDEX_TYPES | IMAGE_TYPES
                 and (media_type is None or actual_type == media_type),
                 'unsupported original OCI manifest schema or media type')
        if actual_type in INDEX_TYPES:
            _require(platform is None, 'platform-qualified nested OCI index is unsupported')
        if (wanted, discover) in visited:
            if actual_type in IMAGE_TYPES and platform is not None:
                descriptor = body.get('config')
                _descriptor(descriptor)
                config = document(descriptor['digest'], 'blob', descriptor['size'])
                _platform(platform, config)
            return
        active.add(wanted)
        if actual_type in INDEX_TYPES:
            children = body.get('manifests')
            _require(isinstance(children, list) and 0 < len(children) <= 256,
                     'bounded nonempty OCI image index required')
            seen = set()
            for row in children:
                _descriptor(row)
                _require(row['digest'] not in seen, 'duplicate original OCI index child')
                seen.add(row['digest'])
                walk(row['digest'], row['mediaType'], row['size'], row.get('platform'), depth + 1, discover)
        else:
            descriptor = body.get('config')
            _descriptor(descriptor)
            _require(descriptor['mediaType'] in CONFIG_TYPES, 'supported OCI config descriptor required')
            config = document(descriptor['digest'], 'blob', descriptor['size'])
            os_name, arch = config.get('os'), config.get('architecture')
            _require(isinstance(os_name, str) and isinstance(arch, str),
                     'actual OCI config platform required')
            if platform is not None:
                _platform(platform, config)
            if discover and os_name == 'linux' and arch in ('amd64', 'arm64'):
                _require(arch not in native, 'duplicate original native image architecture')
                native[arch] = {'manifest_digest': wanted, 'config_digest': descriptor['digest']}
                configs[arch] = config
            layers = body.get('layers')
            _require(isinstance(layers, list), 'original OCI layer descriptors required')
            for layer in layers:
                _descriptor(layer, metadata=False)
        if 'subject' in body:
            subject = body['subject']
            _descriptor(subject)
            # Subject closure is still verified, but does not advertise a
            # runnable platform in this image's selected index.
            walk(subject['digest'], subject['mediaType'], subject['size'], None, depth + 1, False)
        active.remove(wanted)
        visited.add((wanted, discover))

    walk(checksum)
    _require(native, 'actual supported Linux image platform required')
    return {'reference': reference, 'digest': checksum, 'architectures': sorted(native),
            'native': dict(sorted(native.items())), 'metadata_digests': sorted(documents)}, configs


def _platform(platform, config):
    _require(isinstance(platform, dict) and platform.get('os') == config.get('os')
             and platform.get('architecture') == config.get('architecture'),
             'OCI descriptor platform differs from its original config')


def select(repository, tags, reader, qualify):
    """Return pinned pair metadata only after the mandatory qualifier approves.

    ``qualify(pair)`` must return literal True or False. False skips a complete
    but unqualified version; exceptions abort rather than hide unavailable proof
    behind an older version. Equal-version aliases must all contain identical
    Builder roots. No Run tag inventory is queried, and no mutable reference is
    read twice to choose this pair. The caller must commit frozen inputs before
    source/E2E/native verification rather than mutate an already accepted tree.
    """
    _require(repository == BUILDER_REPOSITORY, 'explicit canonical Noble Builder repository required')
    _require(callable(qualify), 'original producer qualification callback is mandatory')
    budget, run_roots = _Budget(), {}
    for aliases in ordered_versions(tags):
        root_raw, checksum = None, None
        for alias in aliases:
            raw = budget.add(reader.get_manifest(repository + ':' + alias))
            current = _digest(raw)
            _require(checksum is None or current == checksum,
                     'equal-version Builder aliases contain conflicting original digests')
            checksum = current
            if root_raw is None:
                root_raw = raw
        builder_reference = repository + ':' + aliases[0] + '@' + checksum
        builder, configs = _graph(builder_reference, reader, root_raw, budget)
        declared = [run_reference(configs[arch]) for arch in sorted(configs)]
        _require(len(set(declared)) == 1, 'native Builder configs declare different original Run pointers')
        run_pointer = declared[0]
        run_repository, expected = _parts(run_pointer)
        _require(run_repository == RUN_REPOSITORY,
                 'standard Run pointer requires the corresponding canonical Aliyun Noble Run')
        if run_pointer not in run_roots:
            run_roots[run_pointer] = budget.add(reader.get_manifest(run_pointer))
        run_raw = run_roots[run_pointer]
        run_digest = _digest(run_raw)
        _require(expected is None or expected == run_digest, 'original standard Run pin digest differs')
        run_pin = run_pointer if expected is not None else run_pointer + '@' + run_digest
        run, _ = _graph(run_pin, reader, run_raw, budget)
        _require(set(builder['architectures']) <= set(run['architectures']),
                 'paired Run platforms do not cover actual Builder platforms')
        candidate = {'version': parse_tag(aliases[0]), 'builder': builder, 'run': run,
                     'builder_aliases': [repository + ':' + tag + '@' + checksum for tag in aliases],
                     'declared_run': run_pointer}
        approved = qualify(copy.deepcopy(candidate))
        _require(type(approved) is bool, 'producer qualification must return a literal boolean')
        if approved:
            return candidate
    raise ValueError('no formal CNB version has complete qualified pair evidence')

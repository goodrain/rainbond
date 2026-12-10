"""Read the default Run pointer from original CNB standard Builder metadata.

This parser does not resolve a tag or qualify an image. The caller must pin and
verify the one returned pointer against its producer/OCI evidence before use.
Mirrors and later Run choices never substitute for the advertised default.
"""
import ipaddress
import json
import re


LABEL = 'io.buildpacks.builder.metadata'
MAX_LABEL_BYTES = 64 * 1024
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z')
COMPONENT = re.compile(r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*\Z')
HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate standard Builder metadata key')
        result[key] = value
    return result


def _nonfinite(_value):
    raise ValueError('nonfinite standard Builder metadata number')


def _registry(value):
    port = None
    if value.startswith('['):
        end = value.find(']')
        _require(end > 1 and '%' not in value[1:end],
                 'invalid Run registry IPv6 host')
        try:
            ipaddress.IPv6Address(value[1:end])
        except ValueError:
            raise ValueError('invalid Run registry IPv6 host') from None
        suffix = value[end + 1:]
        _require(not suffix or suffix.startswith(':'), 'invalid Run registry suffix')
        if suffix:
            port = suffix[1:]
    else:
        _require(value.count(':') <= 1, 'Run registry IPv6 host requires brackets')
        host = value
        if ':' in value:
            host, port = value.rsplit(':', 1)
        _require(0 < len(host) <= 253 and
                 all(HOST_LABEL.fullmatch(part) for part in host.split('.')),
                 'invalid Run registry host')
    if port is not None:
        _require(re.fullmatch(r'[0-9]{1,5}', port) and 1 <= int(port) <= 65535,
                 'invalid Run registry port')


def _reference(value):
    _require(isinstance(value, str) and 0 < len(value) <= 1024 and value.count('@') <= 1,
             'bounded standard Run image reference required')
    _require(not any(character.isspace() or ord(character) < 32 for character in value)
             and not any(mark in value for mark in ('://', '?', '#', '\\')),
             'unsafe standard Run image reference')
    name = value
    pinned = '@' in value
    if pinned:
        name, checksum = value.rsplit('@', 1)
        _require(DIGEST.fullmatch(checksum), 'standard Run SHA256 pin is invalid')
    parts = name.split('/')
    last = parts[-1]
    if ':' in last:
        last, tag = last.rsplit(':', 1)
        _require(TAG.fullmatch(tag), 'standard Run tag is invalid')
        parts[-1] = last
    else:
        _require(pinned, 'standard Run requires an explicit tag or SHA256 pin')
    _require(0 < len('/'.join(parts)) <= 255, 'standard Run repository exceeds bound')
    if len(parts) > 1 and (parts[0] == 'localhost' or
                           any(mark in parts[0] for mark in ('.', ':', '['))):
        _registry(parts.pop(0))
    _require(parts and all(COMPONENT.fullmatch(part) for part in parts),
             'invalid standard Run repository')
    return value


def run_reference(config):
    """Return the original default Run reference; never inspect custom labels."""
    _require(isinstance(config, dict) and isinstance(config.get('config'), dict),
             'original image config is required')
    labels = config['config'].get('Labels')
    _require(isinstance(labels, dict), 'standard Builder metadata label is missing')
    raw = labels.get(LABEL)
    _require(isinstance(raw, str) and raw, 'original standard Builder metadata string is required')
    try:
        _require(len(raw.encode('utf-8')) <= MAX_LABEL_BYTES,
                 'standard Builder metadata exceeds byte bound')
        metadata = json.loads(raw, object_pairs_hook=_object, parse_constant=_nonfinite)
    except (UnicodeError, RecursionError):
        raise ValueError('invalid standard Builder metadata JSON') from None
    _require(isinstance(metadata, dict), 'standard Builder metadata must be an object')
    if 'images' in metadata:
        images = metadata['images']
        _require(isinstance(images, list) and images and isinstance(images[0], dict),
                 'standard Builder default Run image is missing')
        reference = images[0].get('image')
    else:
        stack = metadata.get('stack')
        _require(isinstance(stack, dict) and isinstance(stack.get('runImage'), dict),
                 'legacy standard Builder Run image is missing')
        reference = stack['runImage'].get('image')
    return _reference(reference)

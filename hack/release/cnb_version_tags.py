"""Order formal CNB version tags without selecting or trusting any image.

Numeric tags accept one to three components and an optional lowercase ``v``.
Only stable versions qualify for ordering. Tags denoting a branch, prerelease,
architecture or custom revision are excluded. Image qualification is a separate
operation: every alias in a returned group must resolve to the same content
before a caller can choose that version. This module does not inspect timestamps,
contact registries, infer successful CI, or publish aliases.
"""
from collections.abc import Mapping
import re


MAX_TAG_LENGTH = 128
MAX_TAGS = 4096
NUMBER = r'(0|[1-9][0-9]*)'
FORMAL_TAG = re.compile(r'v?' + NUMBER + r'(?:\.' + NUMBER + r')?(?:\.' + NUMBER + r')?\Z')


def parse_tag(tag):
    """Return ``(major, minor, patch)`` for a stable numeric tag, else ``None``.

    Missing numeric components normalize to zero for comparison only. The
    original tag remains an alias; callers must not construct a new image tag
    from the normalized version.
    """
    if not isinstance(tag, str) or not 0 < len(tag) <= MAX_TAG_LENGTH:
        return None
    match = FORMAL_TAG.fullmatch(tag)
    if match is None:
        return None
    return tuple(int(part) if part is not None else 0 for part in match.groups())


def ordered_versions(tags):
    """Return alias tuples grouped by normalized version, newest version first.

    Inside each group, aliases are sorted only for deterministic output. There
    is deliberately no preferred alias or image choice. Duplicate and excluded
    tags count against the bounded inventory, including when input is a lazy
    iterator. Malformed inventories raise rather than masquerading as empty.
    """
    if isinstance(tags, (str, bytes, bytearray, Mapping)):
        raise ValueError('a bounded inventory of CNB tag strings is required')
    try:
        iterator = iter(tags)
    except TypeError:
        raise ValueError('a bounded inventory of CNB tag strings is required') from None
    grouped = {}
    for count, tag in enumerate(iterator, start=1):
        if count > MAX_TAGS:
            raise ValueError('CNB tag inventory exceeds the bounded selection limit')
        if not isinstance(tag, str):
            raise ValueError('CNB tag inventory contains a non-string tag')
        version = parse_tag(tag)
        if version is not None:
            grouped.setdefault(version, set()).add(tag)
    return [tuple(sorted(grouped[version])) for version in sorted(grouped, reverse=True)]

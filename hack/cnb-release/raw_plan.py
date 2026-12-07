#!/usr/bin/env python3
"""Small sealed JSON helpers for the current server-verified raw resource plan."""
import argparse
import base64
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import stat

import inventory

HEX = re.compile(r'[0-9a-f]{64}\Z')
MAX_JSON = 8 * 1024**2
ARCHES = ('amd64', 'arm64')


def require(ok):
    if not ok: raise ValueError('raw-resource inventory or verified source receipt differs')


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
def digest(value): return hashlib.sha256(value).hexdigest()


def read(path, expected):
    path = Path(path).absolute()
    require(isinstance(expected, str) and HEX.fullmatch(expected)
            and not any(p.is_symlink() for p in (path, *path.parents)))
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_JSON)
    raw = path.read_bytes(); require(digest(raw) == expected)
    value = json.loads(raw); require(isinstance(value, dict))
    return value



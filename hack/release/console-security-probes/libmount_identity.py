"""Benign library-only check; never invokes mount or a namespace program."""
import ctypes
import hashlib
import json
import os
from pathlib import Path

record = json.loads(Path('/usr/local/share/rainbond-util-linux/actual-code-provenance.json').read_text())
library = ctypes.CDLL('libmount.so.1')
version = ctypes.c_char_p()
library.mnt_get_library_version.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
library.mnt_get_library_version(ctypes.byref(version))
features = ctypes.POINTER(ctypes.c_char_p)()
library.mnt_get_library_features.argtypes = [ctypes.POINTER(ctypes.POINTER(ctypes.c_char_p))]
count = library.mnt_get_library_features(ctypes.byref(features))
assert 0 <= count < 100
actual = {'version': version.value.decode(), 'features': [features[i].decode() for i in range(count)]}
assert actual == record['build']['libmount_after']
paths = sorted({line.split(None, 5)[-1].strip() for line in Path('/proc/self/maps').read_text().splitlines()
                if 'libmount.so.' in line and len(line.split(None, 5)) == 6})
sha = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
assert paths and all(sha(path) == record['build']['artifacts']['libmount.so.1.1.0']['sha256'] for path in paths)
loader = {name: os.environ[name] for name in ('LD_PRELOAD', 'LD_LIBRARY_PATH') if os.environ.get(name)}
assert not loader
print(json.dumps({'logical_library': 'libmount.so.1', 'actual_library': actual,
                  'actual_loaded_library_paths': [{'path': p, 'sha256': sha(p)} for p in paths],
                  'loader_environment': loader, 'mount_or_namespace_command_executed': False}, sort_keys=True))

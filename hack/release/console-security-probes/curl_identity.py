"""Final readonly Curl CLI and benign library version mapping; no network request."""
import ctypes
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

sha=lambda path:hashlib.sha256(Path(path).read_bytes()).hexdigest()
assert Path(shutil.which('curl')).resolve()==Path('/usr/bin/curl').resolve()
version=subprocess.check_output(['/usr/bin/curl','--version'],text=True).strip()
assert version.split()[:2]==['curl','8.23.0']
library=ctypes.CDLL(ctypes.util.find_library('curl'));library.curl_version.restype=ctypes.c_char_p
client=library.curl_version().decode();assert client.startswith('libcurl/8.23.0 ')
paths=sorted({line.split(None,5)[-1].strip()for line in Path('/proc/self/maps').read_text().splitlines()if'libcurl.so.'in line and len(line.split(None,5))==6})
loader={k:os.environ[k]for k in('LD_PRELOAD','LD_LIBRARY_PATH')if os.environ.get(k)}
assert paths and not loader
print(json.dumps({'CLI':{'path':'/usr/bin/curl','sha256':sha('/usr/bin/curl'),'version':version},
                  'loaded_libraries':[{'path':p,'sha256':sha(p)}for p in paths],
                  'client_library_version':client,'loader_environment':loader},sort_keys=True))

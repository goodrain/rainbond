"""Benign final-image SQLite loader identity; no application settings or network."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import _sqlite3
import sys
import stat

sha = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
record = json.loads(Path('/usr/local/share/rainbond-sqlite/actual-code-provenance.json').read_text())
connection = sqlite3.connect(':memory:')
source_id = connection.execute('select sqlite_source_id()').fetchone()[0]
assert sqlite3.sqlite_version == '3.54.1' and source_id == record['source_id']
paths = sorted({line.split(None, 5)[-1].strip() for line in Path('/proc/self/maps').read_text().splitlines()
                if 'libsqlite3.so' in line and len(line.split(None, 5)) == 6})
assert paths and all(sha(path) == record['new_shared_library_sha256'] for path in paths)
loader = {name: os.environ[name] for name in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'PYTHONPATH', 'PYTHONHOME') if os.environ.get(name)}
assert not loader, 'Unexpected loader override in final native capture'
directories={}
for name in('/','/usr','/usr/local','/usr/local/lib'):
    path=Path(name);observed=path.lstat()
    assert stat.S_ISDIR(observed.st_mode)and not path.is_symlink()
    directories[name]={'source':'final-native-readonly-lstat','kind':'directory','resolved_path':str(path.resolve()),
                       'mode':observed.st_mode&0o7777,'uid':observed.st_uid,'gid':observed.st_gid}
print(json.dumps({'executable': sys.executable, 'executable_sha256': sha(sys.executable),
                  'extension_path': _sqlite3.__file__, 'extension_sha256': sha(_sqlite3.__file__),
                  'sqlite_version': sqlite3.sqlite_version, 'source_id': source_id,
                  'compile_options': sorted(row[0] for row in connection.execute('pragma compile_options')),
                  'fresh_actual_image_loaded_libraries': [{'path': path, 'sha256': sha(path)} for path in paths],
                  'actual_dpkg_status_sha256': sha('/var/lib/dpkg/status'), 'loader_environment': loader,
                  'directory_chain':directories}, sort_keys=True))

"""Offline functional proof for a reviewed repaired candidate; run only after its scan gate."""
import base64
import csv
import hashlib
import importlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import venv
import zipfile


def run(*arguments):
    process = subprocess.run(list(arguments), capture_output=True, text=True, check=True, timeout=120)
    return process.stdout.strip()


def wheel(path):
    files = {
        'cnb_runtime_fixture/__init__.py': b'VALUE = "cnb-smoke-offline-pip"\n',
        'cnb_runtime_fixture-1.0.dist-info/METADATA': b'Metadata-Version: 2.1\nName: cnb-runtime-fixture\nVersion: 1.0\n',
        'cnb_runtime_fixture-1.0.dist-info/WHEEL': b'Wheel-Version: 1.0\nGenerator: Rainbond native runtime verification\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
    }
    output = io.StringIO(newline=''); rows = csv.writer(output, lineterminator='\n')
    for name, data in files.items():
        rows.writerow([name, 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode(), len(data)])
    record = 'cnb_runtime_fixture-1.0.dist-info/RECORD'; rows.writerow([record, '', '']); files[record] = output.getvalue().encode()
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in files.items(): archive.writestr(name, data)


def main():
    import pip
    from pip._vendor import msgpack, urllib3
    if pip.__version__ != '26.3' or msgpack.__version__ != '1.2.4' or urllib3.__version__ != '2.8.0':
        raise ValueError('actual installed pip or nested repaired implementation version differs')
    value = {'runtime': 'cnb-smoke', 'count': 3}
    if msgpack.unpackb(msgpack.packb(value), raw=False) != value:
        raise ValueError('actual vendored message pack implementation failed its roundtrip')
    ensurepip = run(sys.executable, '-I', '-m', 'ensurepip', '--version')
    if ensurepip != 'pip 26.3': raise ValueError('actual ensurepip wheel version differs')
    with tempfile.TemporaryDirectory(prefix='cnb-verified-venv-') as temporary:
        root = Path(temporary); environment = root / 'venv'; venv.EnvBuilder(with_pip=True).create(environment)
        executable = environment / 'bin/python'
        actual = run(str(executable), '-I', '-m', 'pip', '--version')
        if not actual.startswith('pip 26.3 '): raise ValueError('actual offline venv bootstrapped the wrong pip version')
        fixture = root / 'cnb_runtime_fixture-1.0-py3-none-any.whl'; wheel(fixture)
        run(str(executable), '-I', '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps', '--no-cache-dir', str(fixture))
        # A file argument keeps lifecycle launcher quoting independent of Python -c shell characters.
        check = root / 'check_fixture.py'; check.write_text('import cnb_runtime_fixture\nassert cnb_runtime_fixture.VALUE == "cnb-smoke-offline-pip"\nprint("cnb-smoke-offline-pip")\n')
        if run(str(executable), '-I', str(check)) != 'cnb-smoke-offline-pip': raise ValueError('actual offline installed wheel did not import')
    print(json.dumps({'python': sys.version.split()[0], 'pip': pip.__version__, 'msgpack': msgpack.__version__, 'urllib3': urllib3.__version__,
                      'ensurepip': '26.3', 'venv': True, 'offline_wheel_install': True, 'msgpack_roundtrip': True}, sort_keys=True))


if __name__ == '__main__': main()

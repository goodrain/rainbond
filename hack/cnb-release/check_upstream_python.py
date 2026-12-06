"""Generic offline functional probe for an image that passed a fresh strict scan."""
import argparse
import base64
import csv
import hashlib
import importlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import venv
import zipfile


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+(?:[.][0-9]+){1,2}', value):
        raise ValueError('stable numeric runtime implementation version required')
    parts = tuple(int(part) for part in value.split('.'))
    return parts + (0,) * (3 - len(parts))


def validate(value, policy, python_default):
    floors = policy.get('minimum_versions') if isinstance(policy, dict) else None
    if (not isinstance(policy, dict) or type(policy.get('schema_version')) is not int or policy['schema_version'] != 1 or policy.get('scope') != 'strict-clean-python-smoke-functional-runtime'
            or not isinstance(floors, dict) or set(floors) != {'pip', 'ensurepip', 'msgpack', 'urllib3'}
            or policy.get('optional_vendored_components') != ['msgpack', 'urllib3']):
        raise ValueError('explicit implementation minimum policy required')
    for minimum in floors.values(): version(minimum)
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1
            or not isinstance(python_default, str) or not re.fullmatch(r'[0-9]+[.][0-9]+', python_default)
            or not re.fullmatch(re.escape(python_default) + r'[.][0-9]+', str(value.get('python', '')))
            or value.get('venv_created') is not True or value.get('offline_wheel_install') is not True):
        raise ValueError('actual Python version, offline venv and wheel functionality must pass')
    if version(value.get('ensurepip')) < version(floors['ensurepip']):
        raise ValueError('ensurepip implementation is below the explicit safety floor')
    for key in ('installed', 'venv'):
        observed = value.get(key)
        if (not isinstance(observed, dict) or set(observed) != {'pip', 'msgpack', 'urllib3', 'msgpack_roundtrip'}
                or version(observed.get('pip')) < version(floors['pip'])):
            raise ValueError('installed/venv pip implementation is below the explicit safety floor')
        for component in ('msgpack', 'urllib3'):
            actual = observed.get(component)
            if actual is not None and version(actual) < version(floors[component]):
                raise ValueError('present vendored implementation is below the explicit safety floor')
        if observed.get('msgpack_roundtrip') is not (True if observed.get('msgpack') is not None else None):
            raise ValueError('present msgpack implementation must pass its actual roundtrip')
    return True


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


INSPECT = r"""
import importlib,json
import pip
value={'pip':pip.__version__,'msgpack':None,'urllib3':None,'msgpack_roundtrip':None}
for name in ('msgpack','urllib3'):
    try: module=importlib.import_module('pip._vendor.'+name)
    except ModuleNotFoundError as error:
        if error.name != 'pip._vendor.'+name: raise
        continue
    value[name]=module.__version__
    if not isinstance(value[name],str) or not value[name]:
        raise ValueError('present vendored implementation requires its actual version')
    if name=='msgpack':
        item={'runtime':'cnb-smoke','count':3}
        value['msgpack_roundtrip']=module.unpackb(module.packb(item),raw=False)==item
print(json.dumps(value,sort_keys=True))
"""


def main(python_default, policy_path):
    policy = json.loads(Path(policy_path).read_text())
    installed = json.loads(run(sys.executable, '-I', '-c', INSPECT))
    output = run(sys.executable, '-I', '-m', 'ensurepip', '--version')
    if not output.startswith('pip '): raise ValueError('ensurepip did not report its actual bundled pip')
    ensurepip = output[4:]
    with tempfile.TemporaryDirectory(prefix='cnb-upstream-venv-') as temporary:
        root = Path(temporary); environment = root / 'venv'
        venv.EnvBuilder(with_pip=True).create(environment)
        executable = environment / 'bin/python'
        observed_venv = json.loads(run(str(executable), '-I', '-c', INSPECT))
        fixture = root / 'cnb_runtime_fixture-1.0-py3-none-any.whl'; wheel(fixture)
        run(str(executable), '-I', '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps', '--no-cache-dir', str(fixture))
        check = root / 'check_fixture.py'
        check.write_text('import cnb_runtime_fixture\nassert cnb_runtime_fixture.VALUE == "cnb-smoke-offline-pip"\nprint("cnb-smoke-offline-pip")\n')
        if run(str(executable), '-I', str(check)) != 'cnb-smoke-offline-pip':
            raise ValueError('actual offline installed wheel did not import')
    value = {'schema_version': 1, 'python': sys.version.split()[0], 'installed': installed,
             'ensurepip': ensurepip, 'venv': observed_venv, 'venv_created': True, 'offline_wheel_install': True}
    validate(value, policy, python_default)
    print(json.dumps(value, sort_keys=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python-default', required=True)
    parser.add_argument('--policy', required=True)
    args = parser.parse_args(); main(args.python_default, args.policy)

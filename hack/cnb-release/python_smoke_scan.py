"""Strict normal-release acceptance for the original controlled Python fixture.

The reviewed one-CVE disposition is never offered to arbitrary application
images. Every other finding remains blocking and the original raw bytes remain
available alongside the complete actual physical source evidence.
"""
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import urllib.parse
import urllib.request

import controlled_applicability
import controlled_profile
import cpython_runtime
import noble_repair
import python_runtime_evidence as evidence
import release
import runtime_acceptance

HERE = Path(__file__).resolve().parent
NORMAL_CONTRACT_SHA256 = '3e6a1aadf2255561ec8d194d125275893fb856d3414c99b32483895db179ca63'
PIN = re.compile(r'[a-z0-9./_:-]+@sha256:[a-f0-9]{64}\Z')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def sha(body):
    return hashlib.sha256(body).hexdigest()


def read(path, limit=8 * 1024**2):
    return evidence.bounded_file(path, limit)


def load_contract():
    data = HERE / 'python-runtime'
    body = read(data / 'normal-contract.json')
    if sha(body) != NORMAL_CONTRACT_SHA256:
        raise ValueError('exact reviewed normal Python smoke source contract required')
    value = json.loads(body)
    if value.get('schema_version') != 1 or value.get('scope') != 'original-three-file-controlled-python-smoke-only':
        raise ValueError('Python applicability is limited to its original controlled smoke fixture')
    for name, digest in value['files_sha256'].items():
        if Path(name).name != name or sha(read(HERE / name)) != digest:
            raise ValueError('reviewed Python collector, classifier or runtime verification source differs')
    for name, digest in value['data_sha256'].items():
        if Path(name).name != name or sha(read(data / name)) != digest:
            raise ValueError('reviewed Python assessment or physical profile bytes differ')
    acceptance_bytes = read(data / 'acceptance-contract.json')
    if sha(acceptance_bytes) != value['original_acceptance_contract_sha256']:
        raise ValueError('original actually accepted two-native source/profile contract differs')
    return value, json.loads(acceptance_bytes)


def verify_source_contract(scanner, image, architecture, manifest, lock_path):
    normal, acceptance = load_contract()
    if (architecture not in ('amd64', 'arm64') or image != 'cnb-smoke-python:' + architecture
            or not PIN.fullmatch(scanner) or platform.system() != 'Linux'
            or {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine()) != architecture):
        raise ValueError('controlled Python smoke requires its exact local fixture image and native Linux runner')
    lock_bytes = read(lock_path)
    lock = json.loads(lock_bytes)
    source = copy.deepcopy(lock); snapshot = source.pop('snapshot', None)
    if (snapshot != release.snapshot_id(source) or snapshot != manifest.get('snapshot')
            or lock.get('release') != manifest.get('release') or manifest.get('lock_sha256') != sha(lock_bytes)
            or lock.get('sources') != manifest.get('sources') or scanner != lock.get('scanner')):
        raise ValueError('Python smoke manifest/scanner/source differs from its complete immutable lock')
    release.verify_preparers(lock.get('preparer_sha256'))
    recipe = noble_repair.load_recipe()
    if (recipe['recipe_version'] != normal['noble_recipe_version']
            or sha(canonical(recipe.get('runtime_pip_repair'))) != normal['runtime_source_contract_sha256']):
        raise ValueError('controlled profile cannot assess an unmatched CPython source/module/helper repair')
    expected = release.resolve_noble_repair(lock.get('buildpacks', {}),lock.get('runtime_inputs'))
    if expected is None or lock.get('noble_repair') != expected:
        raise ValueError('both exact reviewed native Noble/CPython source repairs are required')
    release.verify_noble_repair(lock, manifest)
    for name in ('builder', 'run'):
        if not PIN.fullmatch(manifest.get('images', {}).get(name, '')):
            raise ValueError('Python Builder and Run image must remain immutable manifest inputs')
    defaults = [row.get('version') for row in manifest.get('languages', {}).get('python', []) if row.get('default')]
    if defaults != [normal['default_python']]:
        raise ValueError('Python default changed outside the exact physical runtime assessment')
    sdk = normal['sdks'][architecture]
    matches = [row for row in manifest.get('artifacts', []) if row.get('path') == sdk['path']]
    if len(matches) != 1 or any(matches[0].get(key) != value for key, value in sdk.items()):
        raise ValueError('controlled Python SDK source URI/checksum/native metadata differs')
    return normal, acceptance, {'snapshot': snapshot, 'lock_sha256': sha(lock_bytes),
        'noble_repair': expected, 'runtime_source_contract_sha256': normal['runtime_source_contract_sha256'],
        'sdk': copy.deepcopy(sdk), 'builder': manifest['images']['builder'], 'run': manifest['images']['run']}


def checked(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    if result.returncode:
        raise ValueError('fixed Python smoke inspection/scanner command failed: ' + command[0])
    return result.stdout


def scan_application(scanner, image, architecture, manifest, lock_path, output_dir):
    normal, acceptance, source = verify_source_contract(scanner, image, architecture, manifest, lock_path)
    output = evidence.no_links(output_dir)
    if output.exists():
        raise ValueError('fresh independent Python scan evidence directory required')
    output.mkdir(parents=True, mode=0o700)
    control = output / 'control'; control.mkdir(mode=0o700)
    compressed = HERE / 'python-runtime' / (acceptance['profiles'][architecture]['file'] + '.gz')
    with gzip.open(compressed, 'rb') as stream:
        baseline = stream.read(4 * 1024**2 + 1)
    if len(baseline) > 4 * 1024**2 or sha(baseline) != acceptance['profiles'][architecture]['sha256']:
        raise ValueError('restored original reviewed native software profile bytes differ')
    baseline_path = control / acceptance['profiles'][architecture]['file']
    baseline_path.write_bytes(baseline)
    wheel = control / 'runtime_pip.whl'
    with urllib.request.urlopen(cpython_runtime.WHEEL_URI, timeout=60) as response:
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != 'https' or final.hostname != 'files.pythonhosted.org':
            raise ValueError('official fixed pip source redirected outside its exact public host')
        body = response.read(cpython_runtime.WHEEL_BYTES + 1)
    if len(body) != cpython_runtime.WHEEL_BYTES or sha(body) != cpython_runtime.WHEEL_SHA256:
        raise ValueError('official fixed pip wheel bytes differ before physical comparison')
    wheel.write_bytes(body)
    inspected = json.loads(checked(['docker', 'image', 'inspect', image]))
    if (len(inspected) != 1 or inspected[0].get('Os') != 'linux' or inspected[0].get('Architecture') != architecture
            or not evidence.DIGEST.fullmatch(inspected[0].get('Id', ''))):
        raise ValueError('actual Python application config/native architecture differs')
    config = inspected[0]['Id']
    command = ['docker', 'run', '--rm', '-v', '/var/run/docker.sock:/var/run/docker.sock']
    if os.environ.get('DOCKER_CONFIG'):
        command += ['-v', os.environ['DOCKER_CONFIG'] + ':/root/.docker:ro']
    command += [scanner, 'image', '--image-src', 'docker', '--platform', 'linux/' + architecture,
                '--scanners', 'vuln', '--format', 'json', '--list-all-pkgs', '--ignorefile', '/dev/null', '--exit-code', '0', config]
    scanned = subprocess.run(command, capture_output=True, timeout=1800)
    if scanned.returncode:
        raise ValueError('pinned scanner failed to inspect the actual Python application')
    raw_bytes = scanned.stdout
    raw = output / 'trivy-raw.json'; raw.write_bytes(raw_bytes)
    evidence.trivy_raw(raw_bytes, config, architecture)
    physical = evidence.collect(image, config, architecture, wheel, raw, output / 'physical', controlled_fixture=True)
    result = controlled_applicability.classify(raw, physical, HERE / 'python-runtime/assessment.json',
        baseline_path, acceptance['profiles'][architecture]['sha256'], output / 'physical')
    if not isinstance(result.get('blocking'), list) or result['blocking'] or len(result.get('dispositions', [])) != 1:
        # Retain the complete report even when an additional finding blocks Ready.
        (output / 'classification.json').write_bytes(canonical(result) + b'\n')
        raise ValueError('Python image has unresolved HIGH/CRITICAL findings; runtime is not started')
    (output / 'classification.json').write_bytes(canonical(result) + b'\n')
    (output / 'openvex.json').write_bytes(canonical(result['vex']) + b'\n')
    runtime = runtime_acceptance.run(config, architecture, HERE / 'check_python_runtime.py', normal['default_python'])
    if set(runtime.get('runtime_checks', {})) != runtime_acceptance.CHECKS or any(value is not True for value in runtime['runtime_checks'].values()):
        raise ValueError('all seven actual Python runtime checks must pass')
    record = {'schema_version': 1, 'fixture_only': True, 'architecture': architecture, 'config_digest': config,
        'normal_contract_sha256': NORMAL_CONTRACT_SHA256, 'source_contract': source,
        'raw_file_sha256': sha(raw_bytes), 'blocking_count': 0, 'applicability': result['applicability'],
        'applicability_sha256': result['applicability_sha256'], 'runtime': runtime}
    if raw.read_bytes() != raw_bytes:
        raise ValueError('original raw scanner bytes changed during runtime acceptance')
    (output / 'python-runtime-acceptance.json').write_bytes(canonical(record) + b'\n')
    return record

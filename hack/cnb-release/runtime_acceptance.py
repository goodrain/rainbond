"""Execute the original fixed Python application only after effective scan acceptance."""
import json
import os
from pathlib import Path
import re
import subprocess

DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
CHECKS = {'python_version', 'installed_pip', 'vendored_msgpack_urllib3',
          'ensurepip', 'offline_venv', 'offline_wheel_install', 'default_application'}


def checked(command, timeout=300):
    result = subprocess.run([str(item) for item in command], capture_output=True,
                            text=True, timeout=timeout)
    if result.returncode:
        raise ValueError('public runtime acceptance failed: ' + json.dumps({
            'program': command[0], 'returncode': result.returncode,
            'stdout_tail': result.stdout[-8000:], 'stderr_tail': result.stderr[-8000:]}))
    return result.stdout.strip()


def run(config, architecture, script_path, python_default):
    if not DIGEST.fullmatch(config) or architecture not in ('amd64', 'arm64'):
        raise ValueError('actual immutable native application config required')
    script = Path(script_path).absolute()
    if not script.is_file() or any(part.is_symlink() for part in (script, *script.parents)):
        raise ValueError('frozen unlinked runtime verification script required')
    image = json.loads(checked(['docker', 'image', 'inspect', config]))
    if len(image) != 1 or any(image[0].get(key) != value for key, value in
                             {'Id': config, 'Os': 'linux', 'Architecture': architecture}.items()):
        raise ValueError('runtime must execute the exact previously scanned native config')
    common = ['docker', 'run', '--rm', '--platform', 'linux/' + architecture,
              '--network', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']
    output = checked([*common, '--entrypoint', '/cnb/lifecycle/launcher',
                      '-v', str(script) + ':/tmp/cnb_runtime_check.py:ro', config,
                      '--', 'python', '/tmp/cnb_runtime_check.py'])
    value = json.loads(output)
    if (not re.fullmatch(re.escape(python_default) + r'[.][0-9]+', value.get('python', ''))
            or value.get('pip') != '26.3' or value.get('msgpack') != '1.2.4'
            or value.get('urllib3') != '2.8.0' or value.get('ensurepip') != '26.3'
            or any(value.get(key) is not True for key in ('venv', 'offline_wheel_install', 'msgpack_roundtrip'))):
        raise ValueError('actual installed, vendored, ensurepip or offline venv implementation differs')
    stdout = checked([*common, config])
    if stdout != 'cnb-smoke':
        raise ValueError('original default Python console application did not run')
    return {'config_digest': config, 'architecture': architecture,
            'runtime_checks': {name: True for name in sorted(CHECKS)},
            'actual_versions': {name: value[name] for name in ('python', 'pip', 'msgpack', 'urllib3', 'ensurepip')},
            'default_application_stdout': stdout, 'network': 'none', 'host_credentials_mounted': False}

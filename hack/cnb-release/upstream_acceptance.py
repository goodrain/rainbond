"""Fresh strict acceptance for upstream inputs outside frozen physical profiles.

No new input inherits a reviewed disposition. Legacy matched inputs still use
unchanged audited modules; exceptions from that path never trigger fallback.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess

import check_upstream_python
import inventory
import noble_header_vex
import python_runtime_evidence as evidence
import python_smoke_scan
import release

HERE = Path(__file__).resolve().parent
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
PIN = re.compile(r'[a-z0-9][a-z0-9./_:-]*@sha256:[a-f0-9]{64}\Z')
POLICY_SHA256 = '4815b08ba1e3a60fb3374d35976d5be71f6f40e3c24c671794b533705ba5b08b'
SEVERITIES = {'UNKNOWN', 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL'}


def sha(body):
    return hashlib.sha256(body).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def load_policy():
    raw = evidence.bounded_file(HERE / 'upstream-runtime-policy.json')
    if sha(raw) != POLICY_SHA256:
        raise ValueError('explicit generic runtime minimum policy bytes differ')
    return json.loads(raw)


def checked(command, *, environment=None):
    result = subprocess.run([str(value) for value in command], env=environment,
                            capture_output=True, timeout=1800)
    if result.returncode:
        raise ValueError('strict upstream tool failed: ' + str(command[0]))
    return result.stdout


def native(architecture):
    if (platform.system() != 'Linux' or architecture not in ('amd64', 'arm64')
            or {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine()) != architecture):
        raise ValueError('actual matching native Linux runner required')


def verify_source(scanner, image, architecture, manifest, lock_path):
    native(architecture)
    if image != 'cnb-smoke-python:' + architecture or not isinstance(scanner, str) or not PIN.fullmatch(scanner):
        raise ValueError('exact local Python fixture and pinned scanner required')
    raw = evidence.bounded_file(lock_path); lock = json.loads(raw)
    source = copy.deepcopy(lock); snapshot = source.pop('snapshot', None)
    if (snapshot != release.snapshot_id(source) or snapshot != manifest.get('snapshot')
            or lock.get('release') != manifest.get('release') or manifest.get('lock_sha256') != sha(raw)
            or lock.get('sources') != manifest.get('sources') or scanner != lock.get('scanner')):
        raise ValueError('Python manifest/scanner/source differs from the complete immutable lock')
    release.verify_preparers(lock.get('preparer_sha256'))
    release.verify_noble_repair(lock, manifest)
    for name in ('builder', 'run'):
        if not isinstance(manifest.get('images', {}).get(name), str) or not PIN.fullmatch(manifest['images'][name]):
            raise ValueError('actual Builder and Run must be immutable manifest inputs')
    inventory.validate_manifest(manifest, require_complete=True)
    defaults = [row['version'] for row in manifest['languages'].get('python', []) if row.get('default')]
    if len(defaults) != 1 or not re.fullmatch(r'[0-9]+[.][0-9]+', defaults[0]):
        raise ValueError('one actual Python release-series default required')
    sdks = [row for row in manifest['artifacts'] if row['id'] in ('python', 'cpython')
            and architecture in row['architectures'] and row['version'].startswith(defaults[0] + '.')]
    if not sdks:
        raise ValueError('actual selected architecture/default Python SDK metadata required')
    return lock, defaults[0], sdks


def controlled_python(manifest, lock, architecture):
    raw = evidence.bounded_file(HERE / 'python-runtime/normal-contract.json')
    if sha(raw) != python_smoke_scan.NORMAL_CONTRACT_SHA256:
        raise ValueError('frozen legacy identity data differs')
    normal = json.loads(raw)
    defaults = [row.get('version') for row in manifest.get('languages', {}).get('python', []) if row.get('default')]
    sdk = normal['sdks'][architecture]
    matches = [row for row in manifest.get('artifacts', []) if row.get('path') == sdk['path']]
    # The ordinary Python composite carries its audited runtime targets.
    # A separate CPython helper used by another language is not its source root.
    needed = {'python'}
    expected = release.resolve_noble_repair(lock.get('buildpacks', {}),lock.get('runtime_inputs'))
    return (defaults == [normal['default_python']] and len(matches) == 1
            and all(matches[0].get(key) == value for key, value in sdk.items())
            and expected is not None and needed <= set(expected['upstream_images']))


def inspect_local(image, architecture):
    value = json.loads(checked(['docker', 'image', 'inspect', image]))
    if (not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict)
            or value[0].get('Os') != 'linux' or value[0].get('Architecture') != architecture
            or not DIGEST.fullmatch(str(value[0].get('Id', '')))):
        raise ValueError('actual local native application config identity required')
    return value[0]['Id']


def raw_findings(raw, config, architecture, *, references=(), remote=False):
    value = evidence.trivy_raw(raw, config, architecture)
    if references:
        artifact = value.get('ArtifactName')
        if remote:
            artifact = noble_header_vex.canonical_reference(artifact)
            references = tuple(noble_header_vex.canonical_reference(ref) for ref in references)
        if artifact not in references:
            raise ValueError('raw scanner artifact identity differs')
    if not value['Results']:
        raise ValueError('strict scan requires a nonempty actual package/result inventory')
    blocking = []
    for ri, result in enumerate(value['Results']):
        if (not isinstance(result, dict) or not isinstance(result.get('Target'), str) or not result['Target']
                or not isinstance(result.get('Class'), str) or not result['Class']
                or result.get('ExperimentalModifiedFindings') or result.get('ModifiedFindings')):
            raise ValueError('strict raw result must retain unmodified findings and target identity')
        if 'Packages' in result and (not isinstance(result['Packages'], list) or any(not isinstance(p, dict) for p in result['Packages'])):
            raise ValueError('malformed raw package inventory')
        for package in result.get('Packages', []):
            if not all(isinstance(package.get(key), str) and package[key] for key in ('Name', 'Version')):
                raise ValueError('raw package identity/version is malformed')
        for field, identity in (('Vulnerabilities', 'VulnerabilityID'), ('Secrets', 'RuleID')):
            findings = result.get(field, [])
            if not isinstance(findings, list):
                raise ValueError('malformed raw finding list')
            for fi, finding in enumerate(findings):
                if (not isinstance(finding, dict) or finding.get('Severity') not in SEVERITIES
                        or not isinstance(finding.get(identity), str) or not finding[identity]):
                    raise ValueError('raw finding severity/identity is malformed')
                if finding['Severity'] in ('HIGH', 'CRITICAL'):
                    blocking.append({'result_index': ri, 'finding_index': fi, 'kind': field, 'finding': copy.deepcopy(finding)})
    os_identity = value['Metadata'].get('OS', {})
    if (not isinstance(os_identity, dict) or not isinstance(os_identity.get('Family'), str)
            or not os_identity['Family'] or not isinstance(os_identity.get('Name'), str) or not os_identity['Name']
            or not any(result.get('Class') == 'os-pkgs' and result.get('Type') == os_identity['Family']
                       and result.get('Packages') for result in value['Results'])):
        raise ValueError('strict scan requires the actual OS and nonempty package inventory')
    return value, blocking


def scan_raw(scanner, target, architecture, output, *, environment=None, remote=False):
    if not isinstance(scanner, str) or not PIN.fullmatch(scanner):
        raise ValueError('strict scanner must be immutable')
    command = ['docker', 'run', '--rm']
    if remote: command += ['--network', 'host']
    else: command += ['-v', '/var/run/docker.sock:/var/run/docker.sock']
    auth = (environment or os.environ).get('DOCKER_CONFIG')
    if auth: command += ['-v', str(auth) + ':/root/.docker:ro']
    command += [scanner, 'image', '--platform', 'linux/' + architecture,
                '--image-src', 'remote' if remote else 'docker', '--scanners', 'vuln,secret',
                '--format', 'json', '--list-all-pkgs', '--ignorefile', '/dev/null',
                '--severity', 'HIGH,CRITICAL', '--exit-code', '1', target]
    result = subprocess.run(command, env=environment, capture_output=True, timeout=1800)
    output.write_bytes(result.stdout)
    if result.returncode not in (0, 1):
        raise ValueError('strict scanner failed before a valid result')
    return result.returncode, result.stdout


def runtime(config, architecture, python_default):
    policy = load_policy(); script = evidence.no_links(HERE / 'check_upstream_python.py')
    if not script.is_file() or inspect_local(config, architecture) != config:
        raise ValueError('runtime must use the exact scanned immutable native config')
    common = ['docker', 'run', '--rm', '--platform', 'linux/' + architecture, '--network', 'none',
              '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']
    raw = checked([*common, '--entrypoint', '/cnb/lifecycle/launcher',
                   '-v', str(script) + ':/tmp/check_upstream_python.py:ro',
                   '-v', str(HERE / 'upstream-runtime-policy.json') + ':/tmp/upstream-runtime-policy.json:ro',
                   config, '--', 'python', '/tmp/check_upstream_python.py',
                   '--python-default', python_default, '--policy', '/tmp/upstream-runtime-policy.json'])
    value = json.loads(raw); check_upstream_python.validate(value, policy, python_default)
    stdout = checked([*common, config]).decode().strip()
    if stdout != 'cnb-smoke': raise ValueError('actual default Python console application did not run')
    return {'config_digest': config, 'architecture': architecture, 'network': 'none',
            'policy_sha256': POLICY_SHA256, 'actual_versions': value,
            'runtime_checks': {name: True for name in ('python_version', 'pip_minimum', 'ensurepip_minimum',
                'present_vendor_minimum_and_roundtrip', 'offline_venv', 'offline_wheel_install', 'default_application')},
            'default_application_stdout': stdout, 'host_credentials_mounted': False}


def scan_python(scanner, image, architecture, manifest, lock_path, output_dir):
    # Route only by frozen source identities; a failure of a matching old path is final.
    raw_lock = evidence.bounded_file(lock_path); lock = json.loads(raw_lock)
    if controlled_python(manifest, lock, architecture):
        return python_smoke_scan.scan_application(scanner, image, architecture, manifest, lock_path, output_dir)
    lock, default, sdks = verify_source(scanner, image, architecture, manifest, lock_path)
    output = evidence.no_links(output_dir)
    if output.exists(): raise ValueError('fresh strict-clean Python evidence directory required')
    output.mkdir(parents=True, mode=0o700)
    config = inspect_local(image, architecture)
    code, raw = scan_raw(scanner, config, architecture, output / 'trivy-raw.json')
    report, blocking = raw_findings(raw, config, architecture, references=(config, image))
    classification = {'schema_version': 1, 'strict_clean': code == 0 and not blocking, 'dispositions': [], 'blocking': blocking,
                      'config_digest': config, 'raw_file_sha256': sha(raw)}
    (output / 'classification.json').write_bytes(canonical(classification) + b'\n')
    if code != 0 or blocking: raise ValueError('fresh strict Python scan has unresolved findings; runtime is not started')
    if inspect_local(image, architecture) != config: raise ValueError('application tag changed after the actual scan')
    accepted = runtime(config, architecture, default)
    if (output / 'trivy-raw.json').read_bytes() != raw: raise ValueError('raw bytes changed during runtime acceptance')
    result = {**classification, 'fixture_only': True, 'architecture': architecture,
              'source_contract': {'snapshot': lock['snapshot'], 'lock_sha256': sha(raw_lock), 'sdks': sdks,
                                  'builder': manifest['images']['builder'], 'run': manifest['images']['run']},
              'runtime': accepted}
    (output / 'python-runtime-acceptance.json').write_bytes(canonical(result) + b'\n')
    return result


def remote_identity(image, architecture, environment):
    if not isinstance(image, str) or not PIN.fullmatch(image) or architecture not in ('amd64', 'arm64'):
        raise ValueError('immutable remote native image required')
    digest = checked(['crane', 'digest', '--platform', 'linux/' + architecture, image], environment=environment).decode().strip()
    if not DIGEST.fullmatch(digest): raise ValueError('remote native child digest is malformed')
    repository = noble_header_vex.canonical_reference(image).split('@')[0]; child = repository + '@' + digest
    raw = checked(['crane', 'manifest', child], environment=environment)
    if 'sha256:' + sha(raw) != digest: raise ValueError('actual remote child manifest bytes differ')
    manifest = json.loads(raw); descriptor = manifest.get('config', {})
    config = descriptor.get('digest')
    if manifest.get('schemaVersion') != 2 or not DIGEST.fullmatch(str(config)):
        raise ValueError('remote native child config descriptor is malformed')
    raw_config = checked(['crane', 'blob', repository + '@' + config], environment=environment)
    if 'sha256:' + sha(raw_config) != config or len(raw_config) != descriptor.get('size'):
        raise ValueError('actual remote config bytes differ')
    native_config = json.loads(raw_config)
    if native_config.get('architecture') != architecture or native_config.get('os') != 'linux':
        raise ValueError('remote config/native architecture differs')
    return digest, child, config


def eligible_old_headers(blocking, report, architecture):
    data = noble_header_vex.load_assessment()
    subject = next(row for row in data['subjects'] if row['architecture'] == architecture)
    if report['Metadata'].get('OS', {}) != {'Family': 'ubuntu', 'Name': '24.04'}:
        return False
    packages = [package for result in report['Results'] for package in result.get('Packages', [])
                if result.get('Class') == 'os-pkgs' and result.get('Type') == 'ubuntu'
                and package.get('Name') == subject['package']]
    if (len(packages) != 1 or noble_header_vex._installed_version(packages[0]) != subject['version']
            or packages[0].get('Arch') != architecture
            or packages[0].get('Identifier', {}).get('PURL') != subject['package_purl']):
        return False
    for row in blocking:
        finding = row['finding']; result = report['Results'][row['result_index']]
        if (row['kind'] != 'Vulnerabilities' or result.get('Class') != 'os-pkgs' or result.get('Type') != 'ubuntu'
                or finding['VulnerabilityID'] not in data['cves'] or finding.get('PkgName') != subject['package']
                or finding.get('InstalledVersion') != subject['version']
                or finding.get('PkgIdentifier', {}).get('PURL') != subject['package_purl']):
            return False
    return bool(blocking)


def scan_noble(scanner, image, architecture, output_dir):
    data = noble_header_vex.load_assessment()
    if any(row['architecture'] == architecture and noble_header_vex.canonical_reference(row['image']) == noble_header_vex.canonical_reference(image) for row in data['subjects']):
        return noble_header_vex.scan_image(scanner, image, architecture, output_dir, allow_derived=True)
    output = evidence.no_links(output_dir)
    if output.exists(): raise ValueError('fresh strict upstream Noble evidence directory required')
    output.mkdir(parents=True, mode=0o700)
    auth = output / 'auth'; auth.mkdir(mode=0o700); (auth / 'config.json').write_text('{"auths":{}}\n')
    environment = {**{key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}, 'DOCKER_CONFIG': str(auth)}
    digest, child, config = remote_identity(image, architecture, environment)
    code, raw = scan_raw(scanner, child, architecture, output / 'trivy-raw.json', environment=environment, remote=True)
    report, blocking = raw_findings(raw, config, architecture,
                                   references=(image, child, noble_header_vex.canonical_reference(image)), remote=True)
    repos = report['Metadata'].get('RepoDigests')
    if (not isinstance(repos, list) or not repos
            or not any(noble_header_vex.canonical_reference(ref) in (child, noble_header_vex.canonical_reference(image)) for ref in repos)
            or report['Metadata'].get('OS', {}).get('Family') != 'ubuntu'
            or report['Metadata'].get('OS', {}).get('Name') != '24.04'):
        raise ValueError('raw Noble image/OS/child binding differs')
    if blocking and eligible_old_headers(blocking, report, architecture):
        # A reviewed physical match remains mandatory; never catch/fallback on its errors.
        result = noble_header_vex.scan_image(scanner, image, architecture, output / 'reviewed', allow_derived=True)
        old_raw = (output / 'reviewed/trivy-raw.json').read_bytes()
        raw_findings(old_raw, config, architecture, references=(image, child, noble_header_vex.canonical_reference(image)), remote=True)
        if result.get('blocking'): raise ValueError('reviewed old header scan retains unknown findings')
        return result
    result = {'schema_version': 1, 'strict_clean': code == 0 and not blocking, 'image': image, 'child_digest': digest,
              'config_digest': config, 'architecture': architecture, 'raw_file_sha256': sha(raw),
              'dispositions': [], 'blocking': blocking, 'vex': {'statements': []}}
    (output / 'classification.json').write_bytes(canonical(result) + b'\n')
    if code != 0 or blocking: raise ValueError('new Noble image has unclassified HIGH/CRITICAL findings')
    return result

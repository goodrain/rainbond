"""Run native acceptance in an owned systemd container, never in the outer host fence.

Tools and private helpers are prepared before isolation. Only public identity,
read-only checked source/Node and this run's temporary directory enter the child.
No Docker socket, host network/PID/cgroup bind or outer credentials are accepted.
"""
import argparse
import copy
import configparser
import datetime
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import time
from urllib.parse import urlsplit
import urllib.request

SOURCE = Path(__file__).resolve().parents[2]
DOCKERFILE = Path(__file__).resolve().parent/'fixtures/native-tools.Dockerfile'
CA_BUNDLE = Path('/etc/ssl/certs/ca-certificates.crt')
LABEL = 'io.rainbond.acceptance.container-run'
DNS_BLACKHOLE = '192.0.2.53'
SHA = re.compile('[a-f0-9]{64}\\Z')
REQUIRED_PACKAGES = frozenset(('systemd', 'systemd-sysv', 'python3', 'python3-yaml', 'iproute2', 'iptables',
    'sudo', 'curl', 'zstd', 'git', 'kmod', 'ca-certificates', 'libstdc++6', 'util-linux', 'mount',
    'procps', 'xz-utils', 'openssh-client', 'tar', 'gzip'))
OPTIONAL_PACKAGES = frozenset(('coreutils', 'findutils', 'conntrack', 'ipset', 'socat', 'e2fsprogs'))
PUBLIC_ENV = frozenset(('RUNNER_ENVIRONMENT', 'GITHUB_REPOSITORY', 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT',
    'GITHUB_REF', 'GITHUB_SHA', 'GITHUB_WORKFLOW_SHA', 'GITHUB_EVENT_NAME', 'GITHUB_WORKFLOW_REF', 'RUNNER_TEMP'))
SENSITIVE_KEY = re.compile(r'token|password|secret|authorization|credential|cookie|proxy|git_config|extraheader', re.I)
PUBLIC_BOOLEAN_FIELDS = frozenset(('docker_embedded_dns_proxy_blocked',))
NAMESPACE_NAMES = ('net', 'pid', 'mnt', 'cgroup')
NODE_RELATIVE = 'hack/upgrade-validation/node_modules'
API_RELATIVE = 'hack/upgrade-validation/harness/api'


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def regular(path, *, limit=None):
    path = Path(path).absolute()
    require(not any(item.is_symlink() for item in (path, *path.parents)) and path.is_file()
            and path.stat().st_nlink == 1 and (limit is None or path.stat().st_size <= limit), 'independent original file required')
    return path


def public_environment(environment):
    return {key: environment[key] for key in PUBLIC_ENV if key in environment}


def child_environment(environment, node_bin):
    value = public_environment(environment)
    value.update(PATH=str(node_bin)+':/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                 HOME='/root', LANG='C.UTF-8', LC_ALL='C.UTF-8', container='docker',
                 PYTHONDONTWRITEBYTECODE='1', GIT_TERMINAL_PROMPT='0', GIT_CONFIG_GLOBAL='/dev/null',
                 GIT_CONFIG_NOSYSTEM='1')
    return value


def run_command(arguments, *, environment=None, timeout=180, input_data=None, check=True, binary=False, max_bytes=8*1024**2):
    env = environment or {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'DOCKER_CONFIG',
                                      'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH') if key in os.environ}
    try:
        done = subprocess.run([str(item) for item in arguments], env=env, input=input_data,
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('isolated container command unavailable; raw diagnostics withheld') from None
    require(len(done.stdout) <= max_bytes, 'bounded container metadata required')
    if check:
        require(done.returncode == 0, 'isolated container command failed; raw diagnostics withheld')
        return done.stdout if binary else done.stdout.decode().strip()
    return done.returncode, done.stdout if binary else done.stdout.decode().strip()


def local_endpoint(environment):
    if environment.get('DOCKER_CONTEXT') or not environment.get('DOCKER_HOST'):
        name = environment.get('DOCKER_CONTEXT') or run_command(['docker', 'context', 'show'])
        require(re.fullmatch('[A-Za-z0-9_.-]{1,128}', name), 'fixed local Docker context required')
        records = json.loads(run_command(['docker', 'context', 'inspect', name]))
        endpoint = records[0]['Endpoints']['docker']['Host']
    else:
        endpoint = environment['DOCKER_HOST']
    parsed = urlsplit(endpoint)
    local = ((parsed.scheme == 'unix' and not parsed.netloc and parsed.path.startswith('/'))
             or (parsed.scheme == 'tcp' and parsed.hostname in ('localhost', '127.0.0.1', '::1') and parsed.port is not None))
    require(local and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment,
            'only local Unix or loopback Docker endpoints are permitted')
    return endpoint


def docker(context, arguments, **kwargs):
    environment = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'DOCKER_CONFIG',
                    'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH') if key in os.environ}
    # Docker's config.json can automatically inject proxy URLs into `run` even
    # without --env. Use a fresh config after resolving the original endpoint.
    environment['DOCKER_CONFIG'] = str(Path(context['work'])/'docker-config')
    return run_command(['docker', '--host', context['endpoint'], *arguments], environment=environment, **kwargs)


def validate_outer(environment, architecture, source_sha, *, system=None, machine=None):
    require(environment.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and environment.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
            and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and environment.get('GITHUB_REF') == 'refs/heads/main'
            and environment.get('GITHUB_WORKFLOW_REF') == 'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main'
            and re.fullmatch('[a-f0-9]{40}', source_sha or '')
            and environment.get('GITHUB_SHA') == source_sha
            and environment.get('GITHUB_WORKFLOW_SHA', source_sha) == source_sha,
            'exact official main acceptance dispatch required')
    require(all(re.fullmatch('[1-9][0-9]*', environment.get(key, '')) for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')),
            'actual run and attempt required')
    actual = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get((machine or platform.machine()).lower())
    require((system or platform.system()) == 'Linux' and architecture in ('amd64', 'arm64') and actual == architecture,
            'matching native Linux host required; emulation is not supported')
    require(not environment.get('KUBECONFIG') and not (Path.home()/'.kube/config').exists(), 'developer or default kubeconfig rejected')


def validate_server(info, architecture):
    actual = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(info.get('Architecture'))
    require(info.get('OSType', info.get('Os')) == 'linux' and actual == architecture, 'Docker server must be local native Linux of the requested architecture')


def validate_source(source, source_sha):
    source = Path(source).absolute()
    require(source.is_dir() and not any(path.is_symlink() for path in (source, *source.parents))
            and (source/'.git').is_dir() and not (source/'.git').is_symlink(), 'official checkout requires an internal Git directory, not a worktree pointer')
    config = configparser.RawConfigParser()
    try:
        config.read_string(regular(source/'.git/config', limit=1024**2).read_text())
    except (configparser.Error, UnicodeError):
        raise ValueError('checkout configuration is invalid; raw contents withheld') from None
    for section in config.sections():
        require(not section.lower().startswith(('include', 'credential', 'url ')) and section.lower() != 'url', 'checkout credential/config includes or URL rewrites rejected')
        for uri in re.findall(r'[A-Za-z][A-Za-z0-9+.-]*://[^"\s]+', section):
            require(urlsplit(uri).username is None and urlsplit(uri).password is None, 'authentication in Git URL section rejected')
        for key, value in config.items(section):
            require(not SENSITIVE_KEY.search(key) and not (key.lower() == 'url' and urlsplit(value).username is not None),
                    'checkout must use persist-credentials false before read-only mounting')
    def git(*args):
        return run_command(['git', '--no-replace-objects', '-c', 'safe.directory='+str(source),
                            '-c', 'core.hooksPath=/dev/null', '-C', source, *args])
    # Ask Git to decode its own quoting rules. ConfigParser alone would leave
    # quoted URL values quoted and could miss authentication in those values.
    parsed = run_command(['git', 'config', '--no-includes', '--null', '--file', source/'.git/config', '--list'], binary=True)
    allowed = re.compile(r'core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|symlinks|autocrlf|protectntfs|protecthfs|longpaths|precomposeunicode)|gc\.auto|remote\.origin\.(url|fetch)|branch\.main\.(remote|merge)')
    for entry in parsed.split(b'\0'):
        if not entry: continue
        key, separator, value = entry.partition(b'\n')
        require(separator and allowed.fullmatch(key.decode().lower()), 'only fresh-checkout Git configuration is permitted')
        if key.decode().lower() == 'remote.origin.url':
            require(value.decode() in ('https://github.com/goodrain/rainbond', 'https://github.com/goodrain/rainbond.git',
                                      'git@github.com:goodrain/rainbond.git'), 'official credential-free source remote required')
    require(git('rev-parse', 'HEAD') == source_sha, 'checkout differs from reviewed source')
    common = Path(git('rev-parse', '--git-common-dir'))
    common = common if common.is_absolute() else source/common
    require(common.resolve() == (source/'.git').resolve(), 'external Git common directory rejected')
    prefix = ['git', '--no-replace-objects', '-c', 'safe.directory='+str(source), '-c', 'core.hooksPath=/dev/null', '-C', source]
    manifest = {}
    entries = []
    records = run_command([*prefix, 'ls-tree', '-r', '-z', source_sha], binary=True)
    for item in records.split(b'\0'):
        if not item: continue
        metadata, raw_name = item.split(b'\t', 1)
        mode, kind, object_id = metadata.decode().split()
        relative = raw_name.decode()
        path = source/relative
        require(kind == 'blob' and mode in ('100644', '100755'), 'executable/configuration source links or submodules rejected')
        entries.append((relative, path, mode, object_id))
    # One bounded batch binds all tracked bytes, including Go helpers, native
    # executables and files with no suffix; not only known interpreter suffixes.
    batch = run_command([*prefix, 'cat-file', '--batch'], binary=True,
        input_data=(''.join(row[3]+'\n' for row in entries)).encode(), max_bytes=128*1024**2)
    offset = 0
    for relative, path, mode, object_id in entries:
        end = batch.find(b'\n', offset); require(end >= offset, 'original Git blob batch truncated')
        header = batch[offset:end].decode().split()
        require(len(header) == 3 and header[:2] == [object_id, 'blob'] and header[2].isdigit(), 'original Git blob batch identity differs')
        size = int(header[2]); offset = end+1
        original = batch[offset:offset+size]; offset += size
        require(len(original) == size and batch[offset:offset+1] == b'\n', 'original Git blob bytes truncated'); offset += 1
        actual = regular(path, limit=128*1024**2).read_bytes()
        require(original == actual, 'runtime, helper or configuration differs from fixed Git blob')
        manifest[relative] = {'git_blob': object_id, 'sha256': sha(actual), 'mode': mode}
    require(offset == len(batch), 'unexpected trailing Git blob batch')
    require(all(path.relative_to(source).as_posix() in manifest for path in (Path(__file__).absolute(), DOCKERFILE)),
            'driver and Dockerfile must belong to the fixed source tree')
    for arguments in (['ls-files', '--others', '--exclude-standard', '--directory', '-z'],
                      ['ls-files', '--others', '--ignored', '--exclude-standard', '--directory', '-z']):
        for raw_name in run_command([*prefix, *arguments], binary=True).split(b'\0'):
            if not raw_name: continue
            name = raw_name.decode().rstrip('/')
            require(name == NODE_RELATIVE or name.startswith(NODE_RELATIVE+'/')
                    or name == API_RELATIVE and (source/API_RELATIVE).is_symlink(),
                    'unreviewed extra or ignored source file rejected')
    return manifest


def source_manifest_sha256(value):
    require(isinstance(value, dict) and value, 'complete executable source manifest required')
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def validate_tool_lock(value, base, architecture):
    require(isinstance(value, dict) and set(value) == {'schema_version', 'kind', 'base_image', 'suite', 'snapshot', 'architectures'}
            and value['schema_version'] == 1 and value['kind'] == 'rainbond-isolated-native-tool-lock'
            and value['base_image'] == base and re.fullmatch(r'docker[.]io/library/ubuntu(?::24[.]04)?@sha256:[a-f0-9]{64}', base)
            and value['suite'] == 'noble' and re.fullmatch('[0-9]{8}T[0-9]{6}Z', value['snapshot'])
            and set(value['architectures']) == {'amd64', 'arm64'}, 'complete official two-architecture native tool lock required')
    datetime.datetime.strptime(value['snapshot'], '%Y%m%dT%H%M%SZ')
    for arch, record in value['architectures'].items():
        require(set(record) == {'packages', 'helm'} and REQUIRED_PACKAGES <= set(record['packages'])
                and set(record['packages']) <= REQUIRED_PACKAGES | OPTIONAL_PACKAGES
                and all(isinstance(version, str) and re.fullmatch('[0-9][0-9A-Za-z.+:~_-]{0,99}', version)
                        for version in record['packages'].values()), 'only fixed required Ubuntu tool packages are allowed')
        helm = record['helm']
        require(set(helm) == {'version', 'url', 'sha256'} and re.fullmatch('v3[.][0-9]+[.][0-9]+', helm['version'])
                and helm['url'] == 'https://get.helm.sh/helm-'+helm['version']+'-linux-'+arch+'.tar.gz'
                and SHA.fullmatch(helm['sha256']), 'original fixed official native Helm archive required')
    require(architecture in value['architectures'], 'native tool architecture absent')
    return value['architectures'][architecture]


def namespaces():
    return {name: os.readlink('/proc/self/ns/'+name) for name in NAMESPACE_NAMES}


def validate_namespaces(outer, inner):
    require(set(outer) == set(inner) == set(NAMESPACE_NAMES)
            and all(re.fullmatch(name+r':\[[0-9]+\]', outer[name])
                    and re.fullmatch(name+r':\[[0-9]+\]', inner[name]) and outer[name] != inner[name] for name in NAMESPACE_NAMES),
            'outer and child network, PID, mount and cgroup namespaces must all differ')


def _no_credentials(value):
    if isinstance(value, dict):
        require(all(isinstance(key, str) and (not SENSITIVE_KEY.search(key)
                    or key in PUBLIC_BOOLEAN_FIELDS and type(item) is bool) for key, item in value.items()), 'credential-bearing payload rejected')
        for item in value.values(): _no_credentials(item)
    elif isinstance(value, list):
        for item in value: _no_credentials(item)
    else:
        require(value is None or type(value) in (str, int, float, bool), 'JSON-only public payload required')


def validate_payload(context, payload):
    require(isinstance(payload, dict) and set(payload) == {'folder', 'architecture', 'expected', 'output', 'assets', 'entrypoints', 'business_context'}
            and payload['architecture'] == context['architecture'], 'fixed native child payload shape required')
    _no_credentials(payload)
    base = Path(context['runner_temp']).absolute()
    output = Path(payload['output']).absolute()
    for name in ('folder', 'output'):
        path = Path(payload[name]).absolute()
        require(Path(payload[name]).is_absolute() and '..' not in path.parts and base in path.parents
                and not any(part.is_symlink() for part in (path, *path.parents)), 'child data must stay in this run temporary directory')
    entrypoints = Path(payload['entrypoints']['directory']).absolute()
    require(Path(payload['entrypoints']['directory']).is_absolute() and '..' not in entrypoints.parts
            and base in entrypoints.parents and not any(part.is_symlink() for part in (entrypoints, *entrypoints.parents)), 'entrypoints must be prepared in this run')
    require(output != base and Path(payload['folder']).absolute() != output
            and output not in Path(payload['folder']).absolute().parents, 'public evidence must not include input assets')
    business = payload['business_context']
    require(isinstance(business, dict), 'prepared public business context required')
    for name in ('private_root', 'session_file', 'playwright_config', 'fixture_root'):
        if name in business:
            path = Path(business[name]).absolute()
            require(Path(business[name]).is_absolute() and '..' not in path.parts and base in path.parents
                    and not any(part.is_symlink() for part in (path, *path.parents)) and output != path and output not in path.parents,
                    'business private/session locations must stay outside public evidence')
    if 'expected' in context:
        require(payload['expected'].get('source_commits') == context['expected'].get('source_commits'), 'child candidate source binding differs')
    if business.get('session_file'):
        require(not Path(business['session_file']).exists(), 'a pre-existing login session must not enter the child')
    require(len(json.dumps(payload).encode()) <= 4*1024**2, 'bounded public child metadata required')


def file_sha256(path):
    digest = hashlib.sha256()
    with regular(path).open('rb') as source:
        for body in iter(lambda: source.read(1024**2), b''): digest.update(body)
    return digest.hexdigest()


def _bound_file(path, checksum):
    path = regular(path)
    require(isinstance(checksum, str) and SHA.fullmatch(checksum) and file_sha256(path) == checksum,
            'original read-only input checksum differs')
    return path


def _bound_directory(root, control, checksum, *, sums=False):
    root = Path(root).absolute()
    require(root.is_dir() and not any(path.is_symlink() for path in (root, *root.parents)), 'independent input directory required')
    control_path = _bound_file(root/control, checksum)
    if sums:
        entries = {}
        for line in control_path.read_text().splitlines():
            match = re.fullmatch(r'([a-f0-9]{64})  (.+)', line)
            require(match is not None and match[2] not in entries, 'original checksum inventory malformed')
            entries[match[2]] = {'sha256': match[1]}
    else:
        entries = json.loads(control_path.read_bytes()).get('files')
    require(isinstance(entries, dict) and entries and len(entries) <= 100000, 'bounded original input inventory required')
    for name, metadata in entries.items():
        relative = Path(name)
        require(not relative.is_absolute() and '..' not in relative.parts and str(relative) == name and name != control,
                'unsafe input inventory member')
        path = _bound_file(root/name, metadata['sha256'])
        if 'size' in metadata: require(path.stat().st_size == metadata['size'], 'original input size differs')
    files = set()
    for path in root.rglob('*'):
        require(not path.is_symlink() and (path.is_file() or path.is_dir()), 'input tree link or special file rejected')
        if path.is_file(): files.add(path.relative_to(root).as_posix())
    require(files == set(entries) | {control}, 'extra unbound file in read-only input directory')
    return root


def _readonly(path, kind):
    path = str(Path(path).absolute())
    return {'source': path, 'target': path, 'readonly': True, 'kind': kind}


def _prepared_code_mounts(context, business):
    source = Path(context['source'])
    modules = source/NODE_RELATIVE
    require(modules.is_dir() and not modules.is_symlink(), 'prepared Node dependencies must be a real directory')
    for path in modules.rglob('*'):
        if path.is_symlink(): require(modules.resolve() in path.resolve().parents, 'Node dependency link leaves the locked dependency directory')
    lock = regular(source/'hack/upgrade-validation/pnpm-lock.yaml')
    package_file = modules/'@playwright/test/package.json'
    require(package_file.is_file() and modules.resolve() in package_file.resolve().parents
            and business.get('preparation', {}).get('source_sha256', {}).get('pnpm-lock.yaml') == file_sha256(lock)
            and json.loads(package_file.read_bytes()).get('version') == '1.58.2',
            'prepared Node tool lock or package version differs')
    pins = json.loads(regular(source/'hack/upgrade-validation/private-helper-pins.json').read_bytes())
    names = {'client.ts', 'apps.api.ts', 'components.api.ts', 'source-build.api.ts', 'lifecycle.api.ts'}
    require(pins.get('repository') == 'goodrain/rainbond-e2e-tests' and set(pins.get('files', {})) == names
            and business.get('helper_pins') == pins['files'] and business.get('helper_commit') == pins['commit'],
            'five exact pinned private helpers required')
    link = source/API_RELATIVE
    require(link.is_symlink(), 'prepared private helper link required')
    api = link.resolve()
    base = Path(context['runner_temp'])
    require(base in api.parents and api.is_dir() and {path.name for path in api.iterdir()} == names,
            'private helper mount cannot include its checkout or credentials')
    for name, checksum in pins['files'].items(): _bound_file(api/name, checksum)
    package = regular(api.parent/'package.json', limit=4096)
    require(package.read_bytes() == b'{"type":"module"}\n', 'private helper module scope must be the original fixed metadata bytes')
    return [_readonly(modules, 'dependencies'), _readonly(api, 'helpers'), _readonly(package, 'helpers')]


def _negative_archive_mounts(context, payload):
    """Keep the verified negative archive readable without exposing its download directory."""
    negative = payload['assets'].get('negative_inputs')
    if negative is None: return []
    require(isinstance(negative, dict), 'original negative-input association required')
    row = negative.get('wrong_architecture')
    if row is None: return []
    require(isinstance(row, dict), 'original wrong-architecture input row required')
    if row.get('status') != 'materialized':
        require(row.get('status') in ('pending', 'unsupported') and row.get('complete') is False,
                'incomplete negative input must remain explicitly pending')
        return []
    material = row.get('materialized')
    require(row.get('complete') is True and isinstance(material, dict), 'verified negative archive materialization required')
    reference = material.get('archive_ref'); maximum = 40*1024**3
    require(isinstance(reference, dict) and reference.get('kind') == 'github_artifact'
            and reference.get('repository') == 'goodrain/rainbond'
            and all(type(reference.get(key)) is int and reference[key] > 0 for key in ('run_id', 'attempt', 'artifact_id'))
            and isinstance(reference.get('sha256'), str) and SHA.fullmatch(reference['sha256'])
            and type(reference.get('size')) is int and 0 < reference['size'] <= maximum,
            'original negative archive typed identity, hash and bounded size required')
    value = material.get('archive')
    require(isinstance(value, str) and Path(value).is_absolute() and '..' not in Path(value).parts
            and Path(context['runner_temp']) in Path(value).parents, 'negative archive must stay in its outer preparation scope')
    path = regular(value, limit=maximum)
    require(path.stat().st_size == reference['size'], 'original negative archive size differs')
    return [_readonly(_bound_file(path, reference['sha256']), 'assets')]


def stage_payload(context, original):
    """Build a narrow mount plan and new private working tree; never mount outer temp."""
    validate_payload(context, original)
    payload = copy.deepcopy(original)
    inner = Path(context['work'])/'inner'
    require(not inner.exists() and not inner.is_symlink(), 'fresh dedicated inner working directory required')
    inner.mkdir(mode=0o700); (inner/'control').mkdir(mode=0o700); (inner/'public').mkdir(mode=0o700)
    context['inner_root'] = str(inner)
    info = inner.stat(); context['inner_inode'] = info.st_ino; context['inner_device'] = info.st_dev
    _new_json(inner/'.owner.json', {'owner': context['owner'], 'source_sha': context['expected']['source_commits']['rainbond']})
    bindings = [_readonly(context['source'], 'source'), _readonly(context['node_bin'], 'node'),
                {'source': str(inner), 'target': str(inner), 'readonly': False, 'kind': 'inner'}]
    bindings.extend(_prepared_code_mounts(context, original['business_context']))
    materials = payload['assets']['materialized']
    require(Path(materials['current_folder']).absolute() == Path(payload['folder']).absolute(), 'current folder binding differs')
    for key, checksum in (('current_folder', 'current_sums_sha256'), ('baseline_folder', 'baseline_sums_sha256')):
        bindings.append(_readonly(_bound_directory(materials[key], 'SHA256SUMS', materials[checksum], sums=True), 'assets'))
    inputs = payload['assets']['original_inputs']
    files = [(materials['platform'], inputs['platform']['archive_ref']['sha256']),
             (materials['public_trust'], inputs['public_trust_ref']['sha256']),
             (materials['candidate_values'], materials['candidate_values_sha256'])]
    for key in ('environment_a', 'environment_b'):
        row = materials[key]; files.append((row['archive'], row['archive_ref']['sha256']))
    for path, checksum in files: bindings.append(_readonly(_bound_file(path, checksum), 'assets'))
    bindings.extend(_negative_archive_mounts(context, payload))
    business = payload['business_context']
    require(Path(business['fixture_root']).absolute() == Path(materials['fixture_root']).absolute(), 'prepared business fixture differs from verified assets')
    fixture = _bound_directory(materials['fixture_root'], 'fixture-lock.json', business['fixture_lock_sha256'])
    bindings.append(_readonly(fixture, 'assets'))
    entrypoints = payload['entrypoints']
    directory = _bound_directory(entrypoints['directory'], 'entrypoints.json', payload['expected']['entrypoints_sha256'])
    bindings.append(_readonly(directory, 'entrypoints'))
    require(not business.get('sources') and not Path(business['session_file']).exists(), 'prepared context must not carry an existing business session or repository')
    outer_output = Path(original['output']).absolute()
    business_output = Path(business['output']).absolute()
    require(outer_output in business_output.parents, 'business public output must belong to the runtime public output')
    payload['output'] = str(inner/'public/evidence')
    private = inner/'private/business'; private.mkdir(parents=True, mode=0o700)
    business.update(private_root=str(private), output=str(Path(payload['output'])/business_output.relative_to(outer_output)),
                    session_file=str(private/'session.json'), git_root=str(private/'sources'),
                    git_gate_root=str(private/'gates'), git_observations_root=str(private/'git-observations'),
                    playwright_config=str(private/'playwright.config.mjs'), owns_private_helpers=False)
    for name in ('sources', 'gates', 'git-observations'): (private/name).mkdir(mode=0o700)
    reporter = private/'reporter.mjs'
    reporter.write_text("import fs from 'node:fs';export default class R{onTestEnd(t,r){fs.writeFileSync(process.env.BUSINESS_REPORT,JSON.stringify({status:r.status,error_count:r.errors?.length??0})+'\\n')}onError(){}onStdOut(){}onStdErr(){}}")
    config = {'testDir': str(Path(context['source'])/'hack/upgrade-validation/harness'), 'testMatch': 'disconnected-business.mjs',
              'workers': 1, 'retries': 0, 'timeout': 4*60*60*1000, 'reporter': [[str(reporter)]],
              'use': {'trace': 'off', 'video': 'off', 'screenshot': 'off'}}
    (private/'playwright.config.mjs').write_text('export default '+json.dumps(config)+';\n')
    business.pop('context_file', None)
    payload['assets']['materialized'] = materials  # SDK file:// paths and pinned input paths remain unchanged.
    context['binds'] = list({(row['source'], row['target']): row for row in bindings}.values())
    require(all(row['source'] != context['runner_temp'] for row in context['binds']), 'outer runner temporary directory must never be mounted')
    require(all(row['kind'] not in ('assets', 'entrypoints', 'helpers')
                or Path(context['runner_temp']) in Path(row['source']).parents for row in context['binds']),
            'prepared input/helper binds must remain inside the actual outer preparation scope')
    context['original_output'] = str(outer_output)
    return payload


def container_argv(context):
    env = child_environment(context['environment'], context['node_bin'])
    arguments = ['run', '--detach', '--privileged', '--cgroupns=private', '--network', context['network'],
                 '--dns='+DNS_BLACKHOLE, '--name', context['name'], '--hostname', context['name'], '--label', LABEL+'='+context['owner'],
                 '--tmpfs', '/run:rw,nosuid,nodev,mode=755', '--tmpfs', '/run/lock:rw,nosuid,nodev,mode=755',
                 '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777']
    bindings = context.get('binds')
    require(isinstance(bindings, list) and len(bindings) >= 3
            and [row['source'] for row in bindings if not row['readonly']] == [context['inner_root']], 'one dedicated inner read-write directory required')
    for row in bindings:
        path = row['source']
        require(row['target'] == path and path != context['runner_temp']
                and row.get('kind') in ('source', 'node', 'inner', 'assets', 'entrypoints', 'helpers', 'dependencies')
                and isinstance(path, str) and path.startswith('/') and '..' not in Path(path).parts
                and not any(char in path for char in ',\r\n'), 'fixed scoped bind required')
        arguments += ['--mount', 'type=bind,src='+path+',dst='+path+(',readonly' if row['readonly'] else '')]
    for key, value in sorted(env.items()):
        require('\x00' not in value and '\n' not in value and '\r' not in value, 'single-line public container environment required')
        arguments += ['--env', key+'='+value]
    return ['docker', *arguments, context['tool_image']]


def validate_inspection(value, context):
    host = value.get('HostConfig', {})
    require(value.get('Config', {}).get('Labels', {}).get(LABEL) == context['owner'] and value.get('State', {}).get('Running') is True
            and host.get('Privileged') is True and host.get('NetworkMode') == context['network']
            and host.get('PidMode') in ('', 'private') and host.get('CgroupnsMode') == 'private'
            and host.get('Dns') == [DNS_BLACKHOLE], 'owned private container namespaces and blackhole DNS required')
    expected = {(row['source'], row['target'], not row['readonly']) for row in context['binds']}
    actual = value.get('Mounts', [])
    binds = [row for row in actual if row.get('Type') == 'bind']
    other = [row for row in actual if row.get('Type') != 'bind']
    require(len(binds) == len(expected) and all(row.get('Propagation', 'rprivate') == 'rprivate' for row in binds)
            and {(row.get('Source'), row.get('Destination'), row.get('RW')) for row in binds} == expected
            and len(other) <= 3 and all(row.get('Type') == 'tmpfs' and row.get('Destination') in ('/run', '/run/lock', '/tmp')
                                       and not row.get('Source') for row in other),
            'only exact verified read-only inputs and dedicated inner working directory are permitted')
    environment = dict(item.split('=', 1) for item in value.get('Config', {}).get('Env', []))
    expected_env = child_environment(context['environment'], context['node_bin'])
    require(all(environment.get(key) == item for key, item in expected_env.items())
            and set(environment) <= set(expected_env) | {'HOSTNAME', 'TERM'}
            and environment.get('HOSTNAME', context['name']) == context['name']
            and environment.get('TERM', 'dumb') in ('dumb', 'xterm'), 'unexpected credential, proxy or environment injection rejected')
    networks = value.get('NetworkSettings', {}).get('Networks', {})
    require(set(networks) == {context['network']}, 'only the owned internal Docker network is permitted')
    address = networks[context['network']].get('IPAddress')
    require(isinstance(address, str) and ipaddress.ip_address(address).version == 4
            and ipaddress.ip_address(address).is_private and not ipaddress.ip_address(address).is_loopback,
            'actual isolated node IPv4 required')
    return address


def remove_owned(context, kind, reference):
    require(kind in ('container', 'network', 'image'), 'bounded owned cleanup kind required')
    try:
        value = json.loads(docker(context, [kind, 'inspect', reference]))[0]
        labels = value.get('Labels', {}) if kind == 'network' else value.get('Config', {}).get('Labels', {})
        if labels.get(LABEL) != context['owner'] or kind == 'image' and value.get('Id') == context.get('base_image_id'):
            return False
        identifier = value.get('Id') or value.get('ID')
        require(isinstance(identifier, str) and re.fullmatch('[A-Za-z0-9:._-]+', identifier), 'actual original cleanup ID required')
        docker(context, [kind, 'rm', *(['-f'] if kind == 'container' else []), identifier])
        return True
    except (ValueError, KeyError, IndexError):
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_): return None


def _helm(record, architecture, destination):
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(record['url'], timeout=120) as response:
        require(response.status == 200, 'original official Helm download failed')
        raw = response.read(96*1024**2+1)
    require(len(raw) <= 96*1024**2 and sha(raw) == record['sha256'], 'original official Helm archive SHA differs')
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
        members = archive.getmembers()
        require(0 < len(members) <= 32 and sum(member.size for member in members) <= 192*1024**2
                and all(not member.name.startswith('/') and '..' not in Path(member.name).parts
                        and (member.isdir() or member.isfile()) for member in members), 'unsafe native Helm archive')
        member = archive.getmember('linux-'+architecture+'/helm')
        require(member.isfile(), 'native Helm binary missing')
        binary = archive.extractfile(member).read()
    _elf(binary[:64], architecture)
    destination.write_bytes(binary); destination.chmod(0o755)


def _elf(header, architecture):
    require(len(header) >= 20 and header[:6] == b'\x7fELF\x02\x01'
            and struct.unpack('<H', header[18:20])[0] == {'amd64': 62, 'arm64': 183}[architecture], 'matching native Linux tool ELF required')


def _new_json(path, value):
    require(not path.exists() and not path.is_symlink(), 'refusing existing container metadata')
    descriptor = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        json.dump(value, output, sort_keys=True, indent=2); output.write('\n')


def _tool_image(context, lock, raw_lock, record):
    directory = Path(context['work'])/'tools-build'; directory.mkdir(mode=0o700)
    (directory/'Dockerfile').write_bytes(regular(DOCKERFILE).read_bytes())
    (directory/'tool-lock.json').write_bytes(raw_lock)
    (directory/'apt-packages.txt').write_text(''.join(name+'='+version+'\n' for name, version in sorted(record['packages'].items())))
    (directory/'ubuntu.sources').write_text('Types: deb\nURIs: https://snapshot.ubuntu.com/ubuntu/'+lock['snapshot']+
        '/\nSuites: noble noble-updates noble-security\nComponents: main universe restricted multiverse\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n')
    ca = regular(CA_BUNDLE, limit=4*1024**2).read_bytes()
    (directory/'bootstrap-ca.crt').write_bytes(ca)
    _helm(record['helm'], context['architecture'], directory/'helm')
    tag = context['owner']+'-tools:local'
    context['tool_image'] = tag  # Owned tag allows cleanup after an ambiguous build response.
    docker(context, ['build', '--pull=false', '--network=default', '--label', LABEL+'='+context['owner'],
                     '--build-arg', 'BASE_IMAGE='+lock['base_image'], '--build-arg', 'RUN_OWNER='+context['owner'],
                     '--build-arg', 'TOOL_LOCK_SHA256='+sha(raw_lock), '--tag', tag, str(directory)], timeout=3600)
    image = json.loads(docker(context, ['image', 'inspect', tag]))[0]
    validate_server(image, context['architecture'])
    require(image.get('Config', {}).get('Labels', {}).get(LABEL) == context['owner']
            and re.fullmatch('sha256:[a-f0-9]{64}', image.get('Id', '')), 'actual owned native tool image required')
    context['tool_image'] = image['Id']
    probe = context['owner']+'-tools-metadata'
    try:
        installed = docker(context, ['run', '--name', probe, '--label', LABEL+'='+context['owner'], '--network=none',
            '--entrypoint=/bin/cat', image['Id'], '/opt/rainbond-acceptance-tools/dpkg-packages.txt'], binary=True)
    finally:
        require(remove_owned(context, 'container', probe), 'owned tool metadata container cleanup failed')
    packages = dict(row.split('=', 1) for row in installed.decode().splitlines())
    require(all(packages.get(name) == version for name, version in record['packages'].items()), 'installed tool packages differ from reviewed pins')
    return {'base_image': lock['base_image'], 'base_image_id': context['base_image_id'], 'tool_image_id': image['Id'],
            'tool_lock_sha256': sha(raw_lock), 'dockerfile_sha256': sha(regular(DOCKERFILE).read_bytes()),
            'installed_packages_sha256': sha(installed), 'installed_packages': packages,
            'ubuntu_snapshot': lock['snapshot'], 'helm_archive_sha256': record['helm']['sha256'],
            'bootstrap_ca_sha256': sha(ca), 'images_pushed': False}


def prepare_container(architecture, expected, work, environment=None):
    environment = dict(os.environ) if environment is None else dict(environment)
    validate_outer(environment, architecture, expected.get('source_commits', {}).get('rainbond'))
    source_manifest = validate_source(SOURCE, expected['source_commits']['rainbond'])
    base = Path(environment['RUNNER_TEMP']).absolute(); work = Path(work).absolute()
    require(base.is_dir() and '..' not in base.parts and '..' not in work.parts and base in work.parents and not any(path.is_symlink() for path in (base, work, *work.parents))
            and not work.exists(), 'new own container preparation directory required')
    work.mkdir(mode=0o700)
    owner = 'rbacc'+environment['GITHUB_RUN_ID']+'a'+environment['GITHUB_RUN_ATTEMPT']+'-'+secrets.token_hex(6)
    context = {'schema_version': 1, 'owner': owner, 'name': owner+'-host', 'network': owner+'-network',
               'architecture': architecture, 'source': str(SOURCE), 'runner_temp': str(base), 'work': str(work),
               'environment': public_environment(environment), 'uid': os.getuid(), 'gid': os.getgid(),
               'outer_namespaces': namespaces(), 'endpoint': local_endpoint(environment), 'expected': expected,
               'source_manifest_sha256': source_manifest_sha256(source_manifest)}
    config = work/'docker-config'; config.mkdir(mode=0o700)
    _new_json(config/'config.json', {'auths': {}, 'proxies': {}})
    validate_server(json.loads(docker(context, ['info', '--format', '{{json .}}'])), architecture)
    lock_path = regular(environment.get('ACCEPTANCE_CONTAINER_TOOL_LOCK', ''), limit=4*1024**2)
    raw_lock = lock_path.read_bytes()
    require(SHA.fullmatch(environment.get('ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256', ''))
            and sha(raw_lock) == environment['ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256'], 'externally reviewed tool lock SHA256 required')
    lock = json.loads(raw_lock)
    record = validate_tool_lock(lock, environment.get('ACCEPTANCE_CONTAINER_BASE_IMAGE', ''), architecture)
    image = json.loads(docker(context, ['image', 'inspect', lock['base_image']]))[0]  # Cached only; no pull fallback.
    validate_server(image, architecture)
    require(re.fullmatch('sha256:[a-f0-9]{64}', image.get('Id', '')), 'full cached official base identity required')
    context['base_image_id'] = image['Id']
    node = Path(shutil.which('node', path=environment.get('PATH')) or '').resolve()
    _elf(regular(node).read_bytes()[:64], architecture)
    require(run_command([node, '--version']) == 'v22.22.1', 'the reviewed Node22 binary must be prepared before isolation')
    context['node_bin'] = str(node.parent)
    require(context['node_bin'] not in ('/bin', '/usr/bin', '/usr/local/bin') and Path(context['node_bin']).is_dir(),
            'a dedicated actual setup-node bin directory is required')
    try:
        context['tools'] = _tool_image(context, lock, raw_lock, record)
        context['tools'].update(node_version='v22.22.1', node_sha256=sha(node.read_bytes()))
        _new_json(work/'container-preparation.json', {key: value for key, value in context.items() if key not in ('environment', 'expected')})
        return context
    except BaseException:
        if context.get('tool_image'):
            remove_owned(context, 'image', context['tool_image'])
        raise


CHOWN_CODE = r'''
import json,os,pathlib,stat,sys
value=json.loads(sys.stdin.read());base=pathlib.Path(value['base']);root=pathlib.Path(value['output'])
assert base in root.parents and root!=base and all(not p.is_symlink() for p in (root,*root.parents))
if not root.exists():sys.exit(0)
for directory,children,files in os.walk(root,followlinks=False):
 p=pathlib.Path(directory);assert not p.is_symlink()
 assert all(not (p/name).is_symlink() for name in children)
 children[:]=[name for name in children if name not in ('private','session','sessions')]
 os.chown(p,value['uid'],value['gid'])
 for name in files:
  if name in ('session.json','storage-state.json','context.json') or 'session' in name.lower():continue
  f=p/name;s=f.lstat();assert stat.S_ISREG(s.st_mode) and s.st_nlink==1
  os.chown(f,value['uid'],value['gid'])
'''


def _chown_public(context, payload):
    data = {'base': context['runner_temp'], 'output': payload['output'], 'uid': context['uid'], 'gid': context['gid']}
    run_command(['sudo', '-n', '/usr/bin/python3', '-c', CHOWN_CODE], input_data=json.dumps(data).encode())


INNER_CLEANUP_CODE = r'''
import json,pathlib,shutil,stat,sys
value=json.loads(sys.stdin.read());root=pathlib.Path(value['root']);work=pathlib.Path(value['work'])
assert root==work/'inner' and root.is_absolute() and all(not p.is_symlink() for p in (root,*root.parents))
info=root.lstat();assert stat.S_ISDIR(info.st_mode) and info.st_ino==value['inode'] and info.st_dev==value['device']
record=json.loads((root/'.owner.json').read_text());assert record=={'owner':value['owner'],'source_sha':value['source_sha']}
shutil.rmtree(root)
'''


def _cleanup_inner(context):
    if not context.get('inner_root'): return True
    value = {'root': context['inner_root'], 'work': context['work'], 'inode': context['inner_inode'],
             'device': context['inner_device'], 'owner': context['owner'],
             'source_sha': context['expected']['source_commits']['rainbond']}
    try:
        run_command(['sudo', '-n', '/usr/bin/python3', '-c', INNER_CLEANUP_CODE], input_data=json.dumps(value).encode())
        return True
    except ValueError:
        return False


def _copy_public(context, mapped, original):
    source = Path(mapped['output']); destination = Path(original['output'])
    wrapper = json.loads(regular(source/'container-result.json', limit=4*1024**2).read_bytes())
    require(wrapper.get('kind') == 'rainbond-container-execution-result' and isinstance(wrapper.get('runtime'), dict), 'sanitized original child result required')
    result = wrapper['runtime']; _no_credentials(result)
    paths = result.get('evidence_paths')
    require(isinstance(paths, list) and 0 < len(paths) <= 63 and len(set(paths)) == len(paths), 'bounded actual public JSON evidence required')
    prepared = []
    for value in paths:
        path = regular(value, limit=4*1024**2)
        require(source in path.parents and path.suffix == '.json' and 'session' not in path.name.lower()
                and path.name not in ('context.json', 'storage-state.json'), 'only listed public evidence may leave the child')
        raw = path.read_bytes()
        document = json.loads(raw); require(isinstance(document, dict), 'public JSON object required')
        _no_credentials(document)
        prepared.append((path.relative_to(source), raw))
    require(not destination.exists() and not destination.is_symlink(), 'refusing existing outer public output')
    destination.mkdir(mode=0o700, parents=True)
    for relative, raw in prepared:
        target = destination/relative; target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as output: output.write(raw)
    result['evidence_paths'] = [str(destination/relative) for relative, _ in prepared]
    _new_json(destination/'container-result.json', {'schema_version': 1, 'kind': 'rainbond-container-execution-result', 'runtime': result})
    return result


def run_in_container(context, payload):
    # Cleanup may be needed even when a caller supplied an invalid payload after
    # tool-image preparation. It must still never contact a remote daemon.
    require(local_endpoint({'DOCKER_HOST': context['endpoint']}) == context['endpoint'], 'fixed local Docker endpoint required')
    network_attempted = container_attempted = False
    mapped = None
    failure = None
    code = None
    result = None
    clean = {'container': False, 'network': False, 'tool_image': False, 'public_output_owned': False}
    try:
        validate_outer(context['environment'], context['architecture'], context['expected']['source_commits']['rainbond'])
        validate_payload(context, payload)
        manifest = validate_source(Path(context['source']), context['expected']['source_commits']['rainbond'])
        require(source_manifest_sha256(manifest) == context['source_manifest_sha256'], 'execution source changed after preparation')
        mapped = stage_payload(context, payload)
        validate_payload(context, mapped)
        validate_server(json.loads(docker(context, ['info', '--format', '{{json .}}'])), context['architecture'])
        require(namespaces() == context['outer_namespaces'], 'outer namespace identity changed after preparation')
        network_attempted = True
        docker(context, ['network', 'create', '--internal', '--driver', 'bridge', '--label', LABEL+'='+context['owner'], context['network']])
        network = json.loads(docker(context, ['network', 'inspect', context['network']]))[0]
        require(network.get('Internal') is True and network.get('Driver') == 'bridge'
                and network.get('Labels', {}).get(LABEL) == context['owner'], 'actual owned internal bridge required')
        container_attempted = True
        docker(context, container_argv(context)[1:])
        inspected = json.loads(docker(context, ['container', 'inspect', context['name']]))[0]
        node_ip = validate_inspection(inspected, context)
        until = time.monotonic()+90
        while True:
            code, status = docker(context, ['exec', context['name'], 'systemctl', 'is-system-running'], check=False)
            if status in ('running', 'degraded'): break
            require(time.monotonic() < until and code in (0, 1), 'private systemd container did not become usable')
            time.sleep(1)
        raw = docker(context, ['exec', context['name'], '/usr/bin/python3', '-c',
            'import json,os; print(json.dumps({n:os.readlink("/proc/self/ns/"+n) for n in ("net","pid","mnt","cgroup")}))'])
        validate_namespaces(context['outer_namespaces'], json.loads(raw))
        carrier = Path(context['inner_root'])/'control/child-payload.json'
        _new_json(carrier, {'schema_version': 1, 'container': {**{key: context[key] for key in
            ('architecture', 'source', 'runner_temp', 'node_bin', 'outer_namespaces', 'tools', 'uid', 'gid', 'source_manifest_sha256')}, 'node_ip': node_ip}, 'payload': mapped})
        code, _ = docker(context, ['exec', '--workdir', context['source'], context['name'], '/usr/bin/python3',
            str(Path(context['source'])/'hack/upgrade-validation/isolated_container.py'), 'child', '--payload', str(carrier)],
            check=False, timeout=8*60*60)
    except BaseException as error:
        failure = error
    finally:
        try:
            if mapped is not None:
                _chown_public(context, mapped)
            clean['public_output_owned'] = True  # No public output exists before payload validation.
        except BaseException as error:
            failure = failure or error
        finally:
            clean['container'] = remove_owned(context, 'container', context['name']) if container_attempted else True
            clean['network'] = remove_owned(context, 'network', context['network']) if network_attempted else True
            clean['tool_image'] = remove_owned(context, 'image', context['tool_image'])
            try:
                if failure is None and all(clean.values()):
                    result = _copy_public(context, mapped, payload)
                    require(not result.get('ready') or code == 0, 'failed child cannot authorize successful acceptance')
            except BaseException as error:
                failure = error
            finally:
                clean['inner_private_removed'] = _cleanup_inner(context)
            _new_json(Path(context['work'])/'container-cleanup.json', {'kind': 'rainbond-isolated-container-cleanup', **clean})
    if failure is not None:
        if isinstance(failure, (KeyboardInterrupt, SystemExit)): raise failure
        raise ValueError('isolated container execution failed; raw diagnostics withheld') from None
    require(all(clean.values()), 'own isolated resources were not fully cleaned')
    return result


def child(payload_file):
    carrier = json.loads(regular(payload_file, limit=4*1024**2).read_bytes())
    require(carrier.get('schema_version') == 1 and set(carrier) == {'schema_version', 'container', 'payload'}, 'fixed child carrier required')
    context, payload = carrier['container'], carrier['payload']
    require(Path('/.dockerenv').is_file() and os.geteuid() == 0, 'owned root container required')
    validate_namespaces(context['outer_namespaces'], namespaces())
    validate_payload(context, payload)
    require(source_manifest_sha256(validate_source(SOURCE, payload['expected']['source_commits']['rainbond'])) == context['source_manifest_sha256'],
            'mounted runtime/helper source differs from the fixed Git manifest')
    require(SOURCE == Path(context['source']) and Path('/proc/1/comm').read_text().strip() == 'systemd', 'private systemd PID1 and exact read-only candidate source required')
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    require(release.get('ID', '').strip('"') == 'ubuntu' and release.get('VERSION_ID', '').strip('"') == '24.04', 'reviewed Ubuntu Noble tool base required')
    environment = child_environment(os.environ, context['node_bin'])
    # Generate this bridge only after verifying the carrier's namespace identities.
    # It is deliberately not inherited through PUBLIC_ENV or outer Docker --env.
    environment['ACCEPTANCE_CONTAINER_OUTER_NETNS'] = context['outer_namespaces']['net']
    addresses = json.loads(run_command(['ip', '-j', '-4', 'address', 'show', 'scope', 'global']))
    require(any(row.get('family') == 'inet' and row.get('local') == context['node_ip']
                for interface in addresses for row in interface.get('addr_info', [])), 'Docker node IPv4 is not present in the actual inner namespace')
    environment['ACCEPTANCE_CONTAINER_NODE_IP'] = context['node_ip']
    validate_outer(environment, payload['architecture'], payload['expected']['source_commits']['rainbond'])
    require(all(not SENSITIVE_KEY.search(key) or key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM') for key in os.environ)
            and not any(key.upper().endswith('_PROXY') for key in os.environ), 'outer credentials or proxy environment entered the child')
    os.environ.clear(); os.environ.update(environment)
    import disconnected_runtime
    result = disconnected_runtime.run(payload['folder'], payload['architecture'], payload['expected'], payload['output'],
        environment=environment, assets=payload['assets'], entrypoints=payload['entrypoints'], business_context=payload['business_context'])
    _no_credentials(result)
    observed = {'schema_version': 1, 'kind': 'rainbond-container-namespace-observation',
        'outer_namespaces': context['outer_namespaces'], 'inner_namespaces': namespaces(), 'host_network_used': False,
        'network_fence_confined_to_child_namespace': True, 'blackhole_dns': DNS_BLACKHOLE, 'tools': context['tools']}
    observed['source_manifest_sha256'] = context['source_manifest_sha256']
    observed['internal_docker_network'] = True
    path = Path(payload['output'])/'container-isolation.json'; _new_json(path, observed)
    result['evidence_paths'].append(str(path))
    _new_json(Path(payload['output'])/'container-result.json', {'schema_version': 1,
        'kind': 'rainbond-container-execution-result', 'runtime': result})
    return 0 if result.get('ready') is True else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['child']); parser.add_argument('--payload', required=True)
    args = parser.parse_args(argv)
    return child(args.payload)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit('isolated container acceptance failed closed; raw diagnostics withheld') from None

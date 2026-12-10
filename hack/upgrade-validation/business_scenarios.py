"""Prepare pinned tools online, then measure real business builds inside the fence."""
import contextlib
import hashlib
import http.server
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
KUBECTL = '/var/lib/rancher/rke2/bin/kubectl'
CTR = '/var/lib/rancher/rke2/bin/ctr'
MANAGERS = ('npm', 'pip', 'go', 'maven', 'nuget', 'composer')
PACKAGES = {'npm': 'npm/offline-fixture-1.0.0.tgz', 'pip': 'pip/packages/offline_fixture-1.0.0-py3-none-any.whl',
            'go': 'go/offline.fixture/marker/@v/v1.0.0.zip', 'maven': 'maven/offline/fixture/marker/1.0.0/marker-1.0.0.jar',
            'nuget': 'nuget/flat/offlinefixture/1.0.0/offlinefixture.1.0.0.nupkg',
            'composer': 'composer/dist/offline-fixture-1.0.0.zip'}


def require(value, message):
    if not value:
        raise ValueError(message)


def internal_origin(value):
    parsed = urlsplit(value)
    require(parsed.scheme == 'http' and parsed.hostname and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment and parsed.path in ('', '/'), 'internal credential-free HTTP origin required')
    try:
        address = ipaddress.ip_address(parsed.hostname)
        valid = (address.is_private or address.is_loopback) and not (address.is_link_local or address.is_multicast or address.is_unspecified)
    except ValueError:
        valid = parsed.hostname == 'localhost'
    require(valid, 'external fixture origin rejected')
    return value.rstrip('/')


def required_fixtures(architecture):
    require(architecture in ('amd64', 'arm64'), 'native architecture required')
    return list(MANAGERS if architecture == 'amd64' else MANAGERS[:-1])


def build_environment(environment):
    allowed = ('PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'RUNNER_TEMP', 'GITHUB_REPOSITORY', 'GITHUB_SHA',
               'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'RUNNER_ENVIRONMENT', 'GITHUB_REF', 'GITHUB_EVENT_NAME',
               'GITHUB_WORKFLOW_REF', 'GITHUB_WORKFLOW_SHA', 'BUSINESS_CONTEXT', 'BUSINESS_RUN_MODE')
    value = {name: environment[name] for name in allowed if name in environment}
    value.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
                 NO_PROXY='*', no_proxy='*')
    return value


def command(argv, *, environment=None, cwd=None, timeout=180, binary=False):
    arguments = [str(part) for part in argv]
    if arguments and arguments[0] == 'git':
        arguments = ['git', '--no-replace-objects', '-c', 'safe.directory=' + str(REPO), *arguments[1:]]
    try:
        result = subprocess.run(arguments, env=environment, cwd=cwd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('business command unavailable; raw output withheld') from None
    require(result.returncode == 0 and len(result.stdout) <= 8 * 1024**2, 'business command failed; raw output withheld')
    return result.stdout if binary else result.stdout.decode().strip()


def trusted_module(filename, name):
    path = REPO / 'hack/offline-acceptance-assets' / filename
    require(path.is_file() and not path.is_symlink(), 'reviewed asset helper absent')
    source = command(['git', '--no-replace-objects', '-C', REPO, 'show', 'HEAD:' + path.relative_to(REPO).as_posix()], binary=True)
    require(hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(source).digest(), 'asset helper differs from candidate source')
    for dependency in path.parent.glob('*.py'):
        cached = sys.modules.get(dependency.stem)
        if cached is not None:
            location = getattr(cached, '__file__', None)
            require(isinstance(location, str) and Path(location).absolute() == dependency.absolute(),
                    'asset helper dependency was cached from another checkout')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # Asset helpers import their sibling candidate modules. The execution source
    # has already passed the complete Git manifest check before helper loading.
    search_path = list(sys.path)
    try:
        sys.path.insert(0, str(path.parent))
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = search_path
    return module


def official_host(environment):
    require(environment.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and environment.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
            and environment.get('GITHUB_REF') == 'refs/heads/main'
            and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch', 'official hosted main dispatch required')
    require(all(re.fullmatch('[1-9][0-9]*', environment.get(name, '')) for name in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')),
            'actual run and attempt required')


def checked_location(path, runner_temp):
    path, base = Path(path).absolute(), Path(runner_temp).absolute()
    require(base in path.parents and not any(part.is_symlink() for part in (path, *path.parents)), 'business location must be under RUNNER_TEMP')
    return path


def prepare_business(architecture, expected, materials, output, *, environment=None):
    """Before network isolation: install nothing; verify caller-installed locked tools and fetch only pinned helpers."""
    env = dict(os.environ) if environment is None else dict(environment)
    official_host(env)
    required_fixtures(architecture)
    require(command(['git', '--no-replace-objects', '-C', REPO, 'rev-parse', 'HEAD']) == expected['source_commits']['rainbond'],
            'business code must match the candidate')
    source_hashes = {}
    for relative in ('business_scenarios.py', 'harness/disconnected-business.mjs', 'harness/prepare_private.py',
                     'private-helper-pins.json', 'package.json', 'pnpm-lock.yaml'):
        tracked = command(['git', '--no-replace-objects', '-C', REPO, 'show', 'HEAD:' + (ROOT / relative).relative_to(REPO).as_posix()], binary=True)
        digest = hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()
        require(hashlib.sha256(tracked).hexdigest() == digest, 'business source or tool lock differs from candidate')
        source_hashes[relative] = digest
    public = checked_location(output, env['RUNNER_TEMP'])
    require(not public.exists(), 'business evidence directory must be new')
    private = Path(tempfile.mkdtemp(prefix='rainbond-business-', dir=env['RUNNER_TEMP']))
    owned_helpers = False
    try:
        tools = json.loads(command(['node', '-e', "console.log(JSON.stringify({node:process.version,playwright:require('@playwright/test/package.json').version}))"],
                                   cwd=ROOT, environment=build_environment(env)))
        require(tools['node'] == 'v22.22.1' and tools['playwright'] == '1.58.2', 'preinstall locked Node and Playwright before isolation')
        for name in ('package.json', 'pnpm-lock.yaml'):
            require((ROOT / name).is_file(), 'reviewed business tool lock absent')
        helper_link = ROOT / 'harness/api'
        owned_helpers = not (helper_link.exists() or helper_link.is_symlink())
        if owned_helpers:
            command([sys.executable, ROOT / 'harness/prepare_private.py', 'prepare'], environment=env)
        pins = json.loads((ROOT / 'private-helper-pins.json').read_text())
        for name, digest in pins['files'].items():
            require(hashlib.sha256((helper_link / name).read_bytes()).hexdigest() == digest, 'private helper bytes differ')
        fixture_module = trusted_module('fixture_server.py', 'business_fixture_server')
        fixture_root = Path(materials['fixture_root']).absolute()
        lock = fixture_module.verify(fixture_root)
        require(lock.get('maven_plugins_ready') is True, 'real Maven plugin closure required')
        context = {'schema_version': 1, 'architecture': architecture, 'expected': expected, 'private_root': str(private),
                   'output': str(public), 'fixture_root': str(fixture_root), 'fixture_lock_sha256': hashlib.sha256((fixture_root / 'fixture-lock.json').read_bytes()).hexdigest(),
                   'helper_commit': pins['commit'], 'helper_pins': pins['files'], 'owns_private_helpers': owned_helpers,
                   'node': tools['node'], 'playwright': tools['playwright'], 'sources': {}, 'git_gate_root': str(private / 'gates'),
                   'git_observations_root': str(private / 'git-observations'), 'session_file': str(private / 'session.json')}
        context['preparation'] = {'candidate_sha': expected['source_commits']['rainbond'], 'source_sha256': source_hashes,
                                  'node': tools['node'], 'playwright': tools['playwright'],
                                  'private_helper_commit': pins['commit'], 'private_helper_sha256': pins['files']}
        context['git_root'] = str(private / 'sources')
        for name in ('sources', 'gates', 'git-observations'):
            (private / name).mkdir(mode=0o700)
        reporter = private / 'reporter.mjs'
        reporter.write_text("import fs from 'node:fs';export default class R{onTestEnd(t,r){fs.writeFileSync(process.env.BUSINESS_REPORT,JSON.stringify({status:r.status,error_count:r.errors?.length??0})+'\\n')}onError(){}onStdOut(){}onStdErr(){}}")
        config = private / 'playwright.config.mjs'
        config.write_text('export default ' + json.dumps({'testDir': str(ROOT / 'harness'), 'testMatch': 'disconnected-business.mjs',
            'workers': 1, 'retries': 0, 'timeout': 4 * 60 * 60 * 1000, 'reporter': [[str(reporter)]], 'outputDir': str(private / 'playwright-output'),
            'use': {'trace': 'off', 'video': 'off', 'screenshot': 'off'}}) + ';\n')
        context['playwright_config'] = str(config)
        return context
    except BaseException:
        import shutil
        if owned_helpers:
            try:
                command([sys.executable, ROOT / 'harness/prepare_private.py', 'cleanup'], environment=env)
            except ValueError:
                pass
        shutil.rmtree(private)
        raise


def local_image_inventory(reference, architecture):
    """Resolve only already imported containerd content; never fetch a missing tag."""
    def content(digest):
        require(re.fullmatch('sha256:[a-f0-9]{64}', digest), 'immutable content digest required')
        raw = command(['sudo', '-n', CTR, '--address', '/run/k3s/containerd/containerd.sock', '--namespace', 'k8s.io',
                       'content', 'get', digest], binary=True)
        require('sha256:' + hashlib.sha256(raw).hexdigest() == digest, 'imported content bytes differ from trusted digest')
        return json.loads(raw)
    require(isinstance(reference, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?', reference), 'safe configured image reference required')
    fixed = reference
    if '@sha256:' not in fixed:
        rows = command(['sudo', '-n', CTR, '--address', '/run/k3s/containerd/containerd.sock', '--namespace', 'k8s.io', 'images', 'ls']).splitlines()
        matches = [parts[2] for line in rows if len(parts := line.split()) >= 3 and parts[0] == reference]
        require(len(matches) == 1 and re.fullmatch('sha256:[a-f0-9]{64}', matches[0]), 'configured tag is absent or ambiguous in the imported local image store')
        fixed += '@' + matches[0]
    digest = fixed.rsplit('@', 1)[-1]
    document, accepted = content(digest), {digest}
    if 'manifests' in document:
        children = [row['digest'] for row in document['manifests'] if row.get('platform', {}).get('os') == 'linux'
                    and row.get('platform', {}).get('architecture') == architecture]
        require(len(children) == 1, 'one native imported image child required')
        accepted.add(children[0]); document = content(children[0])
    require(isinstance(document.get('config', {}).get('digest'), str) and re.fullmatch('sha256:[a-f0-9]{64}', document['config']['digest']), 'original imported image configuration required')
    accepted.add(document['config']['digest'])
    return {'reference': fixed, 'configured_reference': reference, 'digests': sorted(accepted)}


def buildkit_selection(container, compiled_default):
    """CLI overrides remain independent of imported CNB environments."""
    argv = [*container.get('command', []), *container.get('args', [])]
    if len(argv) >= 3 and Path(argv[0]).name in ('sh', 'bash') and argv[1] == '-c':
        argv = shlex.split(argv[2]) + argv[3:]
    supplied = []
    for index, value in enumerate(argv):
        if value.startswith('--buildkit-image='): supplied.append(value.split('=', 1)[1])
        elif value == '--buildkit-image':
            require(index + 1 < len(argv), 'explicit BuildKit flag is missing its value')
            supplied.append(argv[index + 1])
    require(len(supplied) <= 1, 'ambiguous explicit BuildKit flags')
    selected = supplied[0] if supplied else compiled_default
    source = {'kind': 'explicit-arg', 'flag': '--buildkit-image'} if supplied else {
        'kind': 'compiled-default', 'code_path': 'util/constants/cnb_release_generated.go', 'constant': 'CNBBuildKitImage'}
    names = re.findall(r'\$\(([A-Z_][A-Z0-9_]*)\)|\$\{([A-Z_][A-Z0-9_]*)\}|\$([A-Z_][A-Z0-9_]*)', selected)
    for triple in names:
        name = next(part for part in triple if part)
        env = [row for row in container.get('env', []) if row.get('name') == name]
        require(len(env) == 1 and isinstance(env[0].get('value'), str), 'explicit BuildKit environment is not a resolved literal')
        selected = selected.replace('$(' + name + ')', env[0]['value']).replace('${' + name + '}', env[0]['value']).replace('$' + name, env[0]['value'])
        source['environment_name'] = name
    require(isinstance(selected, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?', selected), 'safe explicit or compiled BuildKit image required')
    return selected, source


def resolve_buildkit_configuration(kubeconfig, architecture, core_sha=None):
    core_sha = core_sha or command(['git', '--no-replace-objects', '-C', REPO, 'rev-parse', 'HEAD'])
    require(re.fullmatch('[a-f0-9]{40}', core_sha), 'fixed platform Core source required')
    raw = command(['git', '--no-replace-objects', '-C', REPO, 'show', core_sha + ':util/constants/cnb_release_generated.go'], binary=True)
    constants = re.findall(rb'\bCNBBuildKitImage\s*=\s*"([^"\r\n]+)"', raw)
    require(len(constants) == 1, 'one fixed Core compiled BuildKit default required')
    controller = json.loads(command(['sudo', '-n', KUBECTL, '--kubeconfig', kubeconfig,
                                     '-n', 'rbd-system', 'get', 'daemonset', 'rbd-chaos', '-o', 'json']))
    containers = controller['spec']['template']['spec']['containers']
    selected_containers = [row for row in containers if row.get('name') == 'rbd-chaos' or row.get('image', '').split('@')[0].rsplit('/', 1)[-1].split(':')[0] == 'rbd-chaos']
    require(len(selected_containers) == 1, 'one actual Chaos container configuration required')
    selected, source = buildkit_selection(selected_containers[0], constants[0].decode())
    require(controller.get('status', {}).get('observedGeneration', -1) >= controller['metadata']['generation'],
            'Chaos controller has not observed its current configuration')
    selector = ','.join(name + '=' + value for name, value in sorted(controller['spec']['selector']['matchLabels'].items()))
    pods = json.loads(command(['sudo', '-n', KUBECTL, '--kubeconfig', kubeconfig,
                               '-n', 'rbd-system', 'get', 'pods', '-l', selector, '-o', 'json']))['items']
    active = [pod for pod in pods if not pod['metadata'].get('deletionTimestamp') and any(
        owner.get('kind') == 'DaemonSet' and owner.get('uid') == controller['metadata']['uid'] for owner in pod['metadata'].get('ownerReferences', []))]
    require(active, 'actual running Chaos Pod configuration required')
    for pod in active:
        actual = [row for row in pod['spec']['containers'] if row.get('name') == selected_containers[0]['name']]
        statuses = [row for row in pod.get('status', {}).get('containerStatuses', []) if row.get('name') == selected_containers[0]['name']]
        require(len(actual) == len(statuses) == 1 and statuses[0].get('ready') is True
                and buildkit_selection(actual[0], constants[0].decode()) == (selected, source),
                'running Chaos Pod has not applied the effective BuildKit configuration')
    source['core_source_sha'] = core_sha
    if source['kind'] == 'compiled-default': source['source_file_sha256'] = hashlib.sha256(raw).hexdigest()
    inventory = local_image_inventory(selected, architecture)
    return {**inventory, 'source': source, 'configuration_sha256': hashlib.sha256(json.dumps({'reference': selected, 'resolved_reference': inventory['reference'], 'source': source}, sort_keys=True).encode()).hexdigest(),
            'controller_uid': controller['metadata']['uid'], 'cnb_activation_controls_buildkit': False}


def snapshot_inventory(snapshot, architecture, kubeconfig, *, buildkit_config=None):
    """Bind CNB Builder/Run to the snapshot; global Dockerfile BuildKit is a separate configuration."""
    require(re.fullmatch('[a-f0-9]{64}', snapshot.get('id', '')), 'actual immutable snapshot required')
    result = dict(snapshot)
    result['runtime_architecture'] = architecture
    result['accepted_images'] = {}
    for role, reference in snapshot.get('images', {}).items():
        if role not in ('builder', 'run', 'php_builder', 'php_run') or (architecture == 'arm64' and role.startswith('php_')):
            continue
        result['accepted_images'][role] = local_image_inventory(reference, architecture)
    require({'builder', 'run'} <= set(result['accepted_images']), 'actual CNB Builder and Run graph required')
    if buildkit_config is not None:
        result['buildkit_config'] = buildkit_config
    return result


def validate_result(value, architecture):
    require(value.get('schema_version') == 1 and value.get('kind') == 'rainbond-disconnected-business'
            and value.get('architecture') == architecture and value.get('complete') is True
            and value.get('source_build_push_pull_http_passed') is True and value.get('persistent_data_preserved') is True,
            'complete real business build result required')
    rows = value.get('results')
    require(isinstance(rows, list) and len(rows) == len(required_fixtures(architecture))
            and {row.get('fixture') for row in rows} == set(required_fixtures(architecture)), 'each supported language must execute once')
    for row in rows:
        require(row.get('actual_build_status') == 'success'
                and all(row.get(key) is True for key in ('dependency_marker_verified', 'builder_run_verified', 'new_pod_pull_verified', 'runtime_version_verified'))
                and all(isinstance(row.get(key), str) and row[key] for key in ('service_id', 'git_commit', 'pod_uid', 'event_id', 'imageID')),
                'actual dependency/build/Pod/HTTP evidence is missing')
        require(re.fullmatch('[a-f0-9]{40}', row['git_commit'])
                and re.search('sha256:[a-f0-9]{64}$', row['imageID'])
                and re.fullmatch('[a-f0-9]{64}', row.get('snapshot_id', ''))
                and isinstance(row.get('actual_response'), str) and row['actual_response'].startswith('rainbond-offline-dependency-1.0.0 runtime=')
                and re.search('@sha256:[a-f0-9]{64}$', row.get('pushed_reference', ''))
                and row.get('build_pod', {}).get('pod_uid') and re.search('sha256:[a-f0-9]{64}$', row['build_pod'].get('imageID', '')),
                'raw source, builder, registry digest or runtime HTTP evidence is missing')
        require(row.get('request_identity') == {'service_id': row['service_id'], 'event_id': row['event_id'], 'build_version': row.get('build_version')}
                and isinstance(row.get('build_version'), str) and re.fullmatch('[0-9]{1,32}', row['build_version'])
                and row.get('observed_snapshot_id') == row['snapshot_id'] == row['build_pod'].get('observed_snapshot_id')
                and row.get('observed_dependency_mirror') == row['build_pod'].get('observed_dependency_mirror')
                and row.get('observed_dependency_mount') == row['build_pod'].get('observed_dependency_mount')
                and isinstance(row.get('observed_dependency_mirror'), str)
                and ('/releases/' + row['snapshot_id'] + '/') in row['observed_dependency_mirror']
                and row.get('observed_dependency_mount', {}).get('read_only') is True,
                'fixed request identity and actual readonly SDK snapshot observations are required')
    require(value.get('buildkit', {}).get('actual_pod_verified') is True and value['buildkit'].get('app_http_verified') is True,
            'real BuildKit build, pushed image and HTTP required')
    require(all(value.get('persistence', {}).get(key) is True for key in ('same_service_id', 'same_pvc_uid', 'same_data_sha256')),
            'original component data did not survive replacement')
    return True


def validate_requests(rows, architecture, locked_files=None):
    require(isinstance(rows, list), 'internal dependency request log required')
    for manager in required_fixtures(architecture):
        require(any(row.get('path') == PACKAGES[manager] and row.get('status') == 200
                    and type(row.get('bytes')) is int and row['bytes'] > 0
                    and (locked_files is None or row.get('sha256') == locked_files[PACKAGES[manager]]['sha256']) for row in rows),
                'actual locked internal dependency download missing: ' + manager)
    return True


@contextlib.contextmanager
def business_servers(context, node_ip):
    """Only internal GET dependency bytes and read-only smart Git; no HTTP control endpoint."""
    internal_origin('http://' + node_ip)
    fixture = trusted_module('fixture_server.py', 'business_fixture_server')
    sys.path.insert(0, str(ROOT / 'harness'))
    import git_fixture_server
    requests, guard, stopping = [], threading.Lock(), threading.Event()
    server = fixture.server(Path(context['fixture_root']), node_ip, 0)
    original = server.RequestHandlerClass
    def record_observation(path, value):
        temporary = path.with_name(path.name + '.' + str(threading.get_ident()) + '.tmp')
        temporary.write_text(json.dumps(value)); temporary.replace(path)
    def hold(name, path):
        gate = Path(context['git_gate_root']) / (name + '.json')
        if not gate.is_file() or gate.is_symlink(): return True
        value = json.loads(gate.read_bytes())
        require(value.get('mode') == 'hold' and re.fullmatch('[a-zA-Z0-9_-]{1,128}', value.get('generation', '')),
                'invalid private fixture gate')
        observation = Path(context['git_observations_root']) / (name + '.json')
        with guard:
            previous = json.loads(observation.read_bytes()) if observation.exists() else {}
            count = previous.get('request_count', 0) + 1 if previous.get('generation') == value['generation'] else 1
            record_observation(observation, {'generation': value['generation'], 'waiting': True, 'request_count': count, 'path': path})
        deadline = time.monotonic() + 600
        while gate.exists() and time.monotonic() < deadline and not stopping.is_set(): time.sleep(0.1)
        with guard:
            count = json.loads(observation.read_bytes()).get('request_count', count)
            record_observation(observation, {'generation': value['generation'], 'waiting': False, 'timed_out': gate.exists() and not stopping.is_set(),
                                            'cancelled': stopping.is_set(), 'request_count': count, 'path': path})
        return not gate.exists() and not stopping.is_set()
    class Logged(original):
        def send_response(self, code, message=None):
            self.business_status = code
            return super().send_response(code, message)
        def respond(self, data, mime):
            self.business_bytes = len(data)
            self.business_sha256 = hashlib.sha256(data).hexdigest()
            return super().respond(data, mime)
        def do_GET(self):
            category = unquote(urlsplit(self.path).path).lstrip('/').split('/', 1)[0]
            if category in MANAGERS and not hold('mirror-' + category, urlsplit(self.path).path):
                self.send_error(503, 'controlled dependency wait reached its limit')
                return
            super().do_GET()
            path = unquote(urlsplit(self.path).path).lstrip('/')
            with guard:
                if len(requests) < 100000 and path.split('/', 1)[0] in MANAGERS:
                    requests.append({'path': path, 'status': getattr(self, 'business_status', 0),
                                     'bytes': getattr(self, 'business_bytes', 0), 'sha256': getattr(self, 'business_sha256', ''),
                                     'monotonic_ns': time.monotonic_ns()})
    server.RequestHandlerClass = Logged
    git_root = Path(context['private_root']) / 'sources'
    original_git = git_fixture_server.handler(git_root)
    class Gated(original_git):
        def serve(self):
            match = re.fullmatch(r'/([a-z0-9][a-z0-9_-]*)\.git/(?:info/refs|git-upload-pack)', urlsplit(self.path).path)
            if match:
                name = match.group(1)
                if not hold(name, urlsplit(self.path).path):
                    self.send_error(503, 'controlled fixture wait reached its limit')
                    return
            super().serve()
        do_GET = serve
        do_POST = serve
    git_server = http.server.ThreadingHTTPServer((node_ip, 0), Gated)
    workers = [threading.Thread(target=item.serve_forever, daemon=True) for item in (server, git_server)]
    for worker in workers: worker.start()
    try:
        context.update(mirror_url='http://' + node_ip + ':' + str(server.server_port),
                       source_origin='http://' + node_ip + ':' + str(git_server.server_port))
        yield requests
    finally:
        stopping.set()
        for item in (server, git_server): item.shutdown(); item.server_close()
        for worker in workers: worker.join(timeout=5)


def run_business(context, *, console_url, node_ip, kubeconfig, runtime_snapshot, environment=None):
    """Inside the caller's verified network fence. No tool or private-source downloads occur."""
    env = dict(os.environ) if environment is None else dict(environment)
    official_host(env)
    internal_origin(console_url)
    output = Path(context['output']); require(not output.exists(), 'business evidence must be new')
    output.mkdir(mode=0o700)
    (output / 'preparation.json').write_text(json.dumps(context['preparation'], sort_keys=True, indent=2)+'\n')
    value = {'schema_version': 1, 'kind': 'rainbond-disconnected-business', 'architecture': context['architecture'],
             'complete': False, 'source_build_push_pull_http_passed': False, 'persistent_data_preserved': False}
    requests = []
    try:
        for name, digest in context['helper_pins'].items():
            require(hashlib.sha256((ROOT / 'harness/api' / name).read_bytes()).hexdigest() == digest, 'private helper changed after preparation')
        buildkit_before = resolve_buildkit_configuration(kubeconfig, context['architecture'], context['expected']['source_commits']['rainbond'])
        snapshot = snapshot_inventory(runtime_snapshot, context['architecture'], kubeconfig, buildkit_config=buildkit_before)
        context.update(console_url=console_url, node_ip=node_ip, kubeconfig=str(kubeconfig), runtime_snapshot=snapshot)
        context_file = Path(context['private_root']) / 'context.json'
        context['context_file'] = str(context_file)
        report = Path(context['private_root']) / 'test-status.json'
        with business_servers(context, node_ip) as requests:
            context_file.write_text(json.dumps(context)); context_file.chmod(0o600)
            child_env = build_environment(env)
            child_env.update(BUSINESS_CONTEXT=str(context_file), BUSINESS_REPORT=str(report), BUSINESS_RUN_MODE='business')
            command(['node', ROOT / 'node_modules/@playwright/test/cli.js', 'test', '--config', context['playwright_config']],
                    cwd=ROOT, environment=child_env, timeout=4*60*60)
            value = json.loads((output / 'business-result.json').read_bytes())
            validate_result(value, context['architecture'])
            fixture_lock = json.loads((Path(context['fixture_root']) / 'fixture-lock.json').read_bytes())
            require(hashlib.sha256((Path(context['fixture_root']) / 'fixture-lock.json').read_bytes()).hexdigest() == context['fixture_lock_sha256'],
                    'fixture inventory changed during the disconnected build')
            validate_requests(requests, context['architecture'], fixture_lock['files'])
        value.update(internal_dependency_downloads_verified=True, fixture_lock_sha256=context['fixture_lock_sha256'],
                     snapshot_id=snapshot['id'], snapshot_lock_sha256=snapshot['lock_sha256'])
        buildkit_after = resolve_buildkit_configuration(kubeconfig, context['architecture'], context['expected']['source_commits']['rainbond'])
        require(buildkit_before['configuration_sha256'] == buildkit_after['configuration_sha256'], 'global BuildKit configuration changed during business builds')
        value['buildkit_configuration'] = {'before': buildkit_before, 'after': buildkit_after, 'preserved': True,
                                          'cnb_activation_controls_buildkit': False}
    except Exception:
        value.update(complete=False, source_build_push_pull_http_passed=False,
                     error='business builds incomplete; raw source, credentials and command logs withheld')
    (output / 'dependency-requests.json').write_text(json.dumps(requests, sort_keys=True, indent=2)+'\n')
    (output / 'business-result.json').write_text(json.dumps(value, sort_keys=True, indent=2)+'\n')
    return value


def cleanup_business(context, *, environment=None):
    env = dict(os.environ) if environment is None else dict(environment)
    official_host(env)
    if context.get('owns_private_helpers'):
        command([sys.executable, ROOT / 'harness/prepare_private.py', 'cleanup'], environment=env)
    import shutil
    private = checked_location(context['private_root'], env['RUNNER_TEMP'])
    require(private.name.startswith('rainbond-business-'), 'unexpected private cleanup scope')
    shutil.rmtree(private)

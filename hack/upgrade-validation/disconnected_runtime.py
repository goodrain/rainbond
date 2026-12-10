"""Native disposable-host ROI execution and explicitly incomplete live evidence.

The full folder is materialized by the authenticated release entry point before
this module runs. No uploaded command, driver, kubeconfig or remote host is
accepted. Only the official main hosted job may install on its own empty VM.
Unimplemented or unexecuted business scenarios remain false.
"""
import hashlib
import base64
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ('network_isolated', 'cold_cache', 'install_passed', 'upgrade_passed',
          'source_build_push_pull_http_passed', 'rollback_passed', 'negative_cases_passed',
          'active_environment_persisted', 'frozen_requests_preserved', 'environment_switch_verified')
RUNTIME_ROLES = frozenset(('rbd-api', 'rbd-chaos', 'rbd-worker', 'rbd-mq', 'rainbond', 'rainbond-operator'))
KUBECTL = '/var/lib/rancher/rke2/bin/kubectl'
KUBECONFIG = '/etc/rancher/rke2/rke2.yaml'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def command(argv, *, timeout=180, cwd=None, environment=None, input_data=None):
    """Discard raw diagnostics; they can include installation auth or DB state."""
    env = environment or {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR') if key in os.environ}
    if argv and str(argv[0]) == 'git':
        argv = ['git', '--no-replace-objects', '-c', 'safe.directory='+str(ROOT), *argv[1:]]
    try:
        done = subprocess.run([str(x) for x in argv], input=input_data, env=env, cwd=cwd,
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('isolated runtime command unavailable or timed out') from None
    require(done.returncode == 0, 'isolated runtime command failed')
    require(len(done.stdout) <= 16 * 1024**2, 'runtime metadata exceeded its bound')
    return done.stdout.decode()


def host_identity(environment, architecture):
    require(environment.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and environment.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
            and environment.get('GITHUB_REF') == 'refs/heads/main'
            and environment.get('GITHUB_WORKFLOW_REF') == 'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main',
            'only the dedicated official main hosted acceptance job may install')
    require(all(re.fullmatch('[1-9][0-9]*', environment.get(name, '')) for name in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')),
            'actual Actions run and attempt required')
    actual = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine().lower())
    require(platform.system() == 'Linux' and architecture in ('amd64', 'arm64') and architecture == actual,
            'matching native Linux architecture required')
    return 'rbacc' + environment['GITHUB_RUN_ID'] + 'a' + environment['GITHUB_RUN_ATTEMPT']


def safe_locations(folder, output, runner_temp):
    base = Path(runner_temp).absolute()
    folder, output = Path(folder).absolute(), Path(output).absolute()
    require(base.is_dir() and folder.is_dir(), 'existing runner temporary directory and complete package required')
    for value in (base, folder, output):
        require(not any(part.is_symlink() for part in (value, *value.parents)), 'linked runtime location rejected')
    require(base in folder.parents and base in output.parents and folder != output
            and folder not in output.parents and output not in folder.parents,
            'package and evidence must have distinct locations under actual RUNNER_TEMP')
    require(not output.exists(), 'refusing existing runtime evidence')
    return folder, output


def file_sha(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as source:
        for data in iter(lambda: source.read(1024**2), b''):
            checksum.update(data)
    return checksum.hexdigest()


def independent_file(path, checksum=None):
    path = Path(path).absolute()
    require(not any(part.is_symlink() for part in (path, *path.parents)) and path.is_file()
            and path.stat().st_nlink == 1, 'original independent file required')
    if checksum is not None:
        require(re.fullmatch('[a-f0-9]{64}', checksum) and file_sha(path) == checksum, 'original file checksum differs')
    return path


def validated_assets(assets, folder, expected):
    require(isinstance(assets, dict) and assets.get('complete') is True and assets.get('closure_only') is True
            and assets.get('platform_deployed') is False, 'complete input closure receipt required')
    for key in ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits', 'cnb_manifest_sha256', 'lock_sha256', 'registry_refs'):
        if key in expected:
            require(assets.get(key) == expected[key], 'materialized input candidate binding differs')
    materials = assets.get('materialized')
    names = ('current_folder', 'baseline_folder', 'current_sums_sha256', 'baseline_sums_sha256',
             'environment_a', 'environment_b', 'fixture_root', 'mirror_sources', 'platform', 'public_trust',
             'bootstrap_blueprint', 'bootstrap_blueprint_sha256')
    require(isinstance(materials, dict) and all(materials.get(name) for name in names), 'complete nested materialized assets required')
    require(Path(materials['current_folder']).absolute() == Path(folder).absolute(), 'materialized current folder differs')
    require(all(isinstance(materials[key], str) and re.fullmatch('[a-f0-9]{64}', materials[key])
                for key in ('current_sums_sha256', 'baseline_sums_sha256')), 'externally bound folder inventories required')
    return materials


def bound_entrypoints(entrypoints, expected):
    require(isinstance(entrypoints, dict) and isinstance(entrypoints.get('directory'), str), 'original candidate entrypoints required')
    directory = Path(entrypoints['directory']).absolute()
    checksum = expected.get('entrypoints_sha256')
    require(isinstance(checksum, str) and re.fullmatch('[a-f0-9]{64}', checksum), 'externally bound entrypoint digest required')
    manifest_path = independent_file(directory/'entrypoints.json', checksum)
    raw = manifest_path.read_bytes()
    require(len(raw) <= 4*1024**2 and entrypoints.get('sha256') == checksum, 'bounded original entrypoint manifest required')
    manifest = json.loads(raw)
    require(manifest == entrypoints.get('manifest') and manifest.get('schema_version') == 1
            and manifest.get('kind') == 'rainbond-release-entrypoints' and manifest.get('ready') is True
            and manifest.get('test_only') is False and manifest.get('version') == expected['version']
            and manifest.get('producer') == expected['candidate_producer']
            and manifest.get('producer_file_sha256') == expected['producer_file_sha256']
            and manifest.get('source_commits') == expected['source_commits'], 'original entrypoint identity differs')
    semver = re.fullmatch(r'v([0-9]+\.[0-9]+\.[0-9]+)-release', expected['version'])
    require(semver is not None, 'formal release version required')
    chart_name = 'rainbond-'+semver[1]+'.tgz'
    require(set(manifest.get('files', {})) == {'install.sh', 'upgrade-versions.json', 'chart.patch', chart_name}, 'complete staged entrypoint file set required')
    for name, metadata in manifest['files'].items():
        file = independent_file(directory/name, metadata.get('sha256'))
        require(type(metadata.get('size')) is int and file.stat().st_size == metadata['size'] and metadata['size'] <= 4*1024**2,
                'original staged entrypoint size differs')
    feed = json.loads((directory/'upgrade-versions.json').read_bytes())
    selected = [row for row in feed if row.get('version') == expected['version']]
    require(len(selected) == 1, 'one exact candidate feed entry required')
    targets = selected[0].get('images', {})
    roles = {'rbd-api': 'rbd-api', 'rbd-app-ui': 'rainbond', 'rbd-chaos': 'rbd-chaos', 'rbd-worker': 'rbd-worker'}
    require(set(targets) == set(roles) and all(any(row.get('role') == role and row.get('reference') == targets[component]
                for row in expected['registry_refs']) for component, role in roles.items()), 'ordinary four-component feed must retain MQ and bind exact candidate targets')
    return {'version': expected['version'], 'chart': directory/chart_name, 'feed': directory/'upgrade-versions.json', 'install_script': directory/'install.sh',
            'chart_sha256': manifest['files'][chart_name]['sha256'], 'targets': targets, 'sha256': checksum,
            'updated_components': sorted(roles), 'retained_component': 'rbd-mq'}


def trusted_host_helper(expected):
    path = independent_file(ROOT/'hack/offline-acceptance-assets/host_path.py')
    source = command(['git', '-C', ROOT, 'show', expected['source_commits']['rainbond']+':hack/offline-acceptance-assets/host_path.py']).encode()
    require(hashlib.sha256(source).hexdigest() == file_sha(path), 'host installation helper differs from exact candidate source')
    spec = importlib.util.spec_from_file_location('rainbond_acceptance_host_path', path)
    require(spec is not None and spec.loader is not None, 'trusted host helper unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, path


def bootstrap_from_entrypoints(host, bound, materials, expected, private_directory, kubeconfig, drain_evidence):
    require(materials.get('candidate_values') and materials.get('candidate_values_sha256'),
            'reviewed candidate Helm values are absent; first migration unsupported')
    target = independent_file(materials['candidate_values'], materials['candidate_values_sha256'])
    host.validate_legacy_drain(drain_evidence)
    original = command(['sudo', '-n', 'helm', 'get', 'values', 'rainbond', '--namespace', 'rbd-system',
                        '--kubeconfig', kubeconfig, '--output', 'json'])
    original_value = json.loads(original)
    require(isinstance(original_value, dict), 'actual installed Helm values required')
    original_path = Path(private_directory)/'original-helm-values.json'
    require(not original_path.exists(), 'refusing previous private Helm values')
    original_path.write_text(original)
    original_path.chmod(0o600)
    import yaml
    candidate = yaml.safe_load(target.read_text())
    require(isinstance(candidate, dict) and candidate.get('Cluster', {}).get('installVersion') == expected['version']
            and candidate.get('offlineUpgrade', {}).get('enabled') is True, 'reviewed capability overlay must bind candidate and durable offline manager')
    prefix = candidate['Cluster'].get('rainbondImageRepository') or original_value.get('Cluster', {}).get('rainbondImageRepository')
    require(isinstance(prefix, str) and all(image.split('@')[0].rsplit('/', 1)[0] == prefix for image in bound['targets'].values()),
            'reviewed Helm image repository does not consume the original feed targets')
    def privileged_runner(argv, **kwargs):
        require(argv and argv[0] in ('kubectl', 'helm'), 'unexpected host helper command')
        return subprocess.run(['sudo', '-n', KUBECTL if argv[0] == 'kubectl' else 'helm', *argv[1:]], **kwargs)
    result = host.bootstrap_capability(bound['chart'], bound['chart_sha256'],
        original_path, file_sha(original_path), target, materials['candidate_values_sha256'],
        kubeconfig=kubeconfig, drain_evidence=drain_evidence, runner=privileged_runner)
    return {**result, 'entrypoints_sha256': bound['sha256'], 'target_feed_consumed': bound['targets'],
            'original_chart_consumed': str(bound['chart']), 'signed_upgrade_passed': False}


def snapshot_state(client, kc):
    view = client.request('GET', '/build-environments')
    identity = view.get('active_id')
    require(isinstance(identity, str) and re.fullmatch('[a-f0-9]{64}', identity), 'actual initialized active environment required')
    pointer = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-active-environment', '-o', 'json'))['data']
    require(pointer.get('snapshot_id') == identity and pointer.get('revision'), 'API and persistent active pointer differ')
    document = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-env-'+identity[:40], '-o', 'json'))
    raw = document['data']['snapshot.json'].encode()
    snapshot = json.loads(raw)
    require(snapshot.get('id') == identity and document.get('immutable') is True, 'active snapshot must be the actual immutable record')
    return {'id': identity, 'revision': pointer['revision'], 'sha256': hashlib.sha256(raw).hexdigest(), 'snapshot': snapshot}


def require_snapshot_inventory(state, environment):
    snapshot = state['snapshot']
    require(snapshot.get('lock_sha256') == environment['lock_sha256']
            and snapshot.get('languages') == environment['languages'], 'active runtime inventory differs from signed package')
    require(set(snapshot.get('images', {})) == set(environment['images']) and all(
        snapshot['images'][role].rsplit('@', 1)[-1] == image.rsplit('@', 1)[-1] for role, image in environment['images'].items()),
        'stored signed image assets differ from the immutable environment inventory')


def public_snapshot(state):
    return {key: state[key] for key in ('id', 'revision', 'sha256')}


def exercise_environment_imports(host, client, kc, materials, output, result, *, buildkit_observer=None):
    """Real receiver operations and persistence, never a substitute for builds."""
    snapshots = []
    for label in ('a', 'b'):
        environment = materials['environment_'+label]
        if buildkit_observer:
            buildkit_observer('before-import-'+label)
        archive = independent_file(environment['archive'], environment['archive_ref']['sha256'])
        package = host.upload(client, archive, environment['archive_ref']['sha256'])
        require(package.get('kind') == 'build-environment', 'receiver did not verify an environment package')
        target = package.get('manifest_sha256')
        require(isinstance(target, str) and re.fullmatch('[a-f0-9]{64}', target), 'receiver environment identity missing')
        # Planning initializes an explicit original bootstrap once. Capture it
        # before executing import so that bootstrap creation is not activation.
        plan = client.request('POST', '/packages/'+package['id']+'/plans', {'action': 'import'})
        require(plan.get('can_execute') is True and plan.get('snapshot_id') == target, 'actual import plan did not pass')
        before = snapshot_state(client, kc)
        imported = host.execute(client, package['id'], 'import')
        require(imported.get('status') == 'succeeded', 'actual import operation did not finish')
        after = snapshot_state(client, kc)
        require(public_snapshot(before) == public_snapshot(after), 'import activated or replaced the original environment')
        if buildkit_observer:
            buildkit_observer('after-import-'+label)
        accepted = []
        activated = host.activate(client, target, on_accepted=accepted.append)
        require(accepted and activated.get('status') == 'succeeded', 'activation must be accepted then actually finish')
        active = snapshot_state(client, kc)
        require(active['id'] == target, 'explicit activation did not persist the selected environment')
        require_snapshot_inventory(active, environment)
        if buildkit_observer:
            buildkit_observer('after-activate-'+label)
        snapshots.append(active)
        write_evidence(output, 'environment-'+label+'-operations.json', {'import_left_active_unchanged': True,
            'package_id': package['id'], 'import_operation_id': imported.get('operation_id'),
            'activate_operation_id': activated.get('operation_id'), 'before': public_snapshot(before),
            'active': public_snapshot(active), 'actual_inventory_matches_signed_environment': True,
            'business_build_executed': False}, result)
    require(snapshots[0]['id'] != snapshots[1]['id'] and materials['environment_a']['lock_sha256'] != materials['environment_b']['lock_sha256'],
            'two genuinely different signed environments required')
    result['environment_api_switch_observed'] = True
    return snapshots


def restart_and_observe(host, client_factory, kc, materials, output, result):
    with client_factory() as client:
        before = snapshot_state(client, kc)
    retained = json.loads(kc('-n', 'rbd-system', 'get', 'configmaps', '-l', 'rainbond.io/cnb-environment=true', '-o', 'json'))
    original = {row['metadata']['name']: hashlib.sha256(row['data']['snapshot.json'].encode()).hexdigest() for row in retained['items']}
    bootstrap_records = {row['metadata']['name']: hashlib.sha256(row['data']['snapshot.json'].encode()).hexdigest()
                         for row in retained['items'] if json.loads(row['data']['snapshot.json']).get('bootstrap') is not None}
    require(bootstrap_records, 'original bootstrap record must be retained')
    history_before = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-environment-history', '-o', 'json'))['data']
    for kind, role in (('deployment', 'rbd-api'), ('daemonset', 'rbd-chaos')):
        controller = json.loads(kc('-n', 'rbd-system', 'get', kind, role, '-o', 'json'))
        labels = ','.join(key+'='+value for key, value in sorted(controller['spec']['selector']['matchLabels'].items()))
        old = {pod['metadata']['uid'] for pod in json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', labels, '-o', 'json'))['items'] if not pod['metadata'].get('deletionTimestamp')}
        require(old, 'original runtime Pod identity missing')
        kc('-n', 'rbd-system', 'rollout', 'restart', kind+'/'+role)
        kc('-n', 'rbd-system', 'rollout', 'status', kind+'/'+role, '--timeout=900s')
        new = {pod['metadata']['uid'] for pod in json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', labels, '-o', 'json'))['items'] if not pod['metadata'].get('deletionTimestamp')}
        require(new and old.isdisjoint(new), 'runtime process was not actually replaced')
        with client_factory() as client:
            after = snapshot_state(client, kc)
        require(public_snapshot(after) == public_snapshot(before), 'API/chaos restart replaced active runtime identity')
        write_evidence(output, role+'-restart.json', {'before_pod_uids': sorted(old), 'after_pod_uids': sorted(new),
            'active_before': public_snapshot(before), 'active_after': public_snapshot(after)}, result)
    after_records = json.loads(kc('-n', 'rbd-system', 'get', 'configmaps', '-l', 'rainbond.io/cnb-environment=true', '-o', 'json'))
    current = {row['metadata']['name']: hashlib.sha256(row['data']['snapshot.json'].encode()).hexdigest() for row in after_records['items']}
    history_after = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-cnb-environment-history', '-o', 'json'))['data']
    require(current == original and history_after == history_before, 'retained snapshot/bootstrap/history changed on restart')
    result['active_environment_persisted'] = True
    write_evidence(output, 'environment-persistence.json', {'active_environment_persisted': True,
        'all_retained_snapshots_equal': True, 'original_bootstrap_identity_preserved': True,
        'history_unchanged': True, 'snapshot_hashes': current, 'business_build_executed': False}, result)


def package_metadata(folder, architecture, expected):
    record_path = folder / 'test-bundle.json'
    require(not record_path.is_symlink() and record_path.is_file() and record_path.stat().st_nlink == 1
            and record_path.stat().st_size <= 8 * 1024**2, 'bounded original complete-folder metadata required')
    record = json.loads(record_path.read_bytes())
    require(record.get('schema_version') == 1 and record.get('kind') == 'rainbond-platform-test-bundle'
            and record.get('test_only') is False and record.get('input_contract_mode') == 'production'
            and record.get('architecture') == architecture and record.get('platform_tag') == expected['version'],
            'the current architecture-specific production folder is required')
    names = set()
    for item in record.get('assets', []):
        name = item.get('name', '')
        require(isinstance(name, str) and name and not name.startswith('/') and '..' not in Path(name).parts
                and '\\' not in name and name not in names, 'unsafe or duplicate package asset')
        names.add(name)
        path = folder / name
        require(not any(part.is_symlink() for part in (path, *path.parents)) and path.is_file()
                and path.stat().st_nlink == 1 and type(item.get('bytes')) is int
                and path.stat().st_size == item['bytes'] and file_sha(path) == item.get('sha256'),
                'original complete-folder asset bytes differ')
    require({'roi', 'verify-cnb', 'cluster.yaml.example'} <= names, 'installer, verifier and original configuration template required')
    sys.path.insert(0, str(ROOT/'hack/cnb-release'))
    import offline_continuation
    cnb_path = folder/'offline-packages/cnb-release.json'
    require(cnb_path.is_file() and cnb_path.stat().st_size <= 8 * 1024**2
            and not any(path.is_symlink() for path in (cnb_path, *cnb_path.parents)), 'original bounded CNB manifest required')
    raw = cnb_path.read_bytes()
    cnb = json.loads(raw)
    original = offline_continuation.verify_projection(cnb) if cnb.get('offline_continuation') else raw
    require(hashlib.sha256(original).hexdigest() == expected['cnb_manifest_sha256']
            and cnb.get('lock_sha256') == expected['lock_sha256'], 'original CNB manifest/lock differs from candidate')
    require(record.get('platform_images') == expected.get('platform_images'), 'package platform graph differs from original producer')
    return record


def assert_inner_namespace():
    outer = os.environ.get('ACCEPTANCE_CONTAINER_OUTER_NETNS', '')
    require(Path('/.dockerenv').is_file() and re.fullmatch(r'net:\[[0-9]+\]', outer),
            'fence requires the dedicated inner container and actual outer network namespace')
    try:
        inner = os.readlink('/proc/self/ns/net')
    except OSError:
        raise ValueError('actual inner network namespace unavailable') from None
    require(re.fullmatch(r'net:\[[0-9]+\]', inner) and inner != outer,
            'refusing to change the outer runner network namespace')
    return {'inner_namespace': inner, 'outer_namespace': outer}


def container_node_ip(environment):
    value = environment.get('ACCEPTANCE_CONTAINER_NODE_IP', '')
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ValueError('verified inner container node address required') from None
    require(address.version == 4 and not (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified),
            'actual private container node IPv4 required')
    devices = json.loads(command(['ip', '-j', '-4', 'address', 'show', 'scope', 'global']))
    require(any(row.get('family') == 'inet' and row.get('local') == value
                for device in devices for row in device.get('addr_info', [])), 'container carrier address is not present in the actual namespace')
    return value


class NetworkFence:
    """Insert and remove only this run's own egress jumps and chains.

    Loopback, this host's exact address and the fixed RKE2 Pod/Service networks
    are available. No external DNS, proxy, metadata address or public route is
    permitted. Existing rules are neither flushed nor replaced.
    """
    def __init__(self, name, node_ip):
        require(re.fullmatch('rbacc[0-9]+a[0-9]+', name) and len(name) <= 28, 'bounded run network identity required')
        require(ipaddress.ip_address(node_ip).version == 4, 'actual native node IPv4 required')
        self.name, self.node_ip, self.created, self.jumps = name, node_ip, [], []

    def __enter__(self):
        self.namespaces = assert_inner_namespace()
        try:
            for tool in ('iptables', 'ip6tables'):
                command(['sudo', '-n', tool, '-w', '-N', self.name])
                self.created.append(tool)
                if tool == 'iptables':
                    # Docker's embedded DNS proxy can otherwise forward a
                    # loopback query through the outer daemon's network.
                    command(['sudo', '-n', tool, '-w', '-A', self.name, '-d', '127.0.0.11/32', '-j', 'DROP'])
                destinations = ['127.0.0.0/8', self.node_ip+'/32', '10.42.0.0/16', '10.43.0.0/16'] if tool == 'iptables' else ['::1/128']
                for destination in destinations:
                    command(['sudo', '-n', tool, '-w', '-A', self.name, '-d', destination, '-j', 'RETURN'])
                command(['sudo', '-n', tool, '-w', '-A', self.name, '-j', 'DROP'])
                for hook in ('OUTPUT', 'FORWARD'):
                    command(['sudo', '-n', tool, '-w', '-I', hook, '1', '-j', self.name])
                    self.jumps.append((tool, hook))
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        failed = False
        for tool, hook in reversed(self.jumps):
            try:
                command(['sudo', '-n', tool, '-w', '-D', hook, '-j', self.name])
            except ValueError:
                failed = True
        for tool in reversed(self.created):
            try:
                command(['sudo', '-n', tool, '-w', '-F', self.name])
                command(['sudo', '-n', tool, '-w', '-X', self.name])
            except ValueError:
                failed = True
        require(not failed, 'failed to restore own acceptance network rules')

    def verify(self):
        for tool in self.created:
            for hook in ('OUTPUT', 'FORWARD'):
                command(['sudo', '-n', tool, '-w', '-C', hook, '-j', self.name])
            command(['sudo', '-n', tool, '-w', '-C', self.name, '-j', 'DROP'])
        if 'iptables' in self.created:
            command(['sudo', '-n', 'iptables', '-w', '-C', self.name, '-d', '127.0.0.11/32', '-j', 'DROP'])
        for endpoint in ('https://1.1.1.1', 'https://[2606:4700:4700::1111]'):
            done = subprocess.run(['curl', '--noproxy', '*', '--silent', '--connect-timeout', '3', '--max-time', '5', endpoint],
                                  capture_output=True, timeout=10,
                                  env={key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ})
            require(done.returncode != 0, 'public egress remained available inside the fence')
        return {'ipv4_and_ipv6_filter_active': True, 'external_ipv4_and_ipv6_http_blocked': True,
                'docker_embedded_dns_proxy_blocked': True,
                'only_loopback_exact_node_and_rke2_networks_allowed': True}

    def verify_priority(self):
        for tool in self.created:
            for hook in ('OUTPUT', 'FORWARD'):
                rows = [line.split() for line in command(['sudo', '-n', tool, '-w', '-S', hook]).splitlines()
                        if line.startswith('-A '+hook+' ')]
                require(rows and rows[0] == ['-A', hook, '-j', self.name],
                        'acceptance fence must remain the first effective rule after CNI setup')
        return {'output_and_forward_first_effective_hook': True}

    def reassert_priority(self):
        assert_inner_namespace()
        for tool in self.created:
            for hook in ('OUTPUT', 'FORWARD'):
                rows = [line.split() for line in command(['sudo', '-n', tool, '-w', '-S', hook]).splitlines()
                        if line.startswith('-A '+hook+' ')]
                own = ['-A', hook, '-j', self.name]
                require(rows.count(own) == 1, 'own acceptance hook disappeared or was duplicated')
                if rows[0] != own:
                    command(['sudo', '-n', tool, '-w', '-D', hook, '-j', self.name])
                    command(['sudo', '-n', tool, '-w', '-I', hook, '1', '-j', self.name])
        return self.verify_priority()


def pod_evidence(document, images, architecture, *, required_roles=RUNTIME_ROLES):
    observed = []
    roles = set()
    for pod in document.get('items', []):
        if pod.get('metadata', {}).get('deletionTimestamp'):
            continue
        specs = {container['name']: container for container in pod.get('spec', {}).get('containers', [])}
        for state in pod.get('status', {}).get('containerStatuses', []):
            image = specs.get(state.get('name'), {}).get('image', '')
            role = image.split('@')[0].rsplit('/', 1)[-1].split(':')[0]
            if role not in required_roles:
                continue
            fixed = images.get(role, {})
            references = {fixed.get('image', ''), fixed.get('children', {}).get(architecture, '')}
            names = {reference.split('@')[0].rsplit('/', 1)[-1] for reference in references}
            wanted = {reference.rsplit('@', 1)[-1] for reference in references if '@' in reference}
            wanted.add(fixed.get('configs', {}).get(architecture, ''))
            actual = state.get('imageID', '').rsplit('@', 1)[-1].removeprefix('containerd://').removeprefix('docker-pullable://')
            require(image.split('@')[0].rsplit('/', 1)[-1] in names and state.get('ready') is True
                    and re.fullmatch('sha256:[a-f0-9]{64}', actual) and actual in wanted,
                    'a live platform Pod is not the Ready exact candidate image')
            observed.append({'role': role, 'pod_name': pod['metadata']['name'], 'pod_uid': pod['metadata']['uid'],
                             'image': image, 'imageID': state['imageID'], 'ready': True})
            roles.add(role)
    require(roles == set(required_roles), 'one or more actual candidate platform components are missing')
    return observed


def empty_result(architecture):
    return {'schema_version': 1, 'kind': 'rainbond-disconnected-runtime-evidence', 'architecture': architecture,
            'ready': False, 'test_only': False, 'platform_deployed': False,
            **dict.fromkeys(CHECKS, False), 'missing_checks': list(CHECKS), 'evidence_paths': [], 'packages': []}


def finish_current_scope(result):
    from scenario_composition import CURRENT_CHECKS
    result['missing_checks'] = [name for name in CHECKS if result[name] is not True]
    result['scenario_missing_checks'] = [name for name in CURRENT_CHECKS if result[name] is not True]
    result['scenario_ready'] = (not result['scenario_missing_checks'] and result['platform_deployed'] is True
                                and result.get('network_rules_restored') is True and not result.get('blocked_reason'))
    result['ready'] = not result['missing_checks'] and result['scenario_ready']


def validated_online_cases(value):
    from online_negative_scenarios import REQUIRED_CASES
    require(isinstance(value, dict) and value.get('ready') is True and value.get('online_negative_cases_passed') is True
            and isinstance(value.get('required_cases'), dict) and set(value['required_cases']) == set(REQUIRED_CASES)
            and all(value['required_cases'][name] is True for name in REQUIRED_CASES),
            'both bounded native online negative observations are mandatory')
    return dict(value['required_cases'])


def write_evidence(output, name, value, result):
    path = output/name
    path.write_text(json.dumps(value, sort_keys=True, indent=2)+'\n')
    result['evidence_paths'].append(str(path))


def collect_stage_originals(stage, directory, output, result):
    """Keep exact observed bytes in bounded original JSON carriers, below the ref limit."""
    paths = sorted(Path(directory).rglob('*.json'))
    require(paths, 'stage did not produce original JSON observations')
    records, sequence = [], 0
    def flush():
        nonlocal records, sequence
        if not records:
            return
        write_evidence(output, stage+'-originals-'+str(sequence)+'.json',
                       {'schema_version': 1, 'kind': 'rainbond-runtime-stage-originals', 'stage': stage, 'records': records}, result)
        records = []; sequence += 1
    for path in paths:
        require(not any(part.is_symlink() for part in (path, *path.parents)) and path.is_file()
                and path.stat().st_nlink == 1 and path.stat().st_size <= 512*1024
                and not any(part.lower() in ('private', 'sessions', 'session') for part in path.relative_to(directory).parts)
                and path.name not in ('session.json', 'context.json', 'storage-state.json'), 'private or oversized observation cannot enter public evidence')
        raw = path.read_bytes(); value = json.loads(raw)
        require(isinstance(value, (dict, list)), 'stage JSON observations must be structured data')
        record = {'file': path.relative_to(directory).as_posix(), 'size': len(raw),
                  'sha256': hashlib.sha256(raw).hexdigest(), 'raw_base64': base64.b64encode(raw).decode(), 'json': value}
        if len(json.dumps(records+[record]).encode()) > 3*1024**2:
            flush()
        records.append(record)
    flush()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def http_json(url, authorization=None):
    request = urllib.request.Request(url, headers={'Authorization': authorization} if authorization else {})
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=20) as response:
        require(response.status == 200, 'actual platform HTTP endpoint failed')
        body = response.read(1024**2+1)
        require(len(body) <= 1024**2, 'actual platform HTTP body exceeded its bound')
        return json.loads(body)


def install_platform(folder, config_path, sums_sha256, host_source, architecture):
    # Run the checked candidate's fixed helper, never a driver from the archive.
    command(['sudo', '-n', sys.executable, host_source, 'install', '--folder', folder, '--architecture', architecture,
             '--cluster-config', config_path, '--sums-sha256', sums_sha256], timeout=10800, cwd=folder)
    command(['sudo', '-n', folder/'roi', 'addon', 'sourcebuild', '--config', config_path], timeout=3600, cwd=folder)


@contextmanager
def offline_client(host, kc):
    # Only this newly installed cluster's generated runtime identity is read.
    # It stays in memory and never enters an argument, report or environment file.
    token = kc('-n', 'rbd-system', 'exec', 'deployment/rbd-api', '--', 'printenv', 'TOKEN').strip()
    require(token and len(token) <= 4096 and not any(char in token for char in '\r\n'), 'isolated Region authorization unavailable')
    authorization = 'Bearer '+token
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    process = subprocess.Popen(['sudo', '-n', KUBECTL, '--kubeconfig', KUBECONFIG, '-n', 'rbd-system',
                                'port-forward', 'service/rbd-api', str(port)+':8888', '--address', '127.0.0.1'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic()+30
        while time.monotonic() < deadline:
            require(process.poll() is None, 'isolated Region port-forward failed')
            try:
                http_json('http://127.0.0.1:'+str(port)+'/v2/health', authorization)
                break
            except OSError:
                time.sleep(0.2)
        else:
            raise ValueError('isolated Region port-forward did not become ready')
        yield host.Client('http://127.0.0.1:'+str(port)+'/v2/cluster/offline', authorization)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def verify_preprovisioned_configuration(kc, materials):
    values = json.loads(independent_file(materials['candidate_values'], materials['candidate_values_sha256']).read_bytes())
    claim = values['offlineUpgrade']['existingClaim']
    require(isinstance(claim, str) and re.fullmatch('[a-z0-9][a-z0-9.-]{0,252}', claim), 'explicit pre-provisioned package PVC required')
    pvc = json.loads(kc('-n', 'rbd-system', 'get', 'pvc', claim, '-o', 'json'))
    require(pvc.get('status', {}).get('phase') == 'Bound' and pvc.get('spec', {}).get('volumeName'), 'package PVC is not actually Bound')
    volume = json.loads(kc('get', 'pv', pvc['spec']['volumeName'], '-o', 'json'))
    require(volume.get('spec', {}).get('claimRef', {}).get('uid') == pvc['metadata']['uid'], 'package PV binding differs')
    nodes = json.loads(kc('get', 'nodes', '-o', 'json'))['items']
    require(len(nodes) == 1, 'this disposable ROI fixture requires one native node')
    terms = volume.get('spec', {}).get('nodeAffinity', {}).get('required', {}).get('nodeSelectorTerms', [])
    if terms:
        require(any(all(expression.get('key') == 'kubernetes.io/hostname' and expression.get('operator') == 'In'
                        and nodes[0]['metadata']['name'] in expression.get('values', [])
                        for expression in term.get('matchExpressions', [])) and term.get('matchExpressions') for term in terms),
                'package PVC topology does not match the actual isolated node')
    trust = json.loads(independent_file(materials['public_trust']).read_bytes())
    actual = json.loads(kc('-n', 'rbd-system', 'get', 'configmap', 'rbd-offline-trust', '-o', 'json'))
    require(actual.get('data') == trust, 'pre-provisioned public publisher trust differs')
    return {'package_pvc_uid': pvc['metadata']['uid'], 'package_pv_uid': volume['metadata']['uid'],
            'package_pvc_bound': True, 'topology_verified': True, 'public_trust_matches_protected_input': True}


def prepare_capability_inputs(kc, assets, expected, architecture, bound, private_directory):
    """Create only the reviewed PVC/public trust; leave live MQ values to the host deriver."""
    import acceptance_receipt
    import business_scenarios as business
    import capability_provisioning
    materials = assets['materialized']
    source_ref = assets['original_inputs']['bootstrap_blueprint_ref']
    source = independent_file(materials['bootstrap_blueprint'], source_ref['sha256'])
    require(materials['bootstrap_blueprint_sha256'] == source_ref['sha256']
            and source.stat().st_size == source_ref['size'], 'original static blueprint bytes differ')
    blueprint = acceptance_receipt._json(source.read_bytes())
    trust_ref = assets['original_inputs']['public_trust_ref']
    independent_file(materials['public_trust'], trust_ref['sha256'])
    validator = business.trusted_module('bootstrap_blueprint.py', 'rainbond_runtime_bootstrap_blueprint')
    validator.validate(blueprint, expected, expected['platform_proof'], public_trust_sha256=trust_ref['sha256'])
    require(blueprint['entrypoints_ref']['sha256'] == bound['sha256']
            and blueprint['entrypoints_ref']['file'] == 'entrypoints.json'
            and blueprint['chart_ref']['sha256'] == bound['chart_sha256']
            and blueprint['chart_ref']['file'] == Path(bound['chart']).name,
            'blueprint must consume the original tested public entrypoint and Chart bytes')
    private = Path(private_directory).absolute()
    require(private.is_dir() and not any(value.is_symlink() for value in (private, *private.parents)),
            'independent inner private manifest directory required')
    def apply(resource):
        require(resource.get('metadata', {}).get('namespace') == blueprint['namespace']
                and ((resource.get('kind'), resource['metadata'].get('name')) in
                     (('PersistentVolumeClaim', blueprint['pvc']['name']), ('ConfigMap', blueprint['trust']['config_map']))),
                'only the reviewed package PVC and public trust resource may be created')
        with tempfile.NamedTemporaryFile(mode='w', prefix='capability-input-', suffix='.json', dir=private) as manifest:
            json.dump(resource, manifest); manifest.flush()
            command(['sudo', '-n', KUBECTL, '--kubeconfig', KUBECONFIG, 'create', '--filename', manifest.name,
                     '--output', 'json'], timeout=180)
    prepared = capability_provisioning.provision(blueprint, materials['public_trust'], expected, architecture,
        kc=kc, apply=apply, image_inventory=business.local_image_inventory)
    prepared['bootstrap_blueprint_sha256'] = source_ref['sha256']
    return {'blueprint': blueprint, 'preparation': prepared}


def verify_capability_inputs(kc, inputs, expected):
    import capability_provisioning
    return capability_provisioning.verify_ready(inputs['blueprint'], inputs['preparation'], expected, kc=kc)


def configure_current_capability(bound, assets, private_directory, kc, *, host, expected, architecture,
                                 ownership, environment, output, original_mq):
    """Configure this fresh candidate through the same reviewed retained-MQ two phases."""
    import acceptance_receipt
    import mq_retention
    import retained_live
    require(callable(getattr(host, 'derive_retained_mq_values', None))
            and callable(getattr(host, 'configure_retained_capability', None)), 'reviewed two-phase host implementation required')
    private = Path(private_directory).absolute(); public = Path(output).absolute()
    require(private.is_dir() and public.is_dir() and private != public and public not in private.parents
            and private not in public.parents and not any(path.is_symlink() for value in (private, public) for path in (value, *value.parents)),
            'independent private phase inputs and public evidence root required')
    original = command(['sudo', '-n', 'helm', 'get', 'values', 'rainbond', '--namespace', 'rbd-system',
                        '--kubeconfig', KUBECONFIG, '--all', '--output', 'json'])
    require(isinstance(json.loads(original), dict), 'actual installed Helm values required')
    original_values = json.loads(original)
    require(original_values.get('Cluster', {}).get('installVersion') == expected['version'] == bound['version'],
            'current capability configuration must retain the actually installed candidate version')
    def save(name, raw):
        path = private/name
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as stream: stream.write(raw)
        return path
    original_path = save('current-original-values.json', original.encode())
    inputs = prepare_capability_inputs(kc, assets, expected, architecture, bound, private)
    blueprint = inputs['blueprint']; materials = assets['materialized']
    live = retained_live.capture_retained_live(kc, expected, architecture)
    actual_mq = mq_retention.capture(kc, original_mq['scope']['operation'])
    mq_retention.verify(original_mq, actual_mq)
    fields = ('owner', 'run_id', 'run_attempt', 'container_id', 'network_id', 'internal_network',
              'published_ports', 'actor_container_ids', 'inner_namespaces', 'outer_namespaces')
    binding = {'acceptance_producer': acceptance_receipt.identity(environment), 'actor': ownership['owner'],
               'architecture': architecture, 'cluster_uid': live['cluster_uid'], 'rbd_system_uid': live['rbd_system_uid']}
    current = {'binding': binding, 'ownership': {key: ownership[key] for key in fields}, 'mq_before': actual_mq}
    host_expected = {**expected, **binding, 'public_trust_sha256': assets['original_inputs']['public_trust_ref']['sha256'],
                     'bootstrap_blueprint_sha256': materials['bootstrap_blueprint_sha256'], 'observation_root': str(public)}
    paths = []
    for phase in (1, 2):
        values = host.derive_retained_mq_values(blueprint, original_values, live, phase, scope='current-candidate')
        paths.append(save('current-phase'+str(phase)+'.json', (json.dumps(values, sort_keys=True, allow_nan=False)+'\n').encode()))
    observe = retained_live.make_retained_observer(kc, expected, architecture, 'current-candidate', live, actual_mq)
    def reader(reference):
        path = independent_file(reference['path'], reference['sha256'])
        require(public in path.parents and path.stat().st_size == reference['size'] and path.stat().st_size <= 4*1024**2,
                'original observation must remain under this public evidence root')
        return path.read_bytes()
    def runner(argv, **kwargs):
        require(argv and argv[0] in ('helm', 'kubectl'), 'only reviewed host Helm and Kubernetes commands are allowed')
        if argv[0] == 'helm':
            require(len(argv) > 1 and argv[1] in ('template', 'upgrade') and '--install' not in argv,
                    'capability configuration must use actual native upgrade semantics')
            if argv[1] == 'template': require('--is-upgrade' in argv, 'upgrade rendering is mandatory')
        require('env' not in kwargs, 'host command cannot inherit or replace outer authentication')
        env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR') if key in os.environ}
        return subprocess.run(['sudo', '-n', KUBECTL if argv[0] == 'kubectl' else 'helm', *map(str, argv[1:])], env=env, **kwargs)
    configured = host.configure_retained_capability(bound['chart'], bound['chart_sha256'], original_path, file_sha(original_path),
        blueprint=blueprint, blueprint_sha256=materials['bootstrap_blueprint_sha256'],
        phase1_values=paths[0], phase1_values_sha256=file_sha(paths[0]),
        phase2_values=paths[1], phase2_values_sha256=file_sha(paths[1]), kubeconfig=KUBECONFIG,
        expected=host_expected, observation_reader=reader, observe=observe, runner=runner,
        scope='current-candidate', journey=None, current=current)
    require(isinstance(configured, dict) and configured.get('configured') is True and configured.get('scope') == 'current-candidate'
            and configured.get('upgrade_passed') is False and configured.get('rollback_passed') is False,
            'reviewed two-phase configuration did not complete for this current instance')
    mq_retention.verify(original_mq, mq_retention.capture(kc, original_mq['scope']['operation']))
    ready = verify_capability_inputs(kc, inputs, expected)
    require(ready.get('ready_for_package_api') is True, 'actual bound package volume and candidate API consumer required')
    return {**configured, 'input_preparation': inputs['preparation'], 'input_readiness': ready,
            'transport': 'same-version-two-phase-capability-configuration', 'first_upgrade_passed': False,
            'signed_upgrade_passed': False, 'upgrade_passed': False, 'rollback_passed': False,
            'entrypoints_sha256': bound['sha256'], 'chart_sha256': bound['chart_sha256'],
            'target_feed_consumed': bound['targets'], 'original_values_sha256': file_sha(original_path)}


def run(folder, architecture, expected, output, *, environment=None, assets=None, entrypoints=None, business_context=None, ownership=None):
    env = os.environ if environment is None else environment
    identity = host_identity(env, architecture)
    folder, output = safe_locations(folder, output, env.get('RUNNER_TEMP', ''))
    output.mkdir(mode=0o700)
    result = empty_result(architecture)
    result.update(scenario='current-candidate', scenario_ready=False,
                  formal_checks_supplied_by_separate_scenario=['upgrade_passed', 'rollback_passed'])
    result['network_rules_restored'] = False
    result.update({key: expected[key] for key in ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
                                                'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256') if key in expected})
    stage = 'acceptance_assets'
    try:
        materials = validated_assets(assets, folder, expected)
        stage = 'owned-scenario-preflight'
        require(expected.get('execution_scenario') == 'current-candidate', 'explicit current-candidate execution required')
        import acceptance_receipt
        import isolated_container
        isolated_container.validate_ownership(ownership, env, isolated_container.namespaces(), socket.gethostname())
        result.update(producer=acceptance_receipt.identity(env), container_id=ownership['container_id'])
        require(isinstance(business_context, dict) and business_context.get('architecture') == architecture
                and business_context.get('preparation', {}).get('candidate_sha') == expected['source_commits']['rainbond']
                and Path(business_context.get('output', '')).absolute() == output/'business',
                'outer-prepared pinned business context required before platform mutation')
        stage = 'candidate_entrypoints'
        bound = bound_entrypoints(entrypoints, expected)
        stage = 'native_host_preflight'
        require(not os.environ.get('KUBECONFIG'), 'developer kubeconfig must not enter native installation')
        actual_sha = command(['git', '-C', ROOT, 'rev-parse', 'HEAD']).strip()
        require(actual_sha == expected['source_commits']['rainbond'], 'runtime code differs from exact candidate Core source')
        host, host_source = trusted_host_helper(expected)
        write_evidence(output, 'trusted-host-source.json', {'source_commit': actual_sha, 'host_path_sha256': file_sha(host_source),
            'entrypoints_sha256': bound['sha256'], 'public_install_script_executed': False}, result)
        resources = {'cpu': os.cpu_count() or 0,
                     'memory_bytes': int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:')))*1024,
                     'disk_free_bytes': shutil.disk_usage(output).free}
        write_evidence(output, 'resources.json', resources, result)
        require(resources['cpu'] >= 4 and resources['memory_bytes'] >= 12*1024**3 and resources['disk_free_bytes'] >= 35*1024**3,
                'native host requires 4 CPU, 12 GiB RAM and 35 GiB free; no cache cleanup is performed')
        require(all(not Path(path).exists() for path in ('/etc/rancher/rke2', '/etc/rancher/k3s', '/var/lib/rancher/rke2', '/var/lib/rancher/k3s', '/grdata')),
                'pre-existing platform or build cache rejected')
        command(['sudo', '-n', 'true'])
        require(command(['systemctl', 'show', '--property=SystemState', '--value']).strip() in ('running', 'degraded'), 'native systemd host required')
        stage = 'complete_package_verification'
        record = package_metadata(folder, architecture, expected)
        command([folder/'verify-cnb', '--bundle', folder], timeout=18000, cwd=folder)
        result['packages'] = [{'name': row['name'], 'size': row['bytes'], 'sha256': row['sha256']}
                              for row in record['assets'] if row['name'].startswith('offline-packages/')]
        result['cold_cache'] = True
        write_evidence(output, 'cold-cache.json', {'preexisting_platform_and_build_cache': False, 'platform_processes_started': False,
                                                'native_architecture': architecture, 'package_sha256': file_sha(folder/'test-bundle.json')}, result)
        node_ip = container_node_ip(env)
        import yaml
        config = yaml.safe_load((folder/'cluster.yaml.example').read_text())
        require(isinstance(config, dict) and config.get('rainbond', {}).get('version') == expected['version'], 'original ROI selection does not match candidate version')
        config['hosts'] = [{'name': 'acceptance-node', 'address': node_ip, 'internalAddress': node_ip,
                            'user': 'root', 'password': secrets.token_hex(32), 'arch': architecture, 'bootstrap': True}]
        config['roleGroups'] = {role: ['acceptance-node'] for role in ('etcd', 'master', 'worker', 'rbd-gateway', 'rbd-chaos')}
        require(config.get('installMode', {}).get('offlinePkgDir') == './offline-packages', 'fixed original offline package path required')
        with tempfile.TemporaryDirectory(prefix=identity+'-', dir=env['RUNNER_TEMP']) as secret_directory:
            config_path = Path(secret_directory)/'cluster.yaml'
            config_path.write_text(json.dumps(config))
            config_path.chmod(0o600)
            stage = 'disconnected_installation'
            with NetworkFence(identity, node_ip) as fence:
                write_evidence(output, 'network-before.json', fence.verify(), result)
                # Direct original installer commands; a package never supplies an executable driver.
                install_platform(folder, config_path, materials['current_sums_sha256'], host_source, architecture)
                def kc(*values):
                    return command(['sudo', '-n', KUBECTL, '--kubeconfig', KUBECONFIG, *values], timeout=960)
                for role in ('rbd-api', 'rbd-app-ui', 'rbd-worker', 'rbd-mq', 'rbd-chaos'):
                    kind = 'daemonset' if role == 'rbd-chaos' else 'deployment'
                    kc('-n', 'rbd-system', 'rollout', 'status', kind+'/'+role, '--timeout=900s')
                pods = pod_evidence(json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-o', 'json')), record['platform_images'], architecture)
                console = http_json('http://'+node_ip+':7070/console/config/info')
                require(console.get('data', {}).get('bean', {}).get('version', {}).get('value', '').startswith(expected['version']), 'candidate Console version did not serve over HTTP')
                service = json.loads(kc('-n', 'rbd-system', 'get', 'service', 'rbd-api', '-o', 'json'))
                port = next(port['port'] for port in service['spec']['ports'] if port['port'] == 8888)
                authorization = kc('-n', 'rbd-system', 'exec', 'deployment/rbd-api', '--', 'printenv', 'TOKEN').strip()
                require(authorization and '\n' not in authorization and '\r' not in authorization, 'isolated API identity unavailable')
                health = http_json('http://'+service['spec']['clusterIP']+':'+str(port)+'/v2/health', 'Bearer '+authorization)
                require(health.get('data', {}).get('bean', {}).get('status') == 'health', 'actual API health response did not match its public endpoint')
                write_evidence(output, 'installed-platform.json', {'architecture': architecture, 'platform_deployed': True,
                    'version': expected['version'], 'pods': pods, 'console_http_status': 200, 'api_http_status': 200}, result)
                result['platform_deployed'] = result['roi_install_passed'] = result['install_passed'] = True
                cluster_uid = json.loads(kc('get', 'namespace', 'kube-system', '-o', 'json'))['metadata']['uid']
                rbd_uid = json.loads(kc('get', 'namespace', 'rbd-system', '-o', 'json'))['metadata']['uid']
                require(isinstance(cluster_uid, str) and cluster_uid and isinstance(rbd_uid, str) and rbd_uid
                        and cluster_uid != rbd_uid, 'actual cluster and Rainbond namespace identities required')
                result.update(cluster_uid=cluster_uid, rbd_system_uid=rbd_uid)
                # This CHECK covers this child's actual disconnected ROI install.
                # The producer independently proves the public install.sh/-k3s
                # entry. Neither execution substitutes for the other.
                result['public_install_entrypoint_executed'] = False
                import mq_retention
                mq_scope = 'disconnected-four-role-journey'
                original_mq = mq_retention.capture(kc, mq_scope)
                write_evidence(output, 'mq-original-process.json', original_mq, result)
                def preserve_mq(point):
                    after = mq_retention.capture(kc, mq_scope)
                    proof = mq_retention.verify(original_mq, after)
                    write_evidence(output, 'mq-retained-'+point+'.json', {'point': point, 'before': original_mq,
                        'after': after, 'proof': proof, 'scope': 'fresh-install ordinary four-component operations'}, result)
                    return proof
                stage = 'preprovisioned_capability_configuration'
                configured = configure_current_capability(bound, assets, secret_directory, kc, host=host,
                    expected=expected, architecture=architecture, ownership=ownership, environment=env,
                    output=output, original_mq=original_mq)
                write_evidence(output, 'capability-configuration.json', configured, result)
                preserve_mq('capability-configured')
                stage = 'actual_online_negative_cases'
                import online_negative_scenarios
                with offline_client(host, kc) as client:
                    online = online_negative_scenarios.run({'client': client, 'kc': kc, 'expected': expected,
                        'architecture': architecture, 'assets': assets, 'ownership': ownership, 'environment': env,
                        'cluster_uid': result['cluster_uid'], 'rbd_system_uid': result['rbd_system_uid'],
                        'output': output/'online-negative'})
                collect_stage_originals('online-negative', output/'online-negative', output, result)
                result['online_negative_required_cases'] = validated_online_cases(online)
                result['online_negative_cases_passed'] = True
                preserve_mq('online-negative-complete')
                import business_scenarios as business
                import freeze_scenarios
                import recovery_scenarios
                import network_probe
                initial_buildkit = business.resolve_buildkit_configuration(KUBECONFIG, architecture, expected['source_commits']['rainbond'])
                write_evidence(output, 'original-global-buildkit.json', initial_buildkit, result)
                def preserve_buildkit(point):
                    current = business.resolve_buildkit_configuration(KUBECONFIG, architecture, expected['source_commits']['rainbond'])
                    freeze_scenarios.require_same_buildkit(current, initial_buildkit)
                    write_evidence(output, 'global-buildkit-'+point+'.json', {'point': point, 'effective_configuration': current,
                        'preserved_from_before_first_import': True, 'cnb_activation_controls_buildkit': False}, result)
                    preserve_mq(point)
                stage = 'signed_environment_receiver_operations'
                with offline_client(host, kc) as client:
                    environments = exercise_environment_imports(host, client, kc, materials, output, result, buildkit_observer=preserve_buildkit)
                    require(host.activate(client, environments[0]['id']).get('status') == 'succeeded', 'candidate environment A did not reactivate for full language coverage')
                    preserve_buildkit('candidate-a-reactivated')
                    candidate = snapshot_state(client, kc)
                    require(candidate['id'] == environments[0]['id'], 'candidate business environment differs')
                stage = 'runtime_restart_identity'
                restart_and_observe(host, lambda: offline_client(host, kc), kc, materials, output, result)
                preserve_buildkit('candidate-a-restarted')
                stage = 'actual_disconnected_business_builds'
                fence.reassert_priority()
                built = business.run_business(business_context, console_url='http://'+node_ip+':7070',
                    node_ip=node_ip, kubeconfig=KUBECONFIG, runtime_snapshot=candidate['snapshot'], environment=env)
                collect_stage_originals('business', Path(business_context['output']), output, result)
                require(business.validate_result(built, architecture), 'actual business builds did not complete')
                result['source_build_push_pull_http_passed'] = True
                preserve_mq('business-complete')
                stage = 'actual_workload_network_isolation'
                write_evidence(output, 'network-cni-priority.json', fence.reassert_priority(), result)
                write_evidence(output, 'network-actual-pod.json', network_probe.run(kc, built.get('network_probe')), result)
                fence.verify_priority()
                result['network_isolated'] = True
                context = {'business_context': business_context, 'host': host, 'kc': kc,
                    'client_factory': lambda: offline_client(host, kc), 'materials': materials,
                    'expected': expected, 'architecture': architecture, 'environment': env,
                    'console_url': 'http://'+node_ip+':7070', 'node_ip': node_ip, 'kubeconfig': KUBECONFIG,
                    'buildkit_baseline': initial_buildkit, 'assets': assets}
                if assets.get('negative_inputs') is not None:
                    context['negative_assets'] = assets['negative_inputs']
                stage = 'actual_frozen_request_execution'
                frozen = freeze_scenarios.run_freeze({**context, 'output': output/'freeze'})
                collect_stage_originals('freeze', output/'freeze', output, result)
                require(frozen.get('complete') is True and frozen.get('frozen_requests_preserved') is True
                        and frozen.get('environment_switch_verified') is True, 'actual original frozen requests did not complete')
                result['frozen_requests_preserved'] = result['environment_switch_verified'] = True
                preserve_mq('freeze-complete')
                stage = 'actual_failure_recovery'
                (output/'recovery').mkdir(mode=0o700)
                recovered = recovery_scenarios.run({**context, 'output': output/'recovery'})
                collect_stage_originals('recovery', output/'recovery', output, result)
                result['negative_cases_passed'] = (recovered.get('negative_cases_passed') is True
                                                   and result.get('online_negative_cases_passed') is True)
                result['rollback_passed'] = recovered.get('rollback_passed') is True
                result['retained_components'] = {'rbd-mq': preserve_mq('recovery-complete')}
                result['updated_components'] = bound['targets']
                write_evidence(output, 'platform-after-environment-restarts.json', {'pods': pod_evidence(
                    json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-o', 'json')), record['platform_images'], architecture)}, result)
                fence.reassert_priority()
                write_evidence(output, 'network-actual-pod-after.json', network_probe.run(kc, built.get('network_probe')), result)
                fence.verify_priority()
                write_evidence(output, 'network-after.json', fence.verify(), result)
            result['network_rules_restored'] = True
        # The official612 migration and original-state restore run on a second
        # pristine instance; only the outer composer may join measured scopes.
        from scenario_composition import CURRENT_CHECKS
        pending = [name for name in CURRENT_CHECKS if result[name] is not True]
        if pending:
            result['blocked_reason'] = 'required_checks_not_measured_or_supported: '+','.join(pending)
    except Exception:
        # Never expose parser/installer exceptions which can contain configuration.
        # This changes only failed evidence; no exception path can become ready.
        result['blocked_reason'] = stage+'_failed'
    finally:
        finish_current_scope(result)
        write_evidence(output, 'runtime-result.json', {key: value for key, value in result.items() if key != 'evidence_paths'}, result)
    return result

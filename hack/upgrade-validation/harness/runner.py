#!/usr/bin/env python3
"""Disposable hosted-runner shell around the original standalone smoke path."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request

BASE = 'docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433'
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'evidence'


def command(args, timeout=180):
    result = subprocess.run([str(x) for x in args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('isolated command failed: ' + str(args[0]))
    return result.stdout.strip()


def save(name, value):
    OUT.mkdir(exist_ok=True)
    (OUT / name).write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def require(value, message):
    if not value:
        raise ValueError(message)


def upgrade_gate():
    path = str(ROOT.parent / 'release')
    if path not in sys.path:
        sys.path.insert(0, path)
    import upgrade_release_gate
    return upgrade_release_gate


def updated_images(value):
    require(isinstance(value, dict) and set(value) == set(upgrade_gate().UPGRADE_ROLES),
            'exactly four updated targets required; the existing MQ is retained')
    require(all(isinstance(image, str) and re.fullmatch(
        r'[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}', image)
        for image in value.values()), 'all updated targets require their original tag and digest')
    return value


def configuration_sha(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def controlled_by(value, kind, owners):
    references = value.get('metadata', {}).get('ownerReferences', [])
    require(isinstance(references, list), 'original controller references required')
    controllers = [row for row in references if isinstance(row, dict) and row.get('controller') is True]
    require(len(controllers) <= 1, 'ambiguous original resource ownership')
    return bool(controllers and controllers[0].get('kind') == kind and controllers[0].get('uid') in owners)


def capture_mq(kc):
    """GET actual owned MQ resources; publish hashes rather than private spec/env."""
    def read(resource, name=None):
        arguments = ('get', resource, *((name,) if name else ()), '-o', 'json')
        raw = kc(*arguments) if resource == 'namespace' else kc('-n', 'rbd-system', *arguments)
        require(isinstance(raw, (bytes, str)) and 0 < len(raw) <= 8 * 1024**2,
                'bounded original Kubernetes metadata required')
        value = json.loads(raw)
        require(isinstance(value, dict), 'original Kubernetes object required')
        return value
    namespace = read('namespace', 'rbd-system')
    component = read('rbdcomponent', 'rbd-mq')
    deployment = read('deployment', 'rbd-mq')
    ns_meta = namespace.get('metadata', {}); cr_meta = component.get('metadata', {})
    deploy_meta = deployment.get('metadata', {})
    require(ns_meta.get('name') == 'rbd-system' and cr_meta.get('name') == deploy_meta.get('name') == 'rbd-mq'
            and not cr_meta.get('deletionTimestamp') and not deploy_meta.get('deletionTimestamp'),
            'the original MQ resources must exist in the original namespace')
    spec = component.get('spec'); template = deployment.get('spec', {}).get('template')
    require(isinstance(spec, dict) and spec and isinstance(spec.get('image'), str)
            and isinstance(template, dict) and template, 'actual MQ image, spec and workload template required')
    replicasets = read('replicasets').get('items'); candidates = read('pods').get('items')
    require(isinstance(replicasets, list) and isinstance(candidates, list), 'actual controller and Pod lists required')
    owners = {row.get('metadata', {}).get('uid') for row in replicasets
              if controlled_by(row, 'Deployment', {deploy_meta.get('uid')})}
    require(owners and None not in owners, 'actual MQ ReplicaSet ownership required')
    pods = []
    for pod in candidates:
        if pod.get('metadata', {}).get('deletionTimestamp') or not controlled_by(pod, 'ReplicaSet', owners):
            continue
        metadata = pod.get('metadata', {}); status = pod.get('status', {})
        require(status.get('phase') == 'Running' and any(
            row.get('type') == 'Ready' and row.get('status') == 'True' for row in status.get('conditions', [])),
            'actual retained MQ Pod must be Running and Ready')
        containers = pod.get('spec', {}).get('containers')
        require(isinstance(containers, list) and containers and all(isinstance(row, dict) for row in containers),
                'actual named MQ containers required')
        require(len({row.get('name') for row in containers}) == len(containers), 'duplicate container names rejected')
        primary = [row for row in containers if row.get('name') == 'rbd-mq']
        if not primary:
            primary = [row for row in containers if row.get('image') == spec['image']]
        require(len(primary) == 1 and primary[0].get('image') == spec['image'], 'one actual primary MQ image required')
        states = status.get('containerStatuses')
        require(isinstance(states, list), 'actual MQ container lifecycle required')
        matching = [row for row in states if row.get('name') == primary[0].get('name')]
        require(len(matching) == 1, 'one actual primary MQ container status required')
        actual = matching[0]; state = actual.get('state')
        require(isinstance(state, dict) and isinstance(state.get('running'), dict)
                and not state.get('waiting') and not state.get('terminated'), 'the original MQ process must be running')
        pods.append({'uid': metadata.get('uid'), 'name': metadata.get('name'),
            'node_name': pod.get('spec', {}).get('nodeName'), 'container': {
                'name': primary[0]['name'], 'container_id': actual.get('containerID'), 'image_id': actual.get('imageID'),
                'running_started_at': state['running'].get('startedAt'),
                'restart_count': actual.get('restartCount'), 'ready': actual.get('ready')}})
    snapshot = {'schema_version': 1, 'kind': 'rainbond-mq-retention-snapshot',
        'scope': {'operation': 'online-upgrade', 'updated_components': sorted(upgrade_gate().UPGRADE_ROLES),
                  'retained_component': 'rbd-mq', 'policy': 'retain-original-process'},
        'namespace': {'name': ns_meta.get('name'), 'uid': ns_meta.get('uid')},
        'component': {'name': cr_meta.get('name'), 'uid': cr_meta.get('uid'), 'generation': cr_meta.get('generation'),
                      'image': spec['image'], 'spec_sha256': configuration_sha(spec)},
        'deployment': {'name': deploy_meta.get('name'), 'uid': deploy_meta.get('uid'),
                       'generation': deploy_meta.get('generation'), 'template_sha256': configuration_sha(template)},
        'pods': sorted(pods, key=lambda pod: str(pod['uid']))}
    verify_mq_retention(snapshot, snapshot)
    return snapshot


def verify_mq_retention(before, after):
    retained = {'rbd-mq': {'before': before, 'after': after}}
    upgrade_gate().validate_retained_mq(retained)
    return retained


def read_snapshot(path):
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 4 * 1024**2,
            'original local MQ evidence required')
    return json.loads(path.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['start', 'verify-images', 'capture-mq-before', 'verify-mq-retention', 'diagnose', 'cleanup'])
    args = parser.parse_args()
    if os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.environ.get('GITHUB_REPOSITORY') != 'goodrain/rainbond':
        raise SystemExit('only the disposable official hosted job in the public Go repository is allowed')
    run = os.environ.get('GITHUB_RUN_ID', '') + '-' + os.environ.get('GITHUB_RUN_ATTEMPT', '')
    if not re.fullmatch('[1-9][0-9]*-[1-9][0-9]*', run):
        raise SystemExit('actual Actions run and attempt required')
    name = 'cnb-upgrade-' + run
    os.environ.pop('KUBECONFIG', None)
    def kc(*values):
        return command(['docker', 'exec', name, '/bin/k3s', 'kubectl', *values], timeout=960)
    if args.phase == 'cleanup':
        subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    if args.phase == 'diagnose':
        # Exclude pod env, Secret objects, DB dumps, auth storage and raw Console logs.
        try:
            pods = json.loads(kc('get', 'pods', '-A', '-o', 'json'))['items']
            save('pod-status.json', [{'namespace': p['metadata']['namespace'], 'name': p['metadata']['name'],
                  'phase': p['status'].get('phase'), 'containers': [
                      {'name': s['name'], 'ready': s.get('ready'), 'restarts': s.get('restartCount'),
                       'states': {kind: {key: value for key, value in detail.items() if key in ('reason', 'exitCode', 'signal')}
                                  for kind, detail in s.get('state', {}).items()}}
                      for s in p['status'].get('containerStatuses', [])]} for p in pods])
        except Exception:
            save('diagnostics-unavailable.json', {'container': name, 'error': 'cluster status unavailable'})
        return
    if args.phase in ('capture-mq-before', 'verify-mq-retention'):
        baseline = read_snapshot(OUT / 'baseline-install.json')
        require(baseline.get('standalone') == BASE and baseline.get('architecture') in ('amd64', 'arm64'),
                'the original official baseline identity is required')
        before_path = OUT / 'mq-before.json'
        if args.phase == 'capture-mq-before':
            require(not before_path.exists() and not before_path.is_symlink(), 'refusing pre-existing MQ evidence')
            before = capture_mq(kc)
            require(before['namespace']['uid'] == baseline.get('rbd_system_uid'), 'original baseline namespace differs')
            save('mq-before.json', before)
        else:
            require(not (OUT / 'mq-after.json').exists() and not (OUT / 'retained-components.json').exists(),
                    'refusing pre-existing final MQ evidence')
            before = read_snapshot(before_path)
            require(before.get('namespace', {}).get('uid') == baseline.get('rbd_system_uid'), 'original baseline namespace differs')
            after = capture_mq(kc)
            save('mq-after.json', after)
            save('retained-components.json', verify_mq_retention(before, after))
        return
    if args.phase == 'verify-images':
        images = updated_images(json.loads(os.environ['CANDIDATE_IMAGES']))
        architecture = json.loads((OUT / 'baseline-install.json').read_text())['architecture']
        observed = {}
        for role, expected in images.items():
            index = json.loads(command(['docker', 'buildx', 'imagetools', 'inspect', expected, '--raw']))
            native = expected.rsplit('@', 1)[1]
            if 'manifests' in index:
                matches = [m['digest'] for m in index['manifests'] if m.get('platform', {}).get('os') == 'linux'
                           and m.get('platform', {}).get('architecture') == architecture]
                if len(matches) != 1:
                    raise RuntimeError('candidate native manifest missing or ambiguous: ' + role)
                native = matches[0]
                child = expected.rsplit('@', 1)[0] + '@' + native
                index = json.loads(command(['docker', 'buildx', 'imagetools', 'inspect', child, '--raw']))
            accepted = {native, expected.rsplit('@', 1)[1], index['config']['digest']}
            cr = json.loads(kc('-n', 'rbd-system', 'get', 'rbdcomponent', role, '-o', 'json'))
            if cr['spec']['image'] != expected:
                raise RuntimeError('upgrade CR image differs: ' + role)
            kind = 'ds' if role == 'rbd-chaos' else 'deploy'
            workload = json.loads(kc('-n', 'rbd-system', 'get', kind, role, '-o', 'json'))
            containers = workload['spec']['template']['spec']['containers']
            if not any(c['image'] == expected for c in containers):
                raise RuntimeError('upgrade workload image differs: ' + role)
            kc('-n', 'rbd-system', 'rollout', 'status', kind + '/' + role, '--timeout=900s')
            labels = workload['spec']['selector']['matchLabels']
            selector = ','.join(k + '=' + v for k, v in sorted(labels.items()))
            pods = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-l', selector, '-o', 'json'))['items']
            actual = []
            for p in pods:
                if p['metadata'].get('deletionTimestamp'):
                    continue
                for c in p['status'].get('containerStatuses', []):
                    if c['name'] in [x['name'] for x in containers if x['image'] == expected]:
                        actual_digest = c.get('imageID', '').rsplit('@', 1)[-1].removeprefix('containerd://')
                        if not c.get('ready') or actual_digest not in accepted:
                            raise RuntimeError('candidate pod not ready or imageID missing: ' + role)
                        actual.append({'uid': p['metadata']['uid'], 'imageID': c['imageID'], 'image': expected})
            if not actual:
                raise RuntimeError('no actual candidate pods: ' + role)
            observed[role] = {'cr_uid': cr['metadata']['uid'], 'native_digest': native, 'pods': actual}
        save('candidate-pods.json', observed)
        return
    if platform.system() != 'Linux':
        raise SystemExit('native Linux runner required')
    if OUT.exists() and any(OUT.iterdir()):
        raise SystemExit('refusing pre-existing acceptance evidence')
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    if arch is None:
        raise SystemExit('only native amd64/arm64 are supported')
    cpu = os.cpu_count() or 0
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:'))) * 1024
    free = shutil.disk_usage(ROOT).free
    save('resources.json', {'cpu': cpu, 'memory_bytes': memory, 'disk_free_bytes': free, 'architecture': arch})
    if cpu < 4 or memory < 12 * 1024**3 or free < 35 * 1024**3:
        raise SystemExit('blocked_resources: require public standard 4CPU/16GB and at least 35GiB free after the existing hosted SDK cleanup')
    volume = Path(os.environ['RUNNER_TEMP']) / name
    volume.mkdir(exist_ok=False)
    if subprocess.run(['docker', 'inspect', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        raise SystemExit('refusing an existing container')
    command(['docker', 'pull', '--platform', 'linux/' + arch, BASE], timeout=900)
    command(['docker', 'run', '--privileged', '-d', '--platform', 'linux/' + arch, '--name', name,
             '-p', '127.0.0.1:7070:7070', '-v', str(volume) + ':/opt/rainbond',
             '-e', 'EIP=' + command(['hostname', '-I']).split()[0],
             '-e', 'REGION_WS_PROXY_TARGET=ws://127.0.0.1:6060', '-e', 'UUID=upgrade-' + run, BASE])
    for _ in range(180):
        try:
            with urllib.request.urlopen('http://127.0.0.1:7070/console/config/info', timeout=10) as response:
                version = json.load(response)['data']['bean']['version']['value']
            if not version.startswith('v6.12.0-release'):
                raise RuntimeError('baseline Console version differs')
            break
        except (OSError, KeyError):
            time.sleep(10)
    else:
        raise SystemExit('baseline installation did not become ready within 30 minutes')
    for role in ('rbd-api', 'rbd-app-ui', 'rbd-worker', 'rbd-mq', 'rbd-chaos'):
        kind = 'ds' if role == 'rbd-chaos' else 'deploy'
        kc('-n', 'rbd-system', 'rollout', 'status', kind + '/' + role, '--timeout=900s')
    chart = subprocess.run(['docker', 'exec', name, 'cat', '/tmp/rainbond-cluster.tgz'], capture_output=True, check=True).stdout
    namespace = json.loads(kc('get', 'ns', 'rbd-system', '-o', 'json'))
    baseline = {'version': version, 'standalone': BASE, 'architecture': arch, 'data_volume': str(volume),
                'rbd_system_uid': namespace['metadata']['uid'], 'embedded_chart_sha256': hashlib.sha256(chart).hexdigest()}
    # Baseline image names are observed from the real cluster, not inferred from tags.
    rows = json.loads(kc('-n', 'rbd-system', 'get', 'pods', '-o', 'json'))['items']
    baseline['pods'] = [{'name': p['metadata']['name'], 'uid': p['metadata']['uid'],
                         'images': [c['image'] for c in p['spec']['containers']],
                         'imageIDs': [c.get('imageID') for c in p['status'].get('containerStatuses', [])]} for p in rows]
    save('baseline-install.json', baseline)
    (ROOT / 'sources').mkdir(exist_ok=False)
    server = subprocess.Popen(['python3', str(Path(__file__).with_name('git_fixture_server.py')), '--port', '9080', '--bind', '0.0.0.0', '--root', str(ROOT / 'sources')],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    save('source-server.json', {'pid': server.pid, 'port': 9080})


if __name__ == '__main__':
    main()

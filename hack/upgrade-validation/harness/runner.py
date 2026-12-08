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
import time
import urllib.request

BASE = 'docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433'
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'evidence'
PRE_INSTALL_EVIDENCE = {'private-e2e-access.json'}


def command(args, timeout=180):
    result = subprocess.run([str(x) for x in args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('isolated command failed: ' + str(args[0]))
    return result.stdout.strip()


def save(name, value):
    OUT.mkdir(exist_ok=True)
    (OUT / name).write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['start', 'verify-images', 'diagnose', 'cleanup'])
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
        # Region build/check failures are only visible in these logs. Keep
        # warning and error lines only, with credential-looking values masked.
        secret = re.compile(r'(?i)(password|passwd|secret|token|authorization|auth)([=: ]+)\S+')
        for workload in ('ds/rbd-chaos', 'deploy/rbd-worker', 'deploy/rbd-api'):
            try:
                lines = [secret.sub(r'\1\2<omitted>', line)[:400] for line in
                         kc('-n', 'rbd-system', 'logs', workload, '--tail=3000').splitlines()
                         if re.search(r'\b(ERROR|WARN|WARNING|error|failed)\b', line)]
                save('logs-' + workload.split('/')[1] + '.json', lines[-200:])
            except Exception:
                save('logs-' + workload.split('/')[1] + '.json', ['logs unavailable'])
        return
    if args.phase == 'verify-images':
        images = json.loads(os.environ['CANDIDATE_IMAGES'])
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
    # The workflow records private E2E access before installation; anything else
    # in the evidence directory belongs to an earlier attempt.
    if OUT.exists() and any(p.name not in PRE_INSTALL_EVIDENCE for p in OUT.iterdir()):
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

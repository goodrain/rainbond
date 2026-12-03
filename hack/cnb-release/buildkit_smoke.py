#!/usr/bin/env python3
"""Exercise the selected BuildKit with native worker commands and a real Pod."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import uuid

import buildkit_pod_smoke
import buildkit_proof


PROBE = '''package main
import("encoding/json";"fmt";"os";"runtime";"time")
func main(){
 if len(os.Args)!=2{panic("one operation required")}
 switch os.Args[1]{
 case "build":
  time.Sleep(5*time.Second)
  data,err:=json.Marshal(map[string]string{"architecture":runtime.GOARCH,"value":os.Getenv("VALUE")});if err!=nil{panic(err)}
  if err=os.WriteFile("/evidence.json",data,0644);err!=nil{panic(err)}
 case "check":
  data,err:=os.ReadFile("/evidence.json");if err!=nil{panic(err)};fmt.Println(string(data))
 default:panic("unknown operation")
 }
}
'''
DOCKERFILE = '''FROM scratch
ARG VALUE
COPY probe /probe
RUN ["/probe", "build"]
ENTRYPOINT ["/probe"]
CMD ["check"]
'''


def checked(command, *, env=None, cwd=None, timeout=900):
    result = subprocess.run([str(value) for value in command], env=env, cwd=cwd,
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Test inputs, registry and Docker auth are private public-data fixtures.
        # Never report process environments or read authentication file contents.
        raise RuntimeError(Path(str(command[0])).name + ' failed (exit ' + str(result.returncode)
                           + '): ' + result.stderr[-8000:])
    return result.stdout


def native_architecture():
    machine = platform.machine().lower()
    if platform.system() != 'Linux' or machine not in ('x86_64', 'aarch64', 'arm64'):
        raise ValueError('BuildKit engine acceptance requires a native Linux amd64/arm64 runner')
    return 'amd64' if machine == 'x86_64' else 'arm64'


def worker_command(repo):
    with tempfile.TemporaryDirectory(prefix='cnb-buildkit-command-') as directory:
        main = Path(directory) / 'main.go'
        main.write_text('package main\nimport("encoding/json";"os";"github.com/goodrain/rainbond/builder/buildkit")\n'
                        'func main(){if err:=json.NewEncoder(os.Stdout).Encode(buildkit.DaemonlessCommand());err!=nil{panic(err)}}\n')
        environment = dict(os.environ, CGO_ENABLED='0', GOTOOLCHAIN='local', GOWORK='off')
        command = json.loads(checked(['go', 'run', main], env=environment, cwd=repo))
    if not isinstance(command, list) or len(command) != 4 or command[:2] != ['/bin/sh', '-ec']:
        raise ValueError('worker command does not expose the expected POSIX daemonless interface')
    return command


def _rootfs_file(image, architecture, name, destination, environment):
    archive = destination / 'image-rootfs.tar'
    checked(['crane', 'export', '--platform', 'linux/' + architecture, image, archive], env=environment)
    try:
        with tarfile.open(archive, mode='r|*') as stream:
            for member in stream:
                if member.name.removeprefix('./').lstrip('/') == name:
                    if not member.isreg() or member.size > 4096:
                        raise ValueError('engine image evidence is not a bounded regular file')
                    return stream.extractfile(member).read()
        raise ValueError('engine output image is missing ' + name)
    finally:
        archive.unlink(missing_ok=True)


def _image_evidence(image, architecture, expected, destination, environment):
    config = json.loads(checked(['crane', 'config', '--platform', 'linux/' + architecture, image], env=environment))
    if config.get('os') != 'linux' or config.get('architecture') != architecture:
        raise ValueError('engine output image does not match its native architecture')
    actual = json.loads(_rootfs_file(image, architecture, 'evidence.json', destination, environment))
    if actual != expected:
        raise ValueError('native RUN evidence differs from the expected architecture/build argument')
    output = json.loads(checked(['docker', 'run', '--rm', '--network', 'none', image], env=environment))
    if output != expected:
        raise ValueError('pushed image did not execute its native public fixture')


def _namespace_evidence(name, environment):
    # Read the actual official daemon's log while its RUN fixture is active.
    script = '''set -eu
test -e /sys/fs/cgroup/cgroup.controllers
test "$(cut -d: -f3 /proc/1/cgroup)" != /
daemon=
for comm in /proc/[0-9]*/comm; do
    if [ "$(cat "$comm" 2>/dev/null || true)" = buildkitd ]; then daemon=${comm%/comm}; break; fi
done
[ -n "$daemon" ]
test "$(readlink /proc/1/ns/cgroup)" != "$(readlink "$daemon/ns/cgroup")"
test "$(readlink /proc/1/ns/mnt)" != "$(readlink "$daemon/ns/mnt")"
for log in /tmp/buildctl-daemonless.*/log; do
    if [ -f "$log" ] && grep -q 'creating cgroup namespace' "$log"; then
        cat "$log"
        exit 0
    fi
done
exit 1
'''
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        result = subprocess.run(['docker', 'exec', name, '/bin/sh', '-ec', script], env=environment,
                                capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return result.stdout
        running = checked(['docker', 'inspect', '--format', '{{.State.Running}}', name], env=environment).strip()
        if running != 'true':
            break
        time.sleep(0.2)
    raise ValueError('official BuildKit wrapper did not demonstrate its real cgroup-v2 namespace/remount branch')


def cached_probe_run(log):
    # Buildctl's documented rawjson mode emits client.SolveStatus.vertexes.
    # Bind a cache hit to the completed public RUN operation, not a COPY hit.
    names, completed = {}, {}
    for line in log.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        for vertex in event.get('vertexes', []) if isinstance(event, dict) else []:
            if not isinstance(vertex, dict) or not isinstance(vertex.get('digest'), str):
                continue
            digest = vertex['digest']
            if vertex.get('name'):
                names[digest] = vertex['name']
            if vertex.get('completed'):
                completed[digest] = vertex.get('cached') is True and not vertex.get('error')
    selected = [digest for digest, name in names.items()
                if isinstance(name, str) and re.search(r'\bRUN\b', name) and '/probe' in name and 'build' in name]
    if len(selected) != 1 or not completed.get(selected[0]):
        raise ValueError('cache did not hit the completed public probe RUN vertex')
    return selected[0]


def _failure_logs(name, environment):
    output = []
    commands = [
        ['docker', 'logs', name],
        ['docker', 'exec', name, '/bin/sh', '-ec',
         'for log in /tmp/buildctl-daemonless.*/log; do if [ -f "$log" ]; then head -c 12000 "$log"; fi; done'],
    ]
    for command in commands:
        try:
            result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=15)
            output.append((result.stdout + result.stderr)[-12000:])
        except (OSError, subprocess.TimeoutExpired):
            continue
    return '\n'.join(output)[-16000:]


def run_engine(image, architecture, command, kind_image, work_dir):
    if not isinstance(image, str) or not buildkit_proof.PINNED_IMAGE.fullmatch(image):
        raise ValueError('engine smoke requires a fixed BuildKit image digest')
    if architecture != native_architecture():
        raise ValueError('engine smoke architecture differs from the native runner')
    work = Path(work_dir).resolve()
    if work.exists() and any(work.iterdir()):
        raise ValueError('engine work directory must be fresh and empty')
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth = work / 'auth'
    auth.mkdir(mode=0o700)
    (auth / 'config.json').write_text('{"auths":{}}\n')
    environment = dict(os.environ, DOCKER_CONFIG=str(auth))
    context = work / 'context'
    context.mkdir()
    (context / 'main.go').write_text(PROBE)
    for name in ('Dockerfile', 'Containerfile'):
        (context / name).write_text(DOCKERFILE)
    checked(['go', 'build', '-trimpath', '-o', context / 'probe', context / 'main.go'],
            env=dict(environment, CGO_ENABLED='0', GOTOOLCHAIN='local', GOOS='linux', GOARCH=architecture))
    expected = {'architecture': architecture, 'value': 'cnb-buildkit-smoke'}
    prefix = 'cnb-buildkit-' + architecture + '-' + uuid.uuid4().hex[:10]
    containers = []
    registry = None
    registry_log = (work / 'registry.log').open('w')
    cache = work / 'cache'
    cache.mkdir()
    try:
        registry = subprocess.Popen(['registry', '-port=0'], env=environment,
                                    stdout=registry_log, stderr=subprocess.STDOUT, text=True)
        address = None
        for _ in range(100):
            match = re.search(r'serving on port ([0-9]+)', (work / 'registry.log').read_text())
            if match:
                address = 'localhost:' + match.group(1)
                break
            if registry.poll() is not None:
                break
            time.sleep(0.1)
        if address is None:
            raise ValueError('private loopback fixture registry failed to start')
        with urllib.request.urlopen('http://' + address + '/v2/', timeout=10) as response:
            if response.status != 200:
                raise ValueError('private registry protocol readiness failed')
        configuration = work / 'buildkitd.toml'
        configuration.write_text('debug = true\n[registry.' + json.dumps(address) + ']\n  http = true\n')
        checked(['docker', 'pull', '--platform', 'linux/' + architecture, image], env=environment)
        versions = {tool: checked(['docker', 'run', '--rm', '--entrypoint', tool, image, '--version'], env=environment).strip()
                    for tool in ('buildctl', 'buildkitd', 'buildkit-runc')}
        cache_ref = address + '/cnb/cache:fixed'

        def build(label, arguments, *, mount_context=context, namespace=False):
            name = prefix + '-' + label
            state = work / ('state-' + label)
            state.mkdir()
            containers.append(name)
            create = ['docker', 'create', '--name', name, '--privileged', '--cgroupns=host', '--network', 'host',
                      '--platform', 'linux/' + architecture, '--entrypoint', command[0],
                      '-e', 'BUILDCTL_CONNECT_RETRIES_MAX=100', '-e', 'BUILDKITD_FLAGS=--oci-worker-gc=false',
                      '-v', str(mount_context) + ':/workspace:ro', '-v', str(auth) + ':/root/.docker:ro',
                      '-v', str(configuration) + ':/etc/buildkit/buildkitd.toml:ro',
                      '-v', str(state) + ':/var/lib/buildkit', '-v', str(cache) + ':/cache', image]
            try:
                checked(create + command[1:] + arguments, env=environment)
                checked(['docker', 'start', name], env=environment)
                namespace_log = _namespace_evidence(name, environment) if namespace else None
                exit_code = checked(['docker', 'wait', name], env=environment, timeout=600).strip()
            except Exception as error:
                detail = _failure_logs(name, environment)
                (work / (label + '-failure.log')).write_text(detail)
                raise RuntimeError(str(error) + '\n' + detail) from error
            # Buildctl writes progress to stderr; keep both streams for real
            # cache-hit checks and failure evidence, without command environments.
            logs = subprocess.run(['docker', 'logs', name], env=environment, capture_output=True, text=True, check=True)
            log = logs.stdout + logs.stderr
            (work / (label + '.log')).write_text(log)
            if exit_code != '0':
                raise ValueError('native BuildKit ' + label + ' failed: ' + log[-12000:])
            return log, namespace_log

        def args(tag, extra=()):
            return ['build', '--progress=rawjson', '--frontend', 'dockerfile.v0', '--local', 'context=/workspace', '--local', 'dockerfile=/workspace',
                    '--output', 'type=image,name=' + address + '/cnb/app:' + tag + ',push=true',
                    '--opt=filename=Containerfile', '--opt', 'build-arg:VALUE=cnb-buildkit-smoke', *extra]

        _, namespace_log = build('initial', args('initial', [
            '--import-cache', 'type=local,src=/cache/buildkit/smoke',
            '--export-cache', 'type=local,dest=/cache/buildkit/smoke,mode=max',
            '--import-cache', 'type=registry,ref=' + cache_ref,
            '--export-cache', 'type=registry,ref=' + cache_ref + ',mode=max']), namespace=True)
        _image_evidence(address + '/cnb/app:initial', architecture, expected, work, environment)
        local, _ = build('local-cache', args('local', ['--import-cache', 'type=local,src=/cache/buildkit/smoke']))
        remote, _ = build('registry-cache', args('registry', ['--import-cache', 'type=registry,ref=' + cache_ref]))
        cache_vertices = {'local': cached_probe_run(local), 'registry': cached_probe_run(remote)}
        for tag in ('local', 'registry'):
            _image_evidence(address + '/cnb/app:' + tag, architecture, expected, work, environment)

        vm = work / 'vm-context'
        vm.mkdir()
        (vm / 'disk.raw').write_bytes(b'cnb-vm-uncompressed\n')
        (vm / 'Dockerfile').write_text('FROM scratch\nCOPY disk.raw /disk.raw\n')
        vm_ref = address + '/cnb/vm:uncompressed'
        build('vm', ['build', '--frontend', 'dockerfile.v0', '--local', 'context=/workspace', '--local', 'dockerfile=/workspace',
                     '--output', 'type=image,name=' + vm_ref + ',push=true,compression=uncompressed'], mount_context=vm)
        manifest = json.loads(checked(['crane', 'manifest', '--platform', 'linux/' + architecture, vm_ref], env=environment))
        allowed = {'application/vnd.oci.image.layer.v1.tar', 'application/vnd.docker.image.rootfs.diff.tar'}
        if not manifest.get('layers') or any(layer.get('mediaType') not in allowed for layer in manifest['layers']):
            raise ValueError('VM output layers are not actually uncompressed tar layers')
        if _rootfs_file(vm_ref, architecture, 'disk.raw', work, environment) != b'cnb-vm-uncompressed\n':
            raise ValueError('VM output changed its public disk fixture')
        pod = buildkit_pod_smoke.run_pod(image, architecture, command, context, work / 'kind-pod', kind_image, expected)
        return {'checks': {name: True for name in buildkit_proof.CHECKS}, 'kernel': platform.release(), 'kind_image': kind_image,
                'cgroup': 'v2; actual host-cgroupns daemon and mount namespaces verified',
                'versions': versions, 'namespace_log': namespace_log, 'cache_vertices': cache_vertices, 'pod': pod}
    finally:
        for name in containers:
            subprocess.run(['docker', 'rm', '-f', name], env=environment, capture_output=True, check=False)
        if registry is not None:
            registry.terminate()
            try:
                registry.wait(timeout=10)
            except subprocess.TimeoutExpired:
                registry.kill()
                registry.wait(timeout=10)
        registry_log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('lock', 'manifest', 'architecture', 'work-dir'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--repo', default=str(Path(__file__).resolve().parents[2]))
    args = parser.parse_args()
    lock = json.loads(Path(args.lock).read_text())
    manifest = json.loads(Path(args.manifest).read_text())
    import release
    release.verify_preparers(lock.get('preparer_sha256'), Path(args.repo) / 'hack/cnb-release')
    buildkit_proof.verify_sources(lock.get('worker_sha256'), args.repo)
    if manifest.get('worker_sha256') != lock['worker_sha256']:
        raise ValueError('BuildKit engine inputs differ from the locked image or worker sources')
    buildkit_proof.verify_lock(lock['buildkit'], manifest)
    command = worker_command(args.repo)
    result = run_engine(manifest['images']['buildkit'], args.architecture, command, lock['buildkit']['kind_image'], args.work_dir)
    proof = {'schema_version': 1, 'image': manifest['images']['buildkit'], 'architecture': args.architecture,
             'worker_sha256': lock['worker_sha256'], **result}
    buildkit_proof.verify_sources(lock['worker_sha256'], args.repo)
    release.verify_preparers(lock['preparer_sha256'], Path(args.repo) / 'hack/cnb-release')
    buildkit_proof.validate_result(manifest, proof, args.architecture)
    manifest['buildkit_smoke'] = {args.architecture: proof}
    Path(args.manifest).write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write('Native BuildKit engine and Kubernetes Pod acceptance passed on ' + args.architecture
                          + '; image `' + proof['image'] + '`; kernel `' + proof['kernel'] + '`.\n')


if __name__ == '__main__':
    main()

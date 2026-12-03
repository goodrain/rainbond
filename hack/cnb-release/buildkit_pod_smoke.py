"""Exercise the worker's exact BuildKit command in a private native Kind Pod."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import uuid


PINNED_IMAGE = re.compile(r'[A-Za-z0-9][A-Za-z0-9./_:-]*@sha256:[a-f0-9]{64}')


def _tail(value, size=4000):
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    return str(value or '')[-size:].strip()


def _run(command, environment, timeout=60):
    try:
        return subprocess.run(command, env=environment, text=True, capture_output=True,
                              check=True, timeout=timeout).stdout.strip()
    except subprocess.CalledProcessError as error:
        # Never read or print kubeconfig/auth files. Commands use only this
        # diagnostic's public fixtures and its private, empty registry config.
        raise RuntimeError(f'{command[0]} failed (exit {error.returncode}): ' + _tail(error.stderr)) from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f'{command[0]} timed out after {timeout}s: ' + _tail(error.stderr)) from error


def _archive_native_layout(layout, archive, image, architecture):
    """Validate crane's OCI directory and archive only the fixed image's blobs."""
    def regular(relative):
        current = layout
        for index, part in enumerate(('', *Path(relative).parts)):
            if part:current /= part
            try:mode = current.lstat().st_mode
            except FileNotFoundError:raise RuntimeError('loopback OCI layout is missing a required regular file') from None
            if stat.S_ISLNK(mode):raise RuntimeError('loopback OCI layout must not contain linked inputs')
            expected_directory = index < len(Path(relative).parts)
            if (expected_directory and not stat.S_ISDIR(mode)) or (not expected_directory and not stat.S_ISREG(mode)):
                raise RuntimeError('loopback OCI layout has an unexpected regular file/directory type')
        return current

    def metadata(relative):
        path = regular(relative)
        if path.stat().st_size > 16 * 1024 * 1024:raise RuntimeError('loopback OCI layout metadata exceeds its bound')
        data = path.read_bytes()
        return json.loads(data), data

    def descriptor(value):
        if (not isinstance(value, dict) or not isinstance(value.get('digest'), str)
                or not re.fullmatch(r'sha256:[a-f0-9]{64}', value['digest'])
                or type(value.get('size')) is not int or value['size'] < 0):
            raise RuntimeError('loopback OCI layout has an invalid blob digest/size')
        name = 'blobs/sha256/' + value['digest'].split(':')[1]
        path = regular(name)
        if path.stat().st_size != value['size']:raise RuntimeError('loopback OCI blob size differs from its descriptor')
        return name, path

    layout_value, layout_bytes = metadata('oci-layout')
    index, index_bytes = metadata('index.json')
    if (layout_value != {'imageLayoutVersion': '1.0.0'} or not isinstance(index, dict)
            or index.get('schemaVersion') != 2 or not isinstance(index.get('manifests'), list)
            or len(index['manifests']) != 1 or not isinstance(index['manifests'][0], dict)
            or index['manifests'][0].get('digest') != image.rsplit('@', 1)[1]):
        raise RuntimeError('loopback OCI layout must contain exactly the requested native manifest digest')
    manifest_descriptor = index['manifests'][0]
    manifest_name, _ = descriptor(manifest_descriptor)
    manifest, _ = metadata(manifest_name)
    if (not isinstance(manifest, dict) or manifest.get('schemaVersion') != 2 or 'manifests' in manifest
            or not isinstance(manifest.get('layers'), list)):
        raise RuntimeError('loopback OCI layout requires a single native image manifest')
    config_name, _ = descriptor(manifest.get('config'))
    config, _ = metadata(config_name)
    if not isinstance(config, dict) or config.get('architecture') != architecture or config.get('os') != 'linux':
        raise RuntimeError('loopback OCI layout config architecture differs from the native Pod')
    descriptors = [manifest_descriptor, manifest['config'], *manifest['layers']]
    fixed = {}
    for item in descriptors:
        name, path = descriptor(item)
        if name in fixed and fixed[name][1] != item:raise RuntimeError('loopback OCI blob has conflicting descriptors')
        fixed[name] = path, item

    class HashingReader:
        def __init__(self, stream):self.stream, self.digest = stream, hashlib.sha256()
        def read(self, size=-1):
            data = self.stream.read(size);self.digest.update(data);return data

    with tarfile.open(archive, 'x', format=tarfile.PAX_FORMAT) as contents:
        for name, data in (('oci-layout', layout_bytes), ('index.json', index_bytes)):
            member = tarfile.TarInfo(name);member.mode = 0o644;member.size = len(data)
            contents.addfile(member, io.BytesIO(data))
        for name, (path, item) in sorted(fixed.items()):
            # Explicit regular members prevent tarfile from following any extra
            # source links. Hash the actual bytes written, including large layers.
            member = tarfile.TarInfo(name);member.mode = 0o644;member.size = item['size']
            with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)), 'rb') as stream:
                reader = HashingReader(stream);contents.addfile(member, reader)
                if reader.read(1) or 'sha256:' + reader.digest.hexdigest() != item['digest']:
                    raise RuntimeError('loopback OCI blob digest differs from the requested image')


def _preload_loopback(image, architecture, node, private, environment):
    """Transfer a single-manifest local candidate without exposing its registry."""
    layout, archive = private / 'candidate.oci', private / 'candidate.oci.tar'
    # crane --format=oci writes an OCI layout directory, not a tar archive.
    _run(['crane', 'pull', image, str(layout), '--format=oci'], environment, timeout=300)
    _archive_native_layout(layout, archive, image, architecture)
    digest = image.rsplit('@sha256:', 1)[1]
    destination = '/var/lib/cnb-buildkit-candidate-' + uuid.uuid4().hex + '.tar'
    _run(['docker', 'cp', str(archive), node + ':' + destination], environment, timeout=300)
    ctr = ['docker', 'exec', node, 'ctr', '--namespace', 'k8s.io', 'images']
    _run([*ctr, 'import', '--digests', '--base-name', image.rsplit('@', 1)[0],
          '--platform', 'linux/' + architecture, destination], environment, timeout=300)
    rows = [line.split() for line in _run([*ctr, 'list'], environment).splitlines()]
    matching = [row for row in rows if row and row[0] == image]
    if len(matching) != 1 or len(matching[0]) < 3 or matching[0][2] != 'sha256:' + digest:
        raise RuntimeError('Kind imported candidate digest differs from the verified loopback image')


def run_pod(image, architecture, command, context_dir, work_dir, kind_image, expected_evidence):
    """Build the public fixture with an unchanged production command and remove Kind."""
    if architecture not in ('amd64', 'arm64'):
        raise ValueError('Kind smoke requires an explicit native architecture')
    if not all(isinstance(value, str) and PINNED_IMAGE.fullmatch(value) for value in (image, kind_image)):
        raise ValueError('Kind smoke images must be pinned by SHA256')
    if not isinstance(command, list) or not command or any(not isinstance(value, str) or '\0' in value for value in command):
        raise ValueError('Kind smoke requires the actual Go command array')
    if not isinstance(expected_evidence, dict) or expected_evidence.get('architecture') != architecture:
        raise ValueError('Kind smoke evidence must match its native architecture')
    context_dir = Path(context_dir).resolve(strict=True)
    if not context_dir.is_dir() or not (context_dir / 'Dockerfile').is_file():
        raise ValueError('Kind smoke requires the public Dockerfile fixture directory')
    work_dir = Path(work_dir).resolve()
    if work_dir.is_relative_to(context_dir):
        raise ValueError('private Kind state must be outside the public build context')

    identity = uuid.uuid4().hex[:16]
    cluster = 'cnb-buildkit-' + architecture + '-' + identity
    pod_name = 'buildkit-' + identity
    private = work_dir / ('kind-' + identity)
    private.mkdir(mode=0o700, parents=True, exist_ok=False)
    kubeconfig = private / 'kubeconfig'
    auth = private / 'docker'
    auth.mkdir(mode=0o700)
    (auth / 'config.json').write_text('{"auths":{}}\n')
    toml = private / 'buildkitd.toml'
    toml.write_text('debug = true\n')
    environment = dict(os.environ, KUBECONFIG=str(kubeconfig), DOCKER_CONFIG=str(auth), KIND_EXPERIMENTAL_PROVIDER='docker')
    kubectl = ['kubectl', '--kubeconfig', str(kubeconfig), '--context', 'kind-' + cluster, '--namespace', 'default']
    node_root = '/var/lib/cnb-buildkit-smoke/' + identity
    args = ['build', '--frontend', 'dockerfile.v0', '--local', 'context=/workspace',
            '--local', 'dockerfile=/workspace', '--output', 'type=local,dest=/result',
            '--opt', 'build-arg:VALUE=cnb-buildkit-smoke']
    failure = None
    pod_created = False
    result = None
    try:
        _run(['kind', 'create', 'cluster', '--name', cluster, '--image', kind_image,
              '--kubeconfig', str(kubeconfig), '--wait', '180s'], environment, timeout=480)
        nodes = _run(['kind', 'get', 'nodes', '--name', cluster], environment).split()
        if len(nodes) != 1 or not nodes[0].startswith(cluster + '-') or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]+', nodes[0]):
            raise RuntimeError('Kind did not return exactly one node belonging to this diagnostic')
        node = nodes[0]
        node_info = json.loads(_run([*kubectl, 'get', 'node', node, '-o', 'json'], environment))
        node_runtime = node_info.get('status', {}).get('nodeInfo', {})
        if (node_runtime.get('architecture') != architecture
                or node_info.get('metadata', {}).get('labels', {}).get('kubernetes.io/arch') != architecture):
            raise RuntimeError('Kind node architecture differs from the requested native architecture')
        kubelet_version = node_runtime.get('kubeletVersion')
        runtime_version = node_runtime.get('containerRuntimeVersion')
        if any(not isinstance(value, str) or not value.strip() for value in (kubelet_version, runtime_version)):
            raise RuntimeError('Kind node kubelet and container runtime version metadata must be nonempty')
        official_kind = re.fullmatch(r'(?:(?:docker\.io|index\.docker\.io|registry-1\.docker\.io)/)?'
                                     r'kindest/node:(v\d+\.\d+\.\d+)@sha256:[a-f0-9]{64}', kind_image)
        if official_kind and not re.fullmatch(re.escape(official_kind.group(1)) + r'(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?', kubelet_version):
            raise RuntimeError('Kind node kubelet version differs from the selected official image tag')
        uname = _run(['docker', 'exec', node, 'uname', '-m'], environment)
        if uname != {'amd64': 'x86_64', 'arm64': 'aarch64'}[architecture]:
            raise RuntimeError('Kind node kernel architecture is not native')
        kernel = _run(['docker', 'exec', node, 'uname', '-r'], environment)
        cgroupfs = _run(['docker', 'exec', node, 'stat', '-fc', '%T', '/sys/fs/cgroup'], environment)
        cgroup = _run(['docker', 'exec', node, 'cat', '/proc/self/cgroup'], environment)

        if re.match(r'127\.0\.0\.1:[0-9]+/', image):
            _preload_loopback(image, architecture, node, private, environment)

        _run(['docker', 'exec', node, 'mkdir', '-p', '-m', '0700', node_root + '/workspace',
              node_root + '/auth', node_root + '/result'], environment)
        _run(['docker', 'cp', str(context_dir) + '/.', node + ':' + node_root + '/workspace'], environment)
        _run(['docker', 'cp', str(auth / 'config.json'), node + ':' + node_root + '/auth/config.json'], environment)
        _run(['docker', 'cp', str(toml), node + ':' + node_root + '/buildkitd.toml'], environment)
        pod = {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': pod_name, 'namespace': 'default'},
               'spec': {'restartPolicy': 'Never', 'activeDeadlineSeconds': 300, 'automountServiceAccountToken': False,
                        'nodeSelector': {'kubernetes.io/arch': architecture},
                        'containers': [{'name': 'buildkit', 'image': image, 'imagePullPolicy': 'IfNotPresent',
                                        'command': list(command), 'args': args, 'securityContext': {'privileged': True},
                                        'env': [{'name': 'BUILDCTL_CONNECT_RETRIES_MAX', 'value': '100'},
                                                {'name': 'BUILDKITD_FLAGS', 'value': '--oci-worker-gc=false'}],
                                        'volumeMounts': [{'name': 'context', 'mountPath': '/workspace', 'readOnly': True},
                                                         {'name': 'auth', 'mountPath': '/root/.docker', 'readOnly': True},
                                                         {'name': 'config', 'mountPath': '/etc/buildkit/buildkitd.toml', 'readOnly': True},
                                                         {'name': 'output', 'mountPath': '/result'}]}],
                        'volumes': [{'name': 'context', 'hostPath': {'path': node_root + '/workspace', 'type': 'Directory'}},
                                    {'name': 'auth', 'hostPath': {'path': node_root + '/auth', 'type': 'Directory'}},
                                    {'name': 'config', 'hostPath': {'path': node_root + '/buildkitd.toml', 'type': 'File'}},
                                    {'name': 'output', 'hostPath': {'path': node_root + '/result', 'type': 'Directory'}}]}}
        manifest = private / 'pod.json'
        manifest.write_text(json.dumps(pod))
        _run([*kubectl, 'apply', '-f', str(manifest)], environment)
        pod_created = True
        _run([*kubectl, 'wait', '--for=jsonpath={.status.phase}=Succeeded', 'pod/' + pod_name,
              '--timeout=300s'], environment, timeout=330)
        observed = json.loads(_run([*kubectl, 'get', 'pod', pod_name, '-o', 'json'], environment))
        containers = observed.get('spec', {}).get('containers', [])
        if (len(containers) != 1 or containers[0].get('image') != image or containers[0].get('command') != command
                or containers[0].get('args') != args or containers[0].get('imagePullPolicy') != 'IfNotPresent'
                or observed.get('spec', {}).get('nodeName') != node):
            raise RuntimeError('observed Pod command, image, arguments or node differs from the requested worker execution')
        statuses = observed.get('status', {}).get('containerStatuses', [])
        if (observed.get('status', {}).get('phase') != 'Succeeded' or len(statuses) != 1
                or statuses[0].get('name') != 'buildkit' or statuses[0].get('state', {}).get('terminated', {}).get('exitCode') != 0):
            raise RuntimeError('BuildKit Pod did not complete with Succeeded and exit code zero')
        logs = _run([*kubectl, 'logs', pod_name, '--container', 'buildkit', '--tail=100', '--limit-bytes=12000'], environment)
        evidence = json.loads(_run(['docker', 'exec', node, 'cat', node_root + '/result/evidence.json'], environment))
        if evidence != expected_evidence:
            raise RuntimeError('Pod local-export evidence differs from the expected native architecture and public fixture')
        result = {'architecture': architecture, 'image': containers[0]['image'], 'kind_image': kind_image,
                  'cluster': cluster, 'node': node, 'pod': pod_name, 'command': containers[0]['command'],
                  'args': containers[0]['args'], 'phase': observed['status']['phase'], 'exit_code': 0,
                  'image_id': statuses[0].get('imageID', ''), 'container_id': statuses[0].get('containerID', ''),
                  'node_uname': uname, 'node_kernel': kernel, 'node_cgroupfs': cgroupfs, 'node_cgroup': cgroup,
                  'node_kubelet_version': kubelet_version, 'node_container_runtime_version': runtime_version,
                  'evidence': evidence, 'logs': logs}
    except Exception as error:
        detail = ''
        if pod_created:
            try:
                observed = json.loads(_run([*kubectl, 'get', 'pod', pod_name, '-o', 'json'], environment, timeout=30))
                status = observed.get('status', {})
                brief = {field: status.get(field) for field in ('phase', 'reason', 'message', 'containerStatuses')}
                detail += '\nPublic fixture Pod status: ' + _tail(json.dumps(brief))
            except Exception:
                pass
            try:
                logs = _run([*kubectl, 'logs', pod_name, '--container', 'buildkit', '--tail=60', '--limit-bytes=4000'], environment, timeout=30)
                detail += '\nPublic fixture Pod logs: ' + _tail(logs)
            except Exception:
                pass
        failure = RuntimeError(str(error) + detail)
        raise failure from error
    finally:
        try:
            _run(['kind', 'delete', 'cluster', '--name', cluster, '--kubeconfig', str(kubeconfig)], environment, timeout=180)
        except Exception as cleanup:
            if failure is not None:
                raise RuntimeError(str(failure) + '\nPrivate Kind cleanup also failed for ' + cluster + ': ' + str(cleanup)
                                   + '\nPrivate recovery kubeconfig: ' + str(kubeconfig)) from failure
            raise
        shutil.rmtree(private)
    result['cluster_deleted'] = True
    return result

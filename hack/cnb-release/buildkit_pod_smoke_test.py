import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import buildkit_pod_smoke


IMAGE = 'docker.io/moby/buildkit:v1@sha256:' + 'a' * 64
KIND_IMAGE = 'docker.io/kindest/node:v1.30.4@sha256:' + 'b' * 64
COMMAND = ['/bin/sh', '-ec', 'exec buildctl-daemonless.sh "$@"', 'rainbond-buildkit']
EXPECTED = {'architecture': 'arm64', 'value': 'cnb-buildkit-smoke'}


class PodSmokeTests(unittest.TestCase):
    def test_loopback_candidate_is_preloaded_before_the_exact_pod_is_created(self):
        image = '127.0.0.1:18765/cnb/buildkit@sha256:' + 'a' * 64
        with tempfile.TemporaryDirectory() as folder:
            root, calls = Path(folder), []
            with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls)), \
                    patch('buildkit_pod_smoke._preload_loopback') as preload:
                result = buildkit_pod_smoke.run_pod(image, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
            self.assertEqual(preload.call_args.args[0:2], (image, 'arm64'))
            self.assertEqual(result['image'], image)

    def test_real_oci_layout_is_archived_without_links_and_imports_only_the_exact_native_child(self):
        # crane v0.22.1 --format=oci writes a directory (layout.Write), not a tar.
        # Keep actual layout/blob/tar IO real so a format mismatch cannot be mocked away.
        layer = b'public-native-layer-bytes'
        config = json.dumps({'architecture': 'arm64', 'os': 'linux',
                             'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + 'c' * 64]}}).encode()
        def descriptor(value, media_type):
            return {'mediaType': media_type, 'digest': 'sha256:' + hashlib.sha256(value).hexdigest(), 'size': len(value)}
        config_descriptor = descriptor(config, 'application/vnd.oci.image.config.v1+json')
        layer_descriptor = descriptor(layer, 'application/vnd.oci.image.layer.v1.tar')
        manifest = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                               'config': config_descriptor, 'layers': [layer_descriptor]}).encode()
        manifest_descriptor = descriptor(manifest, 'application/vnd.oci.image.manifest.v1+json')
        digest = manifest_descriptor['digest']
        image = '127.0.0.1:18765/cnb/buildkit@' + digest
        for corruption in ('none', 'manifest', 'architecture', 'layer', 'blob-link', 'layout-link', 'index', 'import'):
            with self.subTest(corruption=corruption), tempfile.TemporaryDirectory() as folder:
                private, calls = Path(folder), []
                sentinel = private / 'unrelated-auth.json'
                sentinel.write_text('private-auth-sentinel')
                def run(command, environment, timeout=60):
                    calls.append(command)
                    if command[0] == 'crane':
                        self.assertIn('--format=oci', command)
                        layout = Path(command[3]); (layout / 'blobs/sha256').mkdir(parents=True)
                        (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
                        selected = dict(manifest_descriptor)
                        if corruption == 'index':selected['digest'] = 'sha256:' + '0' * 64
                        (layout / 'index.json').write_text(json.dumps({'schemaVersion': 2, 'manifests': [selected]}))
                        for item, value in ((manifest_descriptor, manifest), (config_descriptor, config), (layer_descriptor, layer)):
                            path = layout / 'blobs/sha256' / item['digest'].split(':')[1]
                            if corruption == 'manifest' and item is manifest_descriptor:value = b'{}'
                            if corruption == 'architecture' and item is config_descriptor:value = b'{"architecture":"amd64","os":"linux"}'
                            if corruption == 'layer' and item is layer_descriptor:value = b'tampered-layer'
                            if corruption == 'blob-link' and item is layer_descriptor:path.symlink_to(sentinel)
                            else:path.write_bytes(value)
                        # Neither extra files nor a credential link may enter the archive.
                        (layout / 'unrequested-auth.json').symlink_to(sentinel)
                        if corruption == 'layout-link':
                            original = layout.with_name('original-layout'); layout.rename(original); layout.symlink_to(original, target_is_directory=True)
                    elif command[:2] == ['docker', 'cp']:
                        with tarfile.open(command[2]) as archive:
                            expected = {'oci-layout', 'index.json', *('blobs/sha256/' + item['digest'].split(':')[1]
                                        for item in (manifest_descriptor, config_descriptor, layer_descriptor))}
                            self.assertEqual(set(archive.getnames()), expected)
                            self.assertTrue(all(item.isfile() and not item.islnk() and not item.issym() for item in archive.getmembers()))
                            self.assertEqual(archive.extractfile('blobs/sha256/' + layer_descriptor['digest'].split(':')[1]).read(), layer)
                            self.assertNotIn(b'private-auth-sentinel', b''.join(archive.extractfile(item).read() for item in archive.getmembers()))
                    if 'list' in command:
                        return image + ' application/vnd.oci.image.manifest.v1+json ' + ('sha256:' + '0' * 64 if corruption == 'import' else digest) + ' 123 linux/arm64 -'
                    return ''
                with patch('buildkit_pod_smoke._run', run):
                    if corruption == 'none':
                        buildkit_pod_smoke._preload_loopback(image, 'arm64', 'private-node', private, {})
                        self.assertTrue(any('import' in call for call in calls))
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'layout|blob|digest|architecture|regular|linked'):
                            buildkit_pod_smoke._preload_loopback(image, 'arm64', 'private-node', private, {})
                        if corruption != 'import':self.assertFalse(any('import' in call for call in calls))
                self.assertEqual(sentinel.read_text(), 'private-auth-sentinel')

    def test_correctly_hashed_non_native_layout_is_rejected_before_archiving(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder);layout = root / 'image';blobs = layout / 'blobs/sha256'
            blobs.mkdir(parents=True)
            config = json.dumps({'architecture': 'amd64', 'os': 'linux'}).encode()
            config_digest = hashlib.sha256(config).hexdigest()
            manifest = json.dumps({'schemaVersion': 2, 'config': {'digest': 'sha256:' + config_digest,
                                  'size': len(config)}, 'layers': []}).encode()
            manifest_digest = hashlib.sha256(manifest).hexdigest()
            (blobs / config_digest).write_bytes(config);(blobs / manifest_digest).write_bytes(manifest)
            (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
            (layout / 'index.json').write_text(json.dumps({'schemaVersion': 2, 'manifests': [
                {'digest': 'sha256:' + manifest_digest, 'size': len(manifest)}]}))
            archive = root / 'image.tar'
            with self.assertRaisesRegex(RuntimeError, 'architecture'):
                buildkit_pod_smoke._archive_native_layout(layout, archive,
                    '127.0.0.1:18765/cnb/buildkit@sha256:' + manifest_digest, 'arm64')
            self.assertFalse(archive.exists())

    def fixture(self, root):
        context = root / 'context'
        context.mkdir()
        (context / 'Dockerfile').write_text('FROM scratch\nARG VALUE\nCOPY probe /probe\nRUN ["/probe", "build"]\n')
        (context / 'probe').write_bytes(b'public-test-fixture')
        return context

    def runner(self, calls, *, create_error=False, cleanup_error=False, failed_pod=False,
               altered_command=False, evidence=None, node_architecture='arm64', node_uname='aarch64',
               kubelet_version='v1.30.4', container_runtime_version='containerd://1.7.20'):
        state = {}
        def run(command, **kwargs):
            command = [str(value) for value in command]
            calls.append((command, kwargs))
            result = ''
            if command[:3] == ['kind', 'create', 'cluster']:
                state['cluster'] = command[command.index('--name') + 1]
                state['config'] = command[command.index('--kubeconfig') + 1]
                self.assertNotEqual(kwargs['env'].get('KUBECONFIG'), os.environ.get('KUBECONFIG'))
                self.assertEqual(kwargs['env']['DOCKER_CONFIG'], str(Path(state['config']).parent / 'docker'))
                Path(state['config']).write_text('private-test-context')
                if create_error:
                    raise subprocess.CalledProcessError(1, command, stderr='fixture cluster creation failed')
            elif command[:3] == ['kind', 'get', 'nodes']:
                result = state['cluster'] + '-control-plane\n'
            elif command[:3] == ['kind', 'delete', 'cluster']:
                self.assertEqual(command[command.index('--name') + 1], state['cluster'])
                self.assertEqual(command[command.index('--kubeconfig') + 1], state['config'])
                if cleanup_error:
                    raise subprocess.CalledProcessError(1, command, stderr='fixture private cleanup failed')
            elif command[0] == 'kubectl':
                self.assertEqual(command[command.index('--kubeconfig') + 1], state['config'])
                self.assertEqual(command[command.index('--context') + 1], 'kind-' + state['cluster'])
                self.assertEqual(command[command.index('--namespace') + 1], 'default')
                if 'node' in command and 'get' in command:
                    result = json.dumps({'metadata': {'labels': {'kubernetes.io/arch': node_architecture}},
                                         'status': {'nodeInfo': {'architecture': node_architecture,
                                                                'kubeletVersion': kubelet_version,
                                                                'containerRuntimeVersion': container_runtime_version}}})
                elif 'apply' in command:
                    state['pod'] = json.loads(Path(command[command.index('-f') + 1]).read_text())
                elif 'get' in command:
                    pod = copy.deepcopy(state['pod'])
                    pod['spec']['nodeName'] = state['cluster'] + '-control-plane'
                    if altered_command:
                        pod['spec']['containers'][0]['command'] = ['/bin/false']
                    pod['status'] = {'phase': 'Failed' if failed_pod else 'Succeeded',
                                     'containerStatuses': [{'name': 'buildkit', 'imageID': IMAGE,
                                                           'containerID': 'containerd://fixture',
                                                           'state': {'terminated': {'exitCode': 42 if failed_pod else 0}}}]}
                    result = json.dumps(pod)
                elif 'logs' in command:
                    result = 'public BuildKit fixture log\n'
            elif command[:2] == ['docker', 'exec']:
                self.assertEqual(command[2], state['cluster'] + '-control-plane')
                if command[3:] == ['uname', '-m']:
                    result = node_uname + '\n'
                elif command[3:] == ['uname', '-r']:
                    result = '6.8.0-fixture\n'
                elif command[3:5] == ['stat', '-fc']:
                    result = 'cgroup2fs\n'
                elif command[3:] == ['cat', '/proc/self/cgroup']:
                    result = '0::/\n'
                elif command[3] == 'cat':
                    result = json.dumps(EXPECTED if evidence is None else evidence)
            return SimpleNamespace(stdout=result, stderr='', returncode=0)
        return run

    def test_partial_creation_failure_cleans_only_the_unique_private_cluster(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unrelated = root / 'existing-kubeconfig'
            unrelated.write_text('unrelated-context-sentinel')
            calls = []
            with patch.dict(os.environ, {'KUBECONFIG': str(unrelated)}), \
                    patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, create_error=True)):
                with self.assertRaisesRegex(RuntimeError, 'fixture cluster creation failed'):
                    buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
            self.assertEqual(unrelated.read_text(), 'unrelated-context-sentinel')
            self.assertEqual([command[:3] for command, _ in calls], [['kind', 'create', 'cluster'], ['kind', 'delete', 'cluster']])
            config = Path(calls[0][0][calls[0][0].index('--kubeconfig') + 1])
            self.assertFalse(config.parent.exists())

    def test_private_kubeconfig_cannot_be_created_inside_the_copied_public_context(self):
        with tempfile.TemporaryDirectory() as folder:
            context = self.fixture(Path(folder))
            with patch('buildkit_pod_smoke.subprocess.run') as run:
                with self.assertRaisesRegex(ValueError, 'outside.*context'):
                    buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, context, context / 'private', KIND_IMAGE, EXPECTED)
            run.assert_not_called()
            self.assertFalse((context / 'private').exists())

    def test_failed_or_tampered_execution_never_returns_success_and_always_cleans(self):
        for options in ({'failed_pod': True}, {'altered_command': True},
                        {'evidence': {'architecture': 'arm64', 'value': 'wrong'}}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as folder:
                root, calls = Path(folder), []
                with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, **options)):
                    with self.assertRaises(RuntimeError):
                        buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
                self.assertEqual(calls[-1][0][:3], ['kind', 'delete', 'cluster'])
                self.assertTrue(any('logs' in command for command, _ in calls))

    def test_cleanup_failure_keeps_the_original_error_and_private_recovery_path(self):
        with tempfile.TemporaryDirectory() as folder:
            root, calls = Path(folder), []
            with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, create_error=True, cleanup_error=True)):
                with self.assertRaises(RuntimeError) as failure:
                    buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
            self.assertIn('fixture cluster creation failed', str(failure.exception))
            self.assertIn('fixture private cleanup failed', str(failure.exception))
            config = Path(calls[0][0][calls[0][0].index('--kubeconfig') + 1])
            self.assertTrue(config.exists())
            self.assertNotIn('private-test-context', str(failure.exception))

    def test_non_native_kind_node_is_rejected_before_creating_a_privileged_pod(self):
        for options in ({'node_architecture': 'amd64'}, {'node_uname': 'x86_64'}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as folder:
                root, calls = Path(folder), []
                with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, **options)):
                    with self.assertRaisesRegex(RuntimeError, 'architecture'):
                        buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
                self.assertFalse(any(command[0] == 'kubectl' and 'apply' in command for command, _ in calls))
                self.assertEqual(calls[-1][0][:3], ['kind', 'delete', 'cluster'])

    def test_official_kind_kubelet_must_match_the_pinned_node_tag_before_pod_creation(self):
        for version in ('v1.37.0', 'v1.30.40', 'v1.30.4-rc.1', 'v1.30.4+', 'v1.30.4+invalid metadata'):
            with self.subTest(kubelet_version=version), tempfile.TemporaryDirectory() as folder:
                root, calls = Path(folder), []
                with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, kubelet_version=version)):
                    with self.assertRaisesRegex(RuntimeError, 'kubelet'):
                        buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
                self.assertFalse(any(command[0] == 'kubectl' and 'apply' in command for command, _ in calls))
                self.assertEqual(calls[-1][0][:3], ['kind', 'delete', 'cluster'])

    def test_missing_node_version_metadata_is_rejected_and_the_private_cluster_is_cleaned(self):
        for field in ('kubelet_version', 'container_runtime_version'):
            for value in (None, '', ' \t', True, []):
                with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as folder:
                    root, calls = Path(folder), []
                    with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, **{field: value})):
                        with self.assertRaisesRegex(RuntimeError, 'version'):
                            buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
                    self.assertFalse(any(command[0] == 'kubectl' and 'apply' in command for command, _ in calls))
                    self.assertEqual(calls[-1][0][:3], ['kind', 'delete', 'cluster'])

    def test_matching_kubelet_distribution_metadata_is_preserved_in_the_observed_result(self):
        for version in ('v1.30.4+kind.1', 'v1.30.4+dist-metadata.2024'):
            with self.subTest(kubelet_version=version), tempfile.TemporaryDirectory() as folder:
                root, calls = Path(folder), []
                with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls, kubelet_version=version)):
                    result = buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
                self.assertEqual(result['node_kubelet_version'], version)
                self.assertEqual(result['node_container_runtime_version'], 'containerd://1.7.20')

    def test_verified_pod_evidence_records_real_metadata_before_cleaning_cluster(self):
        with tempfile.TemporaryDirectory() as folder:
            root, calls = Path(folder), []
            with patch('buildkit_pod_smoke.subprocess.run', self.runner(calls)):
                result = buildkit_pod_smoke.run_pod(IMAGE, 'arm64', COMMAND, self.fixture(root), root / 'work', KIND_IMAGE, EXPECTED)
            self.assertEqual(result['evidence'], EXPECTED)
            self.assertEqual(result['command'], COMMAND)
            self.assertEqual(result['image'], IMAGE)
            self.assertEqual(result['node_uname'], 'aarch64')
            self.assertEqual(result['node_cgroupfs'], 'cgroup2fs')
            self.assertEqual(result['node_kubelet_version'], 'v1.30.4')
            self.assertEqual(result['node_container_runtime_version'], 'containerd://1.7.20')
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(calls[-1][0][:3], ['kind', 'delete', 'cluster'])
            config = Path(calls[0][0][calls[0][0].index('--kubeconfig') + 1])
            self.assertFalse(config.parent.exists())


if __name__ == '__main__':
    unittest.main()

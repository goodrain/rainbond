"""Hermetic release orchestration checks: no upstream or publication side effects."""
import copy
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import inventory
import buildkit_proof
import release
import runtime_vendor


FORK_GO_SOURCE = 'package pnpminstall\n// Pinned fork implementation reads the declared metadata contract.\n'
PREPARER_FILES = ('os-metadata-trust/debian-archive-keyring.gpg', 'os-metadata-trust/provenance.json', 'console_os_metadata.py', 'remote_storage_ranges.py', 'server_fixed_archive.py', 'server_staged.py', 'artifact_handoff.py', 'artifact_receive.py', 'artifact_upload.py', 'online.py', 'online_gate.py', 'candidate_receipt.py', 'release_entry.py', 'release_intent.py', 'continuation.py', 'release.py', 'inventory.py', 'capabilities.py', 'latest.py', 'platform_sync.py', 'smoke.py', 'selectable_smoke.py', 'hosted.py', 'policy.json', 'buildkit_proof.py', 'buildkit_smoke.py', 'buildkit_pod_smoke.py', 'buildkit_repair.py', 'buildkit-remediation.json', 'php_header_vex.py', 'php-header-vex.json', 'php_smoke_scan.py', 'php_repair.py', 'php-remediation.json', 'php_candidate.py', 'registry_auth.py', 'noble_repair.py', 'noble-remediation.json', 'noble_header_vex.py', 'noble-header-vex.json', 'oci_archive.py', 'cpython_runtime.py', 'cpython-runtime/cpython-1.19.1-hook.patch', 'cpython-runtime/cpython-1.19.2-hook.patch', 'cpython-runtime/runtime_cache_test.go.txt', 'cpython-runtime/runtime_pip.go.txt', 'cpython-runtime/runtime_pip_test.go.txt', 'cpython-runtime/runtime_sbom.go.txt', 'cpython-runtime/runtime_sbom_test.go.txt', 'python_smoke_scan.py', 'controlled_profile.py', 'controlled_applicability.py', 'setuptools_applicability.py', 'python_runtime_evidence.py', 'runtime_acceptance.py', 'check_python_runtime.py', 'python-runtime/acceptance-contract.json', 'python-runtime/assessment.json', 'python-runtime/controlled-profile-amd64.json.gz', 'python-runtime/controlled-profile-arm64.json.gz', 'python-runtime/normal-contract.json', 'ssh_auth.py', 'ssh_receiver.py', 'ssh_chunks.py', 'ssh_transfer.py', 'namespace.py', 'raw_plan.py', 'raw_fetch.py', 'server_resources.py', 'server_driver.py', 'remote_storage.py', 'server_archive.py', 'client_config.py', 'relay_server.py', 'relay_transport.py', 'relay.py', 'phase_log.py', 'previous_ready.py', 'server_oci.py', 'registry_metadata.py', 'server_images.py', 'server_metadata.py', 'workflow_timing.py', 'noble_selection.py', 'upstream_acceptance.py', 'check_upstream_python.py', 'upstream-runtime-policy.json', *runtime_vendor.SOURCE_FILES, 'runtime_generation.py', 'runtime_roles.py', 'runtime-vendor/source-templates.json.gz', 'runtime_matrix.py', 'runtime_matrix_check.js', 'offline_port.py', 'offline_pipeline.py', 'offline_asset_prepare.py', 'calico_repair.py', 'sdk_sources.py', 'offline_sdk.py', 'offline_set.py', 'server_offline_continuation.py', 'offline_transport.py', 'continuation_contract.py', 'offline_continuation.py', 'verify_offline_set.py', 'offline_storage.py', 'platform_oci_cache.py', 'platform_test_bundle.py', 'upstream_builder.py', 'sdk_binding.py', 'formal_publish.py')
KIND_IMAGE = 'docker.io/kindest/node:v1.30.4@sha256:' + 'a' * 64


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pinned(reference, **kwargs):
    return reference.split('@')[0] + '@sha256:' + 'a' * 64


def languages(node='22.22.0'):
    return {key: [{'version': version, 'default': True}] for key, version in
            {'java': '17', 'nodejs': node, 'python': '3.14', 'golang': '1.25', 'dotnet': '8.0', 'php': '8.3'}.items()}


def source_fixture(repo):
    for relative in buildkit_proof.WORKER_FILES:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fixed worker ' + relative)
    directory = repo / 'hack/cnb-release'
    directory.mkdir(parents=True, exist_ok=True)
    for name in PREPARER_FILES:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fixed preparer ' + name)
    return directory


def native_proofs(manifest):
    return {arch: {'schema_version': 1, 'image': manifest['images']['buildkit'], 'architecture': arch,
                   'kind_image': manifest['buildkit']['kind_image'],
                   'worker_sha256': copy.deepcopy(manifest['worker_sha256']),
                   'checks': {name: True for name in buildkit_proof.CHECKS},
                   'kernel': '6.8.0-fixture', 'cgroup': 'v2'} for arch in ('amd64', 'arm64')}


def manifest_fixture(root):
    """Create the complete three-package local candidate and its public bytes."""
    work = root / 'work'
    (work / 'packages').mkdir(parents=True)
    (work / 'resources' / 'node').mkdir(parents=True)
    resource = b'checked dependency'
    (work / 'resources' / 'node' / 'engine.tgz').write_bytes(resource)
    repo = root / 'repo'
    preparers = source_fixture(repo)
    lock = {'schema_version': 1, 'release': 'v6.11.1-release', 'sources': {},
            'worker_sha256': buildkit_proof.source_hashes(repo),
            'preparer_sha256': {name: release.sha256(preparers / name) for name in PREPARER_FILES},
            'buildkit': {'image': pinned('registry.example.invalid/rainbond/buildkit:1'), 'kind_image': KIND_IMAGE}}
    snapshot = release.snapshot_id(lock)
    lock['snapshot'] = snapshot
    lock_path = root / 'repo/hack/cnb-release/lock.json'
    release.write_json(lock_path, lock)
    manifest = {'schema_version': 1, 'release': 'v6.11.1-release', 'snapshot': snapshot,
                'images': {key: pinned('registry.example.invalid/rainbond/' + key + ':1')
                           for key in ('builder', 'run', 'php_builder', 'php_run', 'buildkit')},
                'languages': languages(), 'nginx_buildpack_version': '1.3.8',
                'image_architectures': {key: ['amd64'] if key.startswith('php_') else ['amd64', 'arm64'] for key in ('builder', 'run', 'php_builder', 'php_run', 'buildkit')},
                'language_architectures': {key: ['amd64'] if key == 'php' else ['amd64', 'arm64'] for key in languages()},
                'lock_sha256': release.sha256(lock_path), 'sources': {}, 'buildpacks': [], 'smoke_architectures': ['amd64', 'arm64'],
                'worker_sha256': copy.deepcopy(lock['worker_sha256']),
                'buildkit': copy.deepcopy(lock['buildkit']),
                'dependency_mirror': 'https://buildpack.example.invalid/cnb/releases/' + snapshot + '/dependencies',
                'artifacts': [{'id': 'node', 'version': '22.22.0', 'buildpack': 'paketo-buildpacks/node-engine@8.0.2', 'uri': 'https://downloads.example.com/node/engine.tgz', 'architectures': ['amd64', 'arm64'], 'path': 'node/engine.tgz', 'sha256': digest(resource)}], 'packages': []}
    manifest['buildkit_smoke'] = native_proofs(manifest)
    public = {}
    for arch, kind in [('amd64', 'dependencies'), ('arm64', 'dependencies'), ('all', 'images')]:
        name = f'cnb-{kind}-{arch}.tar.gz'
        data = (kind + '-' + arch).encode()
        (work / 'packages' / name).write_bytes(data)
        url = f'https://buildpack.example.invalid/cnb/releases/{snapshot}/packages/{digest(data)}/{name}'
        manifest['packages'].append({'name': name, 'architecture': arch, 'kind': kind,
                                     'sha256': digest(data), 'size': len(data), 'url': url})
        public[url] = data
    path = root / 'cnb-release.json'
    release.write_json(path, manifest)
    return path, work, manifest, public


# capability_id: rainbond.release.cnb-orchestration
# capability_id: rainbond.release.cnb-capability-labels
# capability_id: rainbond.release.cnb-image-provenance
class OrchestrationTests(unittest.TestCase):
    @staticmethod
    def _public_response(data):
        response = io.BytesIO(data)
        response.headers = {'Content-Length': str(len(data))}
        return response

    def test_resolve_freezes_source_commits_stable_versions_and_matching_base_pair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / 'repo'
            here = source_fixture(repo)
            policy = {'sources': {'nodejs': 'goodrain/nodejs'},
                      'builder_buildpacks': ['java','php'], 'node_buildpacks': ['nginx'], 'php_builder_mode': 'shared-noble',
                      'defaults': {'java': '17', 'nodejs': '22'}, 'platform_api': '0.13', 'pnpm_major': 10,
                      'buildkit': {'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0',
                                   'kind_image': KIND_IMAGE},
                      'tools': {'pack': {'module': 'github.com/buildpacks/pack', 'module_root': 'github.com/buildpacks/pack', 'package': '.'},
                                'crane': {'module': 'github.com/google/go-containerregistry/cmd/crane', 'module_root': 'github.com/google/go-containerregistry', 'package': './cmd/crane'},
                                'terminal-cmd': {'module': 'example.com/tool/cmd', 'module_root': 'example.com/tool', 'package': './cmd'}}}
            release.write_json(here / 'policy.json', policy)
            args = SimpleNamespace(release='v6.11.1-release', registry='registry.example.invalid/rainbond',
                                   public_base='https://buildpack.example.invalid/cnb',
                                   policy=here / 'policy.json', output=root / 'lock.json')
            requests = []
            def request(url, *, github_auth=True):
                requests.append((url, github_auth))
                if url.endswith('/commits/main'):
                    return {'sha': '1' * 40}
                if url.startswith('https://go.dev/'):
                    return [{'version': 'go1.27.4'}]
                if url == 'https://registry.npmjs.org/pnpm/latest-10':
                    return {'version': '10.9.1', 'dist': {'integrity': 'sha512-' + base64.b64encode(b'a' * 64).decode(), 'tarball': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz'}}
                if url == 'https://registry.npmjs.org/pnpm/latest':
                    return {'version': '11.0.0'}
                if url.startswith('https://proxy.golang.org/'):
                    return {'Version': 'v0.40.0'}
                if url == 'https://api.github.com/repos/moby/buildkit/releases/latest':
                    return {'tag_name': 'v0.36.2', 'draft': False, 'prerelease': False}
                if url.endswith('/releases/latest'):
                    return {'tag_name': 'v2.0.1', 'draft': False, 'prerelease': False}
                raise AssertionError('unexpected upstream request: ' + url)
            def run(command, **kwargs):
                if command[:2] == ['crane', 'ls']:
                    repository = command[2]
                    if repository.endswith('ubuntu-noble-build'):
                        return '0.0.73\n0.0.74\n0.0.999-rc.1\nlatest'
                    if repository.endswith('ubuntu-noble-run'):
                        return '0.0.73\n0.0.75\nlatest'
                    return '0.3.1\n0.3.2-rc.1\nlatest'
                if command[:2] == ['crane', 'config']:
                    metadata = {'stack': {'runImage': {'image': 'docker.io/paketobuildpacks/run-jammy-full:0.1.1'}}}
                    return json.dumps({'config': {'Labels': {'io.buildpacks.builder.metadata': json.dumps(metadata)}}})
                raise AssertionError('unexpected command: ' + str(command))
            with patch.object(release, 'HERE', here), patch.object(release, 'request_json', request), \
                    patch.object(release, 'run', run), patch.object(release, 'pin_image', side_effect=pinned), \
                    patch.object(release, 'image_architectures', side_effect=lambda image: ['amd64'] if 'jammy-full' in image else ['amd64', 'arm64']), \
                    patch.object(release.runtime_vendor, 'validate_selection'), \
                    patch.object(release, 'public_scanner_release', return_value='v2.0.1') as scanner_release, \
                    patch.object(release.runtime_roles, 'capture', return_value=None):
                # Synthetic upstream matrix; reviewed runtime scope has separate real-source tests.
                release.resolve(args)
            lock = json.loads(args.output.read_text())
            self.assertIn(('https://proxy.golang.org/github.com/buildpacks/pack/@latest', True), requests)
            self.assertIn(('https://proxy.golang.org/github.com/google/go-containerregistry/@latest', True), requests)
            self.assertIn(('https://proxy.golang.org/example.com/tool/@latest', True), requests)
            self.assertNotIn(('https://proxy.golang.org/example.com/tool/cmd/@latest', True), requests)
            self.assertEqual(lock['tools']['crane']['module'], 'github.com/google/go-containerregistry/cmd/crane')
            self.assertEqual(lock['sources']['nodejs']['commit'], '1' * 40)
            self.assertEqual(lock['buildpacks']['java']['version'], '2.0.1')
            self.assertEqual(lock['buildpacks']['php']['version'], '2.0.1')
            self.assertEqual(lock['php'], {'mode':'shared-noble'})
            self.assertEqual(lock['upstream_builder'], {'repository': 'paketo-buildpacks/ubuntu-noble-builder', 'version': '2.0.1'})
            self.assertIn(':0.0.73@sha256:', lock['base']['build'])
            self.assertIn(':0.0.73@sha256:', lock['base']['run'])
            self.assertEqual(lock['policy']['defaults']['nodejs'], '22')
            self.assertEqual(lock['pnpm']['version'], '10.9.1')
            self.assertEqual(lock['pnpm']['latest_available'], '11.0.0')
            self.assertEqual(lock['buildkit']['version'], '0.36.2')
            self.assertEqual(lock['buildkit']['image'], pinned('docker.io/moby/buildkit:v0.36.2'))
            self.assertEqual(lock['buildkit']['kind_image'], policy['buildkit']['kind_image'])
            self.assertEqual(lock['worker_sha256'], buildkit_proof.source_hashes(repo))
            self.assertEqual([url for url, authenticated in requests if not authenticated],
                             [])
            scanner_release.assert_called_once_with()
            self.assertEqual(lock['scanner_release_source'], {'url': 'https://github.com/aquasecurity/trivy/releases/latest', 'version': '2.0.1'})
            self.assertEqual(lock['scanner'], pinned('docker.io/aquasec/trivy:2.0.1'))
            content = copy.deepcopy(lock)
            snapshot = content.pop('snapshot')
            self.assertEqual(snapshot, release.snapshot_id(content))
            self.assertEqual(tuple(release.PREPARER_FILES), PREPARER_FILES)
            self.assertEqual(set(lock['preparer_sha256']), set(PREPARER_FILES))
            self.assertEqual(lock['preparer_sha256'], {name: release.sha256(here / name) for name in PREPARER_FILES})

    def test_pin_image_rejects_missing_arm64_before_locking(self):
        def run(command, **kwargs):
            if command[:2] == ['crane', 'digest']:
                return 'sha256:' + 'a' * 64
            return json.dumps({'manifests': [{'platform': {'os': 'linux', 'architecture': 'amd64'}}]})
        with patch.object(release, 'run', run):
            with self.assertRaisesRegex(ValueError, 'both|arm64'):
                release.pin_image('registry.example.invalid/rainbond/builder:1')

    def _build_fixture(self, root):
        defaults = {key: entries[0]['version'] for key, entries in languages().items()}
        defaults['nodejs'] = '22'
        lock = {'schema_version': 1, 'release': 'v6.11.1-release',
                'registry': 'registry.example.invalid/rainbond', 'public_base': 'https://buildpack.example.invalid/cnb',
                'sources': {name: {'repository': 'goodrain/' + name, 'commit': '1' * 40}
                            for name in ('pnpm-install', 'pnpm-start', 'nodejs', 'builder')},
                'buildpacks': {name: {'version': '1.2.3', 'image': pinned('docker.io/paketobuildpacks/' + name + ':1.2.3')}
                               for name in ('node-engine', 'nginx', 'java')},
                'base': {name: pinned('docker.io/paketobuildpacks/ubuntu-noble-' + name + ':0.0.73') for name in ('build', 'run')},
                'php': {name: pinned('docker.io/paketobuildpacks/' + name + '-jammy-full:0.1.1') for name in ('builder', 'run')},
                'lifecycle': {'version': '0.21.6', 'image': pinned('docker.io/buildpacksio/lifecycle:0.21.6')},
                'buildkit': {'image': pinned('docker.io/moby/buildkit:v0.35.1'),
                             'latest_available': 'v0.35.1', 'kind_image': KIND_IMAGE},
                'go_version': '1.27.4', 'go_image': pinned('docker.io/library/golang:1.27.4'),
                'tools': {'govulncheck': {'module': 'golang.org/x/vuln/cmd/govulncheck', 'version': 'v1.1.4'}},
                'preparer_sha256': {name: release.sha256(release.HERE / name) for name in PREPARER_FILES},
                'worker_sha256': buildkit_proof.source_hashes(release.HERE.parent.parent),
                'pnpm': {'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128},
                'policy': {'defaults': defaults, 'platform_api': '0.13'}}
        lock['php']['architectures'] = ['amd64']
        lock['snapshot'] = release.snapshot_id(lock)
        lock_path = root / 'lock.json'
        release.write_json(lock_path, lock)
        args = SimpleNamespace(lock=lock_path, work_dir=root / 'work', output=root / 'manifest.json', build_id='unit.1')
        return args, lock

    def _build_mocks(self, result_languages):
        commands = []
        sources = []
        bundles = []
        def ensure_source(source, destination):
            destination.mkdir(parents=True, exist_ok=True)
            sources.append(source['commit'])
            if destination.name == 'builder':
                path = destination / 'builders/builder/builder.toml'
                path.parent.mkdir(parents=True)
                data = {'build': {'image': 'old:1'}, 'run': {'images': [{'image': 'old:1'}]},
                        'lifecycle': {'version': '0.1.0'}, 'stack': {'id': 'old'},
                        'buildpacks': [{'uri': 'docker://docker.io/paketobuildpacks/java:1', 'version': '1'},
                                       {'uri': 'docker://docker.io/rainbond/nodejs:1', 'version': '1'}],
                        'order': [{'group': [{'id': 'paketo-buildpacks/java', 'version': '1'}]},
                                  {'group': [{'id': 'paketo-buildpacks/nodejs', 'version': '1'}]}]}
                path.write_text(release.toml_text(data))
            elif destination.name == 'nodejs':
                names = ['node-engine', 'nginx', 'pnpm-install', 'pnpm-start']
                recipe = {'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '10.0.3'},
                          'order': [{'group': [{'id': ('goodrain/' if name.startswith('pnpm') else 'paketo-buildpacks/') + name,
                                                'version': '1'} for name in names]}]}
                package = {'buildpack': {'uri': '.'}, 'dependencies': [{'uri': 'docker://docker.io/test/' + name + ':1'} for name in names]}
                (destination / 'buildpack.toml').write_text(release.toml_text(recipe))
                (destination / 'package.toml').write_text(release.toml_text(package))
            else:
                recipe = {'buildpack': {'id': 'goodrain/' + destination.name, 'version': '2.3.3'}}
                if destination.name == 'pnpm-install':
                    recipe['metadata'] = {'default-versions': {'pnpm': '10.8.1'}, 'dependencies': [{'id': 'pnpm', 'version': '10.8.1'}]}
                (destination / 'buildpack.toml').write_text(release.toml_text(recipe))
                (destination / 'build.go').write_text(FORK_GO_SOURCE)
        def run(command, **kwargs):
            commands.append([str(item) for item in command])
            if command[:3] == ['go', 'list', '-m']:
                return '{}'
            if command[0] in ('go', 'gofmt', 'govulncheck', 'bash', 'pack', 'docker'):
                return ''
            if command[:2] == ['crane', 'digest']:
                if '--platform' in command:
                    if 'lifecycle:' in command[-1]:
                        return 'sha256:' + ('b' if 'linux/amd64' in command else 'c') * 64
                    return 'sha256:' + 'a' * 64
                raise subprocess.CalledProcessError(1, command, output='', stderr='MANIFEST_UNKNOWN')
            if command[:3] == ['crane', 'index', 'append']:
                return ''
            if command[:2] == ['crane', 'manifest']:
                if kwargs.get('env') and any(name in command[-1] for name in ('ubuntu-noble-builder:', 'builder-jammy-full:')):
                    self.assertTrue(command[-1].endswith('@sha256:' + 'd' * 64), 'anonymous candidate gate must inspect the final labeled image')
                if 'ubuntu-noble-builder:' in command[-1] and not any(arch + '@' in command[-1] for arch in ('amd64', 'arm64')):
                    return json.dumps({'manifests': [{'digest': 'sha256:' + 'a' * 64, 'platform': {'os': 'linux', 'architecture': arch}}
                                                      for arch in ('amd64', 'arm64')]})
                return json.dumps({'schemaVersion': 2, 'config': {}, 'layers': []})
            if command[:2] == ['crane', 'config']:
                architecture = 'arm64' if 'linux/arm64' in command or 'arm64@' in command[-1] or command[-1].endswith('c' * 64) else 'amd64'
                metadata = {'lifecycle': {'apis': {'platform': {'supported': ['0.13']}}}}
                return json.dumps({'os': 'linux', 'architecture': architecture,
                                   'config': {'Labels': {'io.buildpacks.builder.metadata': json.dumps(metadata)}}})
            if command[:2] == ['crane', 'export']:
                machine = 183 if 'linux/arm64' in command else 62
                with tarfile.open(command[-1], 'w') as stream:
                    for name in ('lifecycle', 'launcher'):
                        data = b'\x7fELF\x02\x01\x01' + bytes(11) + machine.to_bytes(2, 'little')
                        member = tarfile.TarInfo('/cnb/lifecycle/' + name)
                        member.size = len(data)
                        stream.addfile(member, io.BytesIO(data))
                return ''
            raise AssertionError('unexpected external command: ' + str(command))
        def extract(archive, root):
            # Actual Pack Builders do not contain a lifecycle.toml descriptor.
            root.mkdir(parents=True, exist_ok=True)
        def bundle(manifest, resources, output, architecture):
            bundles.append(architecture)
            Path(output).write_bytes(('dependencies-' + architecture).encode())
        def archive(images, output):
            for role in ('builder', 'php_builder'):
                self.assertTrue(images[role].endswith('@sha256:' + 'd' * 64))
            for role in ('run', 'php_run'):
                self.assertTrue(images[role].endswith('@sha256:' + 'a' * 64))
            bundles.append('images/all')
            Path(output).write_bytes(b'all image indexes and blobs')
        def package_buildpack(source, target, version, *, expected_id, allowed_dependencies=()):
            expected = 'paketo-buildpacks/nodejs' if source.name == 'nodejs' else 'goodrain/' + source.name
            self.assertEqual(expected_id, expected)
            if source.name == 'nodejs':
                self.assertEqual(set(allowed_dependencies), {
                    'docker://' + pinned('docker.io/paketobuildpacks/' + name + ':1.2.3') for name in ('node-engine', 'nginx')
                } | {'docker://' + pinned(target.rsplit('/nodejs:', 1)[0] + '/' + name + ':' + target.rsplit(':', 1)[1])
                     for name in ('pnpm-install', 'pnpm-start')})
            else:
                self.assertEqual(allowed_dependencies, ())
            if source.name == 'pnpm-install':
                import tomllib
                self.assertEqual((source / 'build.go').read_text(), FORK_GO_SOURCE)
                metadata = tomllib.loads((source / 'buildpack.toml').read_text())['metadata']
                self.assertEqual(metadata['default-versions']['pnpm'], '10.9.1')
                self.assertEqual(metadata['dependencies'], [{'id': 'pnpm', 'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128, 'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]}])
            return pinned(target)
        def label_images(manifest, roots, work, *, lock):
            for role in ('builder', 'php_builder'):
                manifest['images'][role] = manifest['images'][role].split('@')[0].removesuffix('-unlabeled') + '@sha256:' + 'd' * 64
        stack = [patch.object(release, 'label_builder_images', side_effect=label_images),
                 patch.object(release.runtime_vendor, 'validate_selection'),
                 patch.object(release.runtime_vendor, 'stage_pnpm'),
                 patch.object(release, 'ensure_source', ensure_source), patch.object(release, 'run', run),
                 patch.object(release, 'package_buildpack', side_effect=package_buildpack),
                 patch.object(release, 'copy_image', side_effect=lambda source, target, **kwargs: pinned(target)),
                 patch.object(release, 'pin_image', side_effect=pinned),
                 patch.object(release, 'image_architectures', side_effect=lambda image: ['amd64'] if 'jammy-full' in image else ['amd64', 'arm64']),
                 patch.object(release, 'extract_metadata', extract),
                 patch.object(release, 'archive_images', archive),
                 patch.object(inventory, 'inspect_roots', return_value={'schema_version': 1, 'buildpacks': [{'id': 'goodrain/pnpm-install', 'version': '2.3.3-rainbond.fixture', 'arch': arch} for arch in ('amd64', 'arm64')], 'languages': result_languages,
                                                                       'language_architectures': {key: ['amd64'] if key == 'php' else ['amd64', 'arm64'] for key in result_languages},
                                                                       'nginx_buildpack_version': '1.3.8', 'artifacts': [{'id': 'pnpm', 'version': '10.9.1', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.9.1.tgz', 'checksum': 'sha512:' + 'a' * 128, 'sha256': '', 'path': 'pnpm/-/pnpm-10.9.1.tgz', 'architectures': ['amd64', 'arm64'], 'buildpack': 'goodrain/pnpm-install@2.3.3-rainbond.fixture'}]}),
                 patch.object(inventory, 'download_artifacts'), patch.object(inventory, 'bundle_artifacts', bundle)]
        return stack, commands, sources, bundles

    def test_build_keeps_default_series_and_emits_three_complete_package_types(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args, lock = self._build_fixture(root)
            available = languages()
            available['nodejs'].append({'version': '24.1.0', 'default': False})
            patches, commands, sources, bundles = self._build_mocks(available)
            with ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                stack.enter_context(patch.object(release.os, 'getuid', return_value=1001))
                stack.enter_context(patch.object(release.os, 'getgid', return_value=1002))
                stack.enter_context(patch.dict(release.os.environ, {'HOME': '/host-home-placeholder', 'GH_TOKEN': 'host-token-placeholder'}))
                release.build(args)
            result = json.loads(args.output.read_text())
            self.assertEqual(result['worker_sha256'], lock['worker_sha256'])
            for role in ('builder', 'php_builder'):
                self.assertTrue(result['images'][role].endswith('@sha256:' + 'd' * 64))
            self.assertEqual(result['images']['run'].rsplit('@', 1)[1], lock['base']['run'].rsplit('@', 1)[1])
            self.assertEqual(result['images']['php_run'].rsplit('@', 1)[1], lock['php']['run'].rsplit('@', 1)[1])
            self.assertEqual(sources, ['1' * 40] * 4)
            self.assertEqual(bundles, ['amd64', 'arm64', 'images/all'])
            self.assertEqual({(p['architecture'], p['kind']) for p in result['packages']},
                             {('amd64', 'dependencies'), ('arm64', 'dependencies'), ('all', 'images')})
            self.assertEqual([v['version'] for v in result['languages']['nodejs'] if v['default']], ['22.22.0'])
            self.assertIn('/releases/' + lock['snapshot'] + '/dependencies', result['dependency_mirror'])
            exports = [command for command in commands if command[:2] == ['crane', 'export']]
            self.assertEqual(len(exports), 3)
            self.assertNotIn('arm64-php', [Path(command[-1]).stem for command in exports])
            self.assertEqual(result['image_architectures']['php_builder'], ['amd64'])
            self.assertEqual(result['language_architectures']['php'], ['amd64'])
            self.assertEqual({command[command.index('--platform') + 1] for command in exports}, {'linux/amd64', 'linux/arm64'})
            api_checks = [command for command in commands if command[:2] == ['crane', 'config'] and '--platform' in command]
            self.assertEqual(len(api_checks), 3)
            self.assertEqual([command[command.index('--platform') + 1] for command in api_checks],
                             ['linux/amd64', 'linux/amd64', 'linux/arm64'])
            creation = [command for command in commands if command[:3] == ['pack', 'builder', 'create']]
            self.assertEqual(len(creation), 2)
            import tomllib
            for arch, command, digit in zip(('amd64', 'arm64'), creation, ('b', 'c')):
                self.assertEqual(command.count('--target'), 1)
                self.assertEqual(command[command.index('--target') + 1], 'linux/' + arch)
                recipe = tomllib.loads(Path(command[command.index('--config') + 1]).read_text())
                self.assertEqual(recipe['lifecycle']['uri'], 'docker://' + lock['lifecycle']['image'].split('@')[0] + '@sha256:' + digit * 64)
                self.assertTrue(recipe['run']['images'][0]['image'].endswith('@sha256:' + 'a' * 64), 'Builder must bind the unchanged copied Run digest')
            self.assertFalse(any(command[0] == 'gofmt' for command in commands))
            self.assertEqual(len([item for item in result['artifacts'] if item['id'] == 'pnpm']), 1)
            isolated = [command for command in commands if command[:2] == ['docker', 'run']]
            self.assertEqual(len(isolated), 12)
            for command in isolated:
                self.assertIn('--cap-drop=ALL', command)
                self.assertIn('--security-opt=no-new-privileges', command)
                self.assertIn('--read-only', command)
                self.assertEqual(command[command.index('--user') + 1], '1001:1002')
                self.assertEqual(command[command.index('--tmpfs') + 1], '/tmp:rw,exec,nosuid')
                env = [command[index + 1] for index, item in enumerate(command) if item == '-e']
                self.assertEqual(set(env), {'HOME=/tmp/cnb-home', 'GOCACHE=/go/cache', 'GOFLAGS=-mod=readonly', 'GOTOOLCHAIN=local'})
                mounts = [command[index + 1] for index, item in enumerate(command) if item == '-v']
                self.assertEqual(len(mounts), 2)
                self.assertIn(mounts[0], [str(args.work_dir.resolve() / name) + ':/workspace' for name in ('pnpm-install', 'pnpm-start')])
                self.assertIn(mounts[1], [str(args.work_dir.resolve() / (name + '-go-cache')) + ':/go' for name in ('pnpm-install', 'pnpm-start')])
                self.assertNotIn('--privileged', command)
                self.assertNotIn('--env-file', command)
                self.assertNotIn('/var/run/docker.sock', ' '.join(command))
                self.assertNotIn('GH_TOKEN', ' '.join(command))
                self.assertNotIn('/host-home-placeholder', ' '.join(command))
                self.assertNotIn('host-token-placeholder', ' '.join(command))

    def test_images_only_handoff_uses_final_labeled_identities_and_stops_on_label_failure(self):
        from contextlib import ExitStack
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as folder:
                args, _ = self._build_fixture(Path(folder))
                args.images_only = True
                patches, _, _, bundles = self._build_mocks(languages())
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    if fail:
                        stack.enter_context(patch.object(release, 'label_builder_images', side_effect=ValueError('capability label failed')))
                        with self.assertRaisesRegex(ValueError, 'capability label failed'):
                            release.build(args)
                        self.assertFalse(args.output.exists())
                    else:
                        release.build(args)
                        result = json.loads(args.output.read_text())
                        for role in ('builder', 'php_builder'):
                            self.assertTrue(result['images'][role].endswith('@sha256:' + 'd' * 64))
                        self.assertNotIn('packages', result)
                self.assertEqual(bundles, [])

    def test_build_refuses_removed_default_instead_of_moving_node_major(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args, _ = self._build_fixture(root)
            patches, _, _, bundles = self._build_mocks(languages('24.1.0'))
            with ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                with self.assertRaisesRegex(ValueError, 'default|supported'):
                    release.build(args)
            self.assertFalse(args.output.exists())
            self.assertEqual(bundles, [])

    def test_build_rejects_incomplete_or_stale_source_locks_before_external_actions(self):
        for case in ('old-worker', 'stale-worker', 'empty-preparers', 'missing-preparer', 'extra-preparer', 'invalid-preparer'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                args, lock = self._build_fixture(root)
                if case == 'old-worker':
                    lock.pop('worker_sha256')
                elif case == 'stale-worker':
                    lock['worker_sha256'][buildkit_proof.WORKER_FILES[0]] = 'c' * 64
                elif case == 'empty-preparers':
                    lock['preparer_sha256'] = {}
                elif case == 'missing-preparer':
                    lock['preparer_sha256'].pop('buildkit_proof.py')
                elif case == 'extra-preparer':
                    lock['preparer_sha256']['unknown.py'] = 'c' * 64
                else:
                    lock['preparer_sha256']['buildkit_proof.py'] = True
                lock.pop('snapshot')
                lock['snapshot'] = release.snapshot_id(lock)
                release.write_json(args.lock, lock)
                with patch.object(release, 'ensure_source') as source, patch.object(release, 'run') as external:
                    with self.assertRaisesRegex(ValueError, 'worker|prepar|source'):
                        release.build(args)
                source.assert_not_called()
                external.assert_not_called()
                self.assertFalse(args.work_dir.exists())

    def test_preparer_fingerprint_rejects_missing_linked_and_changed_known_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            directory = source_fixture(root / 'repo')
            hashes = {name: release.sha256(directory / name) for name in PREPARER_FILES}
            self.assertEqual(release.preparer_hashes(directory), hashes)
            self.assertTrue(release.verify_preparers(hashes, directory))
            path = directory / 'buildkit_proof.py'
            path.write_text('changed after dependency lock')
            with self.assertRaisesRegex(ValueError, 'prepar|changed'):
                release.verify_preparers(hashes, directory)
            path.unlink()
            with self.assertRaisesRegex(ValueError, 'prepar|missing'):
                release.preparer_hashes(directory)
            outside = root / 'outside.py'
            outside.write_text('linked source')
            path.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'prepar|linked'):
                release.preparer_hashes(directory)

    def test_finalize_platform_and_console_can_be_repeated_without_snapshot_drift(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest_path, _, _, public = manifest_fixture(root)
            repo, console = root / 'repo', root / 'console'
            path = console / 'console/utils/cnb_build.py'
            path.parent.mkdir(parents=True)
            original_console = '# Console PR #2262 removed builder image constants\n'
            path.write_text(original_console)
            args = SimpleNamespace(manifest=manifest_path, repo=repo, console=console)
            release.finalize(args)
            once = manifest_path.read_bytes()
            code = (repo / 'util/constants/cnb_release_generated.go').read_bytes()
            release.finalize(args)
            self.assertEqual(once, manifest_path.read_bytes())
            self.assertEqual(code, (repo / 'util/constants/cnb_release_generated.go').read_bytes())
            result = json.loads(once)
            self.assertEqual(result['console_generated_files'], {})
            self.assertEqual(path.read_text(), original_console)
            with patch.object(inventory, '_safe_open', side_effect=lambda request, **kwargs: self._public_response(public[request.full_url])):
                release.verify_prepared(result, repo, result['release'], console)

    def test_verify_rejects_package_corruption_and_local_source_drift(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, _, public = manifest_fixture(root)
            repo = root / 'repo'
            release.finalize(SimpleNamespace(manifest=path, repo=repo, console=None))
            manifest = json.loads(path.read_text())
            with patch.object(inventory, '_safe_open', return_value=self._public_response(b'tampered')):
                with self.assertRaisesRegex(ValueError, 'checksum|size'):
                    release.verify_prepared(manifest, repo, manifest['release'])
            (repo / 'util/constants/cnb_release_generated.go').write_text('changed after prepare')
            with patch.object(inventory, '_safe_open') as network:
                with self.assertRaisesRegex(ValueError, 'changed|stale'):
                    release.verify_prepared(manifest, repo, manifest['release'])
                network.assert_not_called()

    def test_preparer_capsule_directory_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = source_fixture(root / 'repo')
            moved = root / 'outside-capsule'
            (directory / 'cpython-runtime').rename(moved)
            (directory / 'cpython-runtime').symlink_to(moved, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'linked'):
                release.preparer_hashes(directory)

    def test_prepared_gate_rejects_current_worker_and_preparer_drift_before_http(self):
        for relative in (buildkit_proof.WORKER_FILES[0], 'hack/cnb-release/buildkit_proof.py'):
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                path, _, _, _ = manifest_fixture(root)
                repo = root / 'repo'
                release.finalize(SimpleNamespace(manifest=path, repo=repo, console=None))
                manifest = json.loads(path.read_text())
                (repo / relative).write_text('changed after native acceptance')
                with patch.object(inventory, '_safe_open') as network:
                    with self.assertRaisesRegex(ValueError, 'worker|prepar|source'):
                        release.verify_prepared(manifest, repo, manifest['release'])
                network.assert_not_called()

    def test_ready_publish_and_prepared_gate_reject_unbound_native_proofs_before_side_effects(self):
        for case in ('legacy', 'missing-arm64', 'wrong-image', 'wrong-architecture', 'stale-worker', 'wrong-kind', 'missing-kind'):
            for manifest_only in (False, True):
                with self.subTest(case=case, manifest_only=manifest_only), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    path, work, manifest, _ = manifest_fixture(root)
                    if case == 'legacy':
                        manifest.pop('buildkit_smoke')
                    elif case == 'missing-arm64':
                        manifest['buildkit_smoke'].pop('arm64')
                    elif case == 'wrong-image':
                        manifest['buildkit_smoke']['arm64']['image'] = pinned('registry.example.invalid/other:1')
                    elif case == 'wrong-architecture':
                        manifest['buildkit_smoke']['arm64']['architecture'] = 'amd64'
                    elif case == 'wrong-kind':
                        manifest['buildkit_smoke']['arm64']['kind_image'] = 'docker.io/kindest/node:v1.37.0@sha256:' + 'e' * 64
                    elif case == 'missing-kind':
                        manifest['buildkit_smoke']['arm64'].pop('kind_image')
                    else:
                        manifest['buildkit_smoke']['arm64']['worker_sha256'][buildkit_proof.WORKER_FILES[0]] = 'c' * 64
                    release.write_json(path, manifest)
                    args = SimpleNamespace(manifest=path, work_dir=work, prefix='tos://release-bucket/cnb',
                                           tosutil='tosutil', manifest_only=manifest_only, resources_only=False)
                    with patch.object(release, 'upload_verified') as upload, patch.object(inventory, '_safe_open') as network:
                        with self.assertRaises(ValueError):
                            release.publish(args)
                        upload.assert_not_called()
                        network.assert_not_called()
                        with self.assertRaises(ValueError):
                            release.verify_prepared(manifest, root / 'repo', manifest['release'])
                        network.assert_not_called()

    def test_prepared_gate_rejects_a_self_consistent_kind_proof_for_a_different_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, _, _, _ = manifest_fixture(root)
            repo = root / 'repo'
            release.finalize(SimpleNamespace(manifest=path, repo=repo, console=None))
            manifest = json.loads(path.read_text())
            modern = 'docker.io/kindest/node:v1.37.0@sha256:' + 'e' * 64
            manifest['buildkit']['kind_image'] = modern
            for proof in manifest['buildkit_smoke'].values():
                proof['kind_image'] = modern
            with patch.object(inventory, '_safe_open') as network:
                with self.assertRaisesRegex(ValueError, 'BuildKit|Kind|kind'):
                    release.verify_prepared(manifest, repo, manifest['release'])
            network.assert_not_called()

    def test_publish_validates_all_local_packages_before_any_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, work, manifest, _ = manifest_fixture(root)
            # Damage the last package: earlier valid packages must not be published first.
            (work / 'packages' / manifest['packages'][-1]['name']).write_bytes(b'tampered')
            args = SimpleNamespace(manifest=path, work_dir=work, prefix='tos://release-bucket/cnb', tosutil='tosutil')
            with patch.object(release, 'upload_verified') as upload, patch.object(inventory, '_safe_open') as network:
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    release.publish(args)
                upload.assert_not_called()
                network.assert_not_called()

    def test_publish_writes_readiness_record_last_and_never_on_bad_public_readback(self):
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                path, work, manifest, public = manifest_fixture(root)
                args = SimpleNamespace(manifest=path, work_dir=work, prefix='tos://release-bucket/cnb', tosutil='tosutil')
                def open_public(request, **kwargs):
                    data = b'corrupt' if corrupt else public[request.full_url]
                    return self._public_response(data)
                with patch.object(release, 'upload_verified') as upload, patch.object(inventory, '_safe_open', open_public):
                    if corrupt:
                        with self.assertRaisesRegex(ValueError, 'checksum|match'):
                            release.publish(args)
                    else:
                        release.publish(args)
                destinations = [str(call.args[1]) for call in upload.call_args_list]
                records = [destination for destination in destinations if destination.endswith('/cnb-release.json')]
                if corrupt:
                    self.assertEqual(records, [])
                else:
                    self.assertEqual(len(records), 1)
                    self.assertEqual(destinations[-1], records[0])
                    self.assertIn('/manifests/' + release.sha256(path) + '/', records[0])

    def test_publication_phases_keep_resources_separate_from_ready_record(self):
        for phase in ('resources_only', 'manifest_only'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                path, work, _, public = manifest_fixture(root)
                if phase == 'resources_only':
                    candidate = json.loads(path.read_text())
                    candidate.pop('buildkit_smoke')
                    candidate.pop('smoke_architectures')
                    release.write_json(path, candidate)
                args = SimpleNamespace(manifest=path, work_dir=work, prefix='tos://release-bucket/cnb', tosutil='tosutil',
                                       resources_only=phase == 'resources_only', manifest_only=phase == 'manifest_only')
                def open_public(request, **kwargs):
                    return self._public_response(public[request.full_url])
                with patch.object(release, 'upload_verified') as upload, patch.object(inventory, '_safe_open', open_public):
                    release.publish(args)
                destinations = [str(call.args[1]) for call in upload.call_args_list]
                if phase == 'resources_only':
                    self.assertEqual(len(destinations), 4)
                    self.assertFalse(any(item.endswith('/cnb-release.json') for item in destinations))
                else:
                    self.assertEqual(len(destinations), 1)
                    self.assertTrue(destinations[0].endswith('/cnb-release.json'))

    def test_gate_requires_smoke_success_on_both_architectures(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, _, manifest, _ = manifest_fixture(root)
            manifest['smoke_architectures'] = ['amd64']
            with patch.object(inventory, '_safe_open') as network:
                with self.assertRaisesRegex(ValueError, 'both|architectures'):
                    release.verify_prepared(manifest, root / 'repo', manifest['release'])
                network.assert_not_called()

    def test_offline_image_archive_keeps_the_fixed_inputs_and_actual_architecture_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            images = {name: pinned('registry.example.invalid/rainbond/' + name + ':1')
                      for name in ('builder', 'run', 'php_builder', 'php_run')}
            architectures = {name: (['amd64'] if name == 'php_builder' else ['amd64', 'arm64']) for name in images}
            def package(selected, actual, output, **kwargs):
                self.assertEqual(selected, images)
                self.assertEqual(actual, architectures)
                Path(output).write_bytes(b'verified original multi-architecture OCI bytes')
            output = root / 'images.tar.gz'
            with patch.object(release, 'image_architectures', side_effect=lambda image: architectures[next(name for name,value in images.items() if value == image)]), \
                    patch.object(release.oci_archive, 'archive', side_effect=package) as archive:
                release.archive_images(images, output)
            self.assertEqual(archive.call_count, 1)
            self.assertTrue(output.is_file())

    def test_tos_auth_failure_is_never_treated_as_missing_object(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'artifact'
            source.write_bytes(b'artifact')
            denied = subprocess.CalledProcessError(1, ['tosutil', 'stat'], output='', stderr='AccessDenied: authentication failed')
            with patch.object(release, 'run', side_effect=denied) as command:
                with self.assertRaises(subprocess.CalledProcessError):
                    release.upload_verified(source, 'tos://release-bucket/cnb/file', 'tosutil')
                self.assertEqual(command.call_count, 1)
                self.assertEqual(command.call_args[0][0][1], 'stat')


if __name__ == '__main__':
    unittest.main()

"""Metadata-only SDK binding fixtures; no image execution, downloads or publication."""
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import unittest

import sdk_binding

PUBLIC = 'https://sdk.example.invalid/cnb'
SNAPSHOT = '0123456789abcdef'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode() + b'\n'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pin(name, body):
    return 'registry.example.invalid/cnb/' + name + ':candidate@sha256:' + sha(body)


def archive(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as output:
        for name, body in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            member.mode = 0o644
            output.addfile(member, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


def fixture(*, php=False, alias=False, offline=False):
    images = {'builder': pin('builder', b'finished Builder fixture'),
              'run': pin('run', b'pristine Run fixture')}
    architectures = {name: ['amd64', 'arm64'] for name in images}
    if php:
        images.update(php_builder=pin('php-builder', b'finished PHP Builder fixture'),
                      php_run=pin('php-run', b'pristine PHP Run fixture'))
        architectures.update(php_builder=['amd64'], php_run=['amd64', 'arm64'])
    if alias:
        images['php_builder'] = images['builder'].replace('/builder:', '/php-builder:')
        images['php_run'] = images['run'].replace('/run:', '/php-run:')
        architectures.update(php_builder=['amd64', 'arm64'], php_run=['amd64', 'arm64'])
    artifacts = []
    packages = []
    payloads = {}
    for arch in ('amd64', 'arm64'):
        path = 'sdk/' + arch + '/runtime.tgz'
        body = archive({'bin/runtime': ('controlled SDK ' + arch + '\n').encode()})
        item = {'id': 'jdk', 'version': '17.0.19', 'uri': 'https://upstream.example.invalid/' + path,
                'path': path, 'sha256': sha(body), 'checksum': 'sha256:' + sha(body),
                'architectures': [arch], 'buildpack': 'paketo-buildpacks/bellsoft-liberica@11.10.6'}
        artifacts.append(item)
        name = 'cnb-packages-' + arch + '.tar.gz'
        package_body = archive({path: body, 'manifest.json': canonical({'artifacts': [item]})})
        packages.append({'name': name, 'kind': 'dependencies', 'architecture': arch,
                         'sha256': sha(package_body), 'size': len(package_body),
                         'url': PUBLIC + '/releases/' + SNAPSHOT + '/packages/' + sha(package_body) + '/' + name})
        payloads[path] = body
        payloads[name] = package_body
    if offline:
        body = archive({'oci-layout': b'{"imageLayoutVersion":"1.0.0"}'})
        packages.append({'name': 'cnb-images-all.tar.gz', 'kind': 'images', 'architecture': 'all',
                         'sha256': sha(body), 'size': len(body),
                         'url': PUBLIC + '/releases/' + SNAPSHOT + '/packages/' + sha(body) + '/cnb-images-all.tar.gz'})
    manifest = {'schema_version': 1, 'release': 'v6.13.0-release', 'snapshot': SNAPSHOT,
                'lock_sha256': sha(b'original fixed lock fixture'), 'images': images,
                'image_architectures': architectures, 'artifacts': artifacts, 'packages': packages,
                'buildpacks': [{'id': 'paketo-buildpacks/bellsoft-liberica', 'version': '11.10.6', 'arch': arch}
                              for arch in ('amd64', 'arm64')],
                'languages': {'java': [{'version': '17', 'default': True}]}, 'nginx_buildpack_version': '',
                'dependency_mirror': PUBLIC + '/releases/' + SNAPSHOT + '/dependencies'}
    return manifest, payloads


# capability_id: rainbond.release.cnb-sdk-image-binding
class SDKBindingTests(unittest.TestCase):
    def test_exact_original_manifest_and_one_small_digest_index_are_planned_without_claiming_ready(self):
        manifest, payloads = fixture()
        raw = canonical(manifest)
        result = sdk_binding.build(raw)
        self.assertEqual(result['scope'], 'snapshot-aggregate')
        expected = {'url': PUBLIC + '/releases/' + SNAPSHOT + '/manifests/' + sha(raw) + '/cnb-release.json',
                    'sha256': sha(raw), 'size': len(raw), 'body': raw}
        self.assertEqual(result['manifest'], expected)
        self.assertEqual(len(result['indexes']), 1)
        index = result['indexes'][0]
        checksum = manifest['images']['builder'].split('@')[1]
        self.assertEqual(index['url'], PUBLIC + '/images/sha256/' + checksum[7:] + '/sdk.json')
        self.assertEqual(index['sha256'], sha(index['body']))
        self.assertEqual(index['size'], len(index['body']))
        self.assertEqual(json.loads(index['body']), {
            'schema_version': 1, 'kind': 'rainbond-cnb-snapshot-sdk-binding',
            'builder': {'digest': checksum, 'roles': ['builder'], 'architectures': ['amd64', 'arm64']},
            'snapshot': SNAPSHOT, 'manifestRef': {key: expected[key] for key in ('url', 'sha256', 'size')}})
        self.assertNotIn('ready', result)
        self.assertNotIn('ready', json.loads(index['body']))
        self.assertNotIn('languages', json.loads(index['body']))
        self.assertNotIn('packages', json.loads(index['body']))
        self.assertTrue(all(item['sha256'] == sha(payloads[item['path']]) for item in manifest['artifacts']))
        self.assertTrue(all(item['sha256'] == sha(payloads[item['name']]) for item in manifest['packages']))

    def test_same_digest_formal_aliases_do_not_change_index_bytes_or_original_input(self):
        manifest, _ = fixture(php=True)
        raw = canonical(manifest)
        before = copy.deepcopy(manifest)
        aliases = {role: 'mirror.example.invalid/formal/' + role + ':v1.2.3@' + reference.split('@')[1]
                   for role, reference in manifest['images'].items() if role in ('builder', 'php_builder')}
        self.assertEqual(sdk_binding.build(raw), sdk_binding.build(raw, builder_images=aliases))
        self.assertEqual(manifest, before)
        self.assertEqual(raw, canonical(manifest))
        self.assertEqual(len(sdk_binding.build(raw)['indexes']), 2)
        for row in sdk_binding.build(raw)['indexes']:
            self.assertNotIn(b'v1.2.3', row['body'])

    def test_original_manifest_bytes_are_hashed_without_reserializing_them(self):
        manifest, _ = fixture()
        raw = json.dumps(manifest, indent=2).replace('\n', '\r\n').encode() + b'\r\n'
        result = sdk_binding.build(raw)
        self.assertEqual(result['manifest']['body'], raw)
        self.assertEqual(result['manifest']['sha256'], sha(raw))
        self.assertEqual(json.loads(result['indexes'][0]['body'])['manifestRef']['sha256'], sha(raw))
        self.assertEqual(result, sdk_binding.build(raw))

    def test_two_roles_with_the_same_actual_builder_and_run_identity_share_one_index(self):
        manifest, _ = fixture(alias=True)
        result = sdk_binding.build(canonical(manifest))
        self.assertEqual(len(result['indexes']), 1)
        builder = json.loads(result['indexes'][0]['body'])['builder']
        self.assertEqual(builder['roles'], ['builder', 'php_builder'])
        self.assertEqual(builder['architectures'], ['amd64', 'arm64'])

    def test_duplicate_builder_aliases_reject_different_actual_architectures_or_run_pair(self):
        for mode in ('builder-arch', 'run-digest', 'run-arch'):
            manifest, _ = fixture(alias=True)
            if mode == 'builder-arch': manifest['image_architectures']['php_builder'] = ['amd64']
            elif mode == 'run-digest': manifest['images']['php_run'] = pin('different-run', b'different real Run fixture')
            else: manifest['image_architectures']['php_run'] = ['amd64']
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                sdk_binding.build(canonical(manifest))

    def test_formal_image_override_cannot_change_a_source_root_or_drop_a_role(self):
        manifest, _ = fixture(php=True)
        original = {role: manifest['images'][role] for role in ('builder', 'php_builder')}
        cases = [{**original, 'builder': pin('wrong', b'new unverified root')},
                 {**original, 'builder': 'registry.example.invalid/builder:latest'},
                 {'builder': original['builder']}, {**original, 'unknown': original['builder']}]
        for overrides in cases:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                sdk_binding.build(canonical(manifest), builder_images=overrides)

    def test_complete_sdk_architecture_packages_are_required_even_for_online_manifests(self):
        for mode in ('none', 'missing-arm', 'empty-sha', 'invalid-size', 'duplicate', 'only-images'):
            manifest, _ = fixture(offline=mode == 'only-images')
            if mode == 'none': manifest['packages'] = []
            elif mode == 'missing-arm': manifest['packages'].pop()
            elif mode == 'empty-sha': manifest['packages'][0]['sha256'] = ''
            elif mode == 'invalid-size': manifest['packages'][0]['size'] = True
            elif mode == 'duplicate': manifest['packages'].append(copy.deepcopy(manifest['packages'][0]))
            else: manifest['packages'] = [manifest['packages'][-1]]
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                sdk_binding.build(canonical(manifest))
        manifest, _ = fixture(offline=True)
        self.assertEqual(len(sdk_binding.build(canonical(manifest))['indexes']), 1)

    def test_package_urls_must_be_fixed_snapshot_and_checksum_paths_not_artifacts_or_latest(self):
        manifest, _ = fixture()
        original = manifest['packages'][0]['url']
        cases = ['https://api.github.com/repos/example/repo/actions/artifacts/123/zip',
                 PUBLIC + '/latest/cnb-packages-amd64.tar.gz', original.replace(SNAPSHOT, 'f' * 16),
                 original.replace(manifest['packages'][0]['sha256'], '0' * 64),
                 original.replace('cnb-packages-amd64', 'cnb-packages-arm64')]
        for url in cases:
            altered = copy.deepcopy(manifest)
            altered['packages'][0]['url'] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                sdk_binding.build(canonical(altered))

    def test_unverified_artifacts_missing_pins_or_inconsistent_architecture_scope_are_rejected(self):
        edits = [lambda m: m['artifacts'][0].update(sha256=''),
                 lambda m: m.update(artifacts=[]), lambda m: m['images'].update(run='example/run:latest'),
                 lambda m: m['images'].pop('run'), lambda m: m['image_architectures'].pop('builder'),
                 lambda m: m['image_architectures'].update(builder=['amd64', 'arm64', 's390x']),
                 lambda m: m['image_architectures'].update(run=['amd64']),
                 lambda m: m['image_architectures'].update(builder=['amd64', 'amd64']),
                 lambda m: m.update(lock_sha256=''),
                 lambda m: m.update(dependency_mirror=PUBLIC + '/releases/latest/dependencies')]
        for edit in edits:
            manifest, _ = fixture()
            edit(manifest)
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                sdk_binding.build(canonical(manifest))

    def test_sdk_inventory_and_bundle_architectures_cannot_exceed_actual_builder_scope(self):
        manifest, _ = fixture()
        manifest['image_architectures'] = {role: ['amd64'] for role in manifest['images']}
        with self.assertRaises(ValueError):
            sdk_binding.build(canonical(manifest))
        manifest['artifacts'] = [item for item in manifest['artifacts'] if item['architectures'] == ['amd64']]
        manifest['buildpacks'] = [item for item in manifest['buildpacks'] if item['arch'] == 'amd64']
        manifest['packages'] = [item for item in manifest['packages'] if item['architecture'] == 'amd64']
        result = sdk_binding.build(canonical(manifest))
        self.assertEqual(json.loads(result['indexes'][0]['body'])['builder']['architectures'], ['amd64'])

    def test_invalid_or_duplicate_json_metadata_is_not_accepted(self):
        manifest, _ = fixture()
        for raw in (None, canonical(manifest).decode(), b'[]', b'{broken', b'{"schema_version":1,"schema_version":1}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                sdk_binding.build(raw)


if __name__ == '__main__':
    unittest.main()

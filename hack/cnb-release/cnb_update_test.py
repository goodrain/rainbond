"""Unit tests for the cnb-update scripts; no network, registry or Docker."""
import json
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import build
import catalog
import mirror
import platform_sync
import resolve
import smoke

HERE = Path(__file__).resolve().parent
DIGEST = 'sha256:' + 'a' * 64


def lock():
    return {'sources': {'nodejs': {'repository': 'goodrain/nodejs', 'commit': '1' * 40}},
            'buildpacks': {'node-engine': {'version': '8.13.0', 'image': 'docker.io/paketobuildpacks/node-engine:8.13.0@' + DIGEST}},
            'base': {'build': 'docker.io/paketobuildpacks/ubuntu-noble-build:0.0.170@' + DIGEST,
                     'run': 'docker.io/paketobuildpacks/ubuntu-noble-run:0.0.170@' + DIGEST},
            'pnpm': {'version': '10.34.9', 'uri': 'https://registry.npmjs.org/pnpm/-/pnpm-10.34.9.tgz',
                     'checksum': 'sha512:' + 'b' * 128}}


SAMPLE = {'java': '17', 'nodejs': '24.23.0', 'python': '3.14', 'golang': '1.26', 'dotnet': '10.0', 'php': '8.3'}
DEFAULTS = {**SAMPLE, 'nodejs': '24'}


def languages(**versions):
    return {language: [{'version': value, 'default': False} for value in versions.get(language, [SAMPLE[language]])]
            for language in platform_sync.LANGUAGES}


class ResolveTest(unittest.TestCase):
    # capability_id: rainbond.cnb-release.update-detection
    def test_detect_reports_each_changed_input_and_nothing_when_unchanged(self):
        old = lock()
        self.assertEqual([], resolve.changes(old, json.loads(json.dumps(old))))
        new = lock()
        new['buildpacks']['node-engine'] = {'version': '8.14.0', 'image': 'docker.io/paketobuildpacks/node-engine:8.14.0@' + DIGEST}
        new['sources']['nodejs']['commit'] = '2' * 40
        self.assertEqual(['buildpacks.node-engine: 8.13.0 -> 8.14.0', 'sources.nodejs: ' + '1' * 40 + ' -> ' + '2' * 40],
                         resolve.changes(old, new))
        self.assertEqual(['lifecycle: none -> 0.21.31'], resolve.changes(old, {**old, 'lifecycle': {'version': '0.21.31'}}))
        rebuilt = lock()
        rebuilt['buildpacks']['node-engine']['image'] = 'docker.io/paketobuildpacks/node-engine:8.13.0@sha256:' + 'f' * 64
        rebuilt['base']['run'] = 'docker.io/paketobuildpacks/ubuntu-noble-run:0.0.171@' + DIGEST
        self.assertEqual(['base.run: ubuntu-noble-run:0.0.170@aaaaaaaaaaaa -> ubuntu-noble-run:0.0.171@aaaaaaaaaaaa',
                          'buildpacks.node-engine: 8.13.0 (image digest changed)'], resolve.changes(old, rebuilt))

    def test_snapshot_is_stable_for_key_order(self):
        value = lock()
        self.assertEqual(resolve.snapshot_id(value), resolve.snapshot_id(dict(reversed(list(value.items())))))
        self.assertEqual(resolve.lock_sha256(value)[:16], resolve.snapshot_id(value))

    def test_fork_refs_resolve_to_locked_commits(self):
        policy = {'sources': {'nodejs': {'repository': 'goodrain/nodejs', 'ref': 'main'}}}
        with patch.object(resolve, 'request_json', return_value={'sha': 'c' * 40}) as request:
            self.assertEqual({'nodejs': {'repository': 'goodrain/nodejs', 'commit': 'c' * 40}},
                             resolve.resolve_sources(policy, {'nodejs': 'fix/port'}))
        self.assertTrue(request.call_args.args[0].endswith('/repos/goodrain/nodejs/commits/fix%2Fport'))

    def test_latest_stable_ignores_prereleases(self):
        self.assertEqual('v0.0.170', resolve.latest_stable(['v0.0.9', 'v0.0.170', 'v0.0.171-rc.1', 'latest']))

    def test_buildkit_outside_reviewed_range_needs_a_policy_change(self):
        with patch.object(resolve, 'stable_release', return_value='1.0.0'):
            with self.assertRaisesRegex(ValueError, 'outside the reviewed range'):
                resolve.resolve_buildkit({'minimum_version': '0.35.1', 'maximum_version_exclusive': '1.0.0'})


class BuildTest(unittest.TestCase):
    def test_nodejs_composite_points_at_locked_leaf_images(self):
        recipe = {'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '10.0.3'},
                  'order': [{'group': [{'id': 'paketo-buildpacks/node-engine', 'version': '1'},
                                       {'id': 'goodrain/pnpm-install', 'version': '1'}]}]}
        package = {'buildpack': {'uri': '.'}, 'dependencies': [{'uri': 'docker://docker.io/paketobuildpacks/node-engine:1'},
                                                               {'uri': 'docker://docker.io/rainbond/pnpm-install:1'}]}
        pins = {'node-engine': {'version': '8.13.0', 'image': 'x/node-engine:8.13.0@' + DIGEST},
                'pnpm-install': {'version': '2.3.3-rainbond.abc', 'image': 'r/pnpm-install:t@' + DIGEST}}
        recipe, package = build.rewrite_node(recipe, package, pins, '10.0.3-rainbond.abc')
        self.assertEqual(['8.13.0', '2.3.3-rainbond.abc'], [row['version'] for row in recipe['order'][0]['group']])
        self.assertEqual(['docker://x/node-engine:8.13.0@' + DIGEST, 'docker://r/pnpm-install:t@' + DIGEST],
                         [row['uri'] for row in package['dependencies']])
        del pins['pnpm-install']
        with self.assertRaisesRegex(ValueError, 'unlocked'):
            build.rewrite_node(recipe, package, pins, '1')

    def test_builder_config_pins_base_run_lifecycle_and_buildpacks(self):
        template = {'build': {'image': 'old'}, 'stack': {'id': 'x'}, 'run': {'images': [{'image': 'old'}]},
                    'buildpacks': [{'uri': 'docker://docker.io/rainbond/nodejs:10', 'version': '10'}],
                    'order': [{'group': [{'id': 'paketo-buildpacks/nodejs', 'version': '10'}]}]}
        pins = {'nodejs': {'version': '10.0.3-rainbond.abc', 'image': 'r/nodejs:t@' + DIGEST}}
        config = build.builder_config(template, lock(), pins, 'r/ubuntu-noble-run:t@' + DIGEST, 'l@' + DIGEST)
        self.assertNotIn('stack', config)
        self.assertEqual(lock()['base']['build'], config['build']['image'])
        self.assertEqual([{'image': 'r/ubuntu-noble-run:t@' + DIGEST}], config['run']['images'])
        self.assertEqual({'uri': 'docker://l@' + DIGEST}, config['lifecycle'])
        self.assertEqual('docker://r/nodejs:t@' + DIGEST, config['buildpacks'][0]['uri'])
        self.assertEqual(tomllib.loads(build.toml_text(config)), config)

    def test_pnpm_metadata_is_pinned_to_the_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'buildpack.toml'
            path.write_text('[buildpack]\nid = "goodrain/pnpm-install"\nversion = "2.3.3"\n'
                            '[metadata.default-versions]\npnpm = "10.0.0"\n'
                            '[[metadata.dependencies]]\nid = "pnpm"\nversion = "10.0.0"\n')
            build.configure_pnpm(directory, lock()['pnpm'])
            document = tomllib.loads(path.read_text())
            self.assertEqual('10.34.9', document['metadata']['default-versions']['pnpm'])
            self.assertEqual(lock()['pnpm']['checksum'], document['metadata']['dependencies'][0]['checksum'])
            path.write_text('[buildpack]\nid = "goodrain/pnpm-install"\n')
            with self.assertRaisesRegex(ValueError, 'pnpm dependency'):
                build.configure_pnpm(directory, lock()['pnpm'])

    def test_stage_copies_declared_files_and_relative_links_only(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as staging:
            source, staging = Path(source), Path(staging)
            (source / 'linux/amd64/bin').mkdir(parents=True)
            (source / 'linux/amd64/bin/run').write_text('binary')
            (source / 'linux/amd64/bin/build').symlink_to('run')
            (source / 'secret.txt').write_text('no')
            (source / 'buildpack.toml').write_text('[buildpack]\nid = "x"\nversion = "1"\n'
                                                    '[metadata]\ninclude-files = ["buildpack.toml", "linux/amd64/bin/*"]\n')
            build.stage_buildpack(source, staging, '1-rainbond.abc')
            self.assertEqual('run', str((staging / 'linux/amd64/bin/build').readlink()))
            self.assertFalse((staging / 'secret.txt').exists())
            self.assertEqual('1-rainbond.abc', tomllib.loads((staging / 'buildpack.toml').read_text())['buildpack']['version'])


class CatalogTest(unittest.TestCase):
    # capability_id: rainbond.cnb-release.catalog-generation
    def test_versions_respect_minimums_and_policy_defaults(self):
        inspected = languages(nodejs=['20.20.2', '22.23.5', '24.22.3', '24.23.0'], java=['8', '17', '21'])
        defaults = DEFAULTS
        selected = catalog.select_versions(inspected, defaults, {'nodejs': '22'})
        self.assertEqual([('22.23.5', False), ('24.22.3', False), ('24.23.0', True)],
                         [(row['version'], row['default']) for row in selected['nodejs']])
        self.assertEqual(['17'], [row['version'] for row in selected['java'] if row['default']])
        with self.assertRaisesRegex(ValueError, 'java: default 11 is not offered'):
            catalog.select_versions(inspected, {**defaults, 'java': '11'}, {})

    def test_catalog_is_valid_for_the_go_generator(self):
        value = lock()
        images = {role: f'registry.cn-hangzhou.aliyuncs.com/goodrain/{role}:t@{DIGEST}' for role in catalog.ROLES}
        pnpm = {'id': 'pnpm', 'version': '10.34.9', 'uri': value['pnpm']['uri'], 'path': 'pnpm/-/pnpm-10.34.9.tgz',
                'architectures': ['amd64', 'arm64'], 'sha256': '', 'checksum': value['pnpm']['checksum'], 'buildpack': 'p@1'}
        inspected = {'languages': languages(), 'nginx_buildpack_version': '1.3.10', 'artifacts': [pnpm],
                     'language_architectures': {language: ['amd64'] if language == 'php' else ['amd64', 'arm64']
                                                for language in platform_sync.LANGUAGES}}
        architectures = {role: ['amd64'] if role == 'php_builder' else ['amd64', 'arm64'] for role in catalog.ROLES}
        policy = {'defaults': DEFAULTS,
                  'public_base': 'https://buildpack.rainbond.com/cnb/'}
        result = catalog.build_catalog(value, images, inspected, architectures, policy, 'v0.0.0-release')
        self.assertEqual(resolve.lock_sha256(value), result['lock_sha256'])
        self.assertEqual(value, result['inputs'])
        self.assertNotIn('manifest_sha256', result)
        self.assertEqual(f'https://buildpack.rainbond.com/cnb/releases/{resolve.snapshot_id(value)}/dependencies',
                         result['dependency_mirror'])
        self.assertRegex(platform_sync.generate_files(result)[platform_sync.GENERATED_PATH],
                         r'CNBReleaseManifestSHA256\s*= "' + platform_sync.catalog_sha256(result) + '"')
        inspected['artifacts'] = []
        with self.assertRaisesRegex(ValueError, 'pnpm'):
            catalog.build_catalog(value, images, inspected, architectures, policy, 'v0.0.0-release')

    def test_only_buildpack_and_order_metadata_is_extracted(self):
        def member(name, kind=tarfile.REGTYPE):
            info = tarfile.TarInfo(name)
            info.type = kind
            return info
        self.assertIsNotNone(catalog.metadata_member(member('cnb/buildpacks/paketo_node/8.13.0/buildpack.toml')))
        self.assertIsNotNone(catalog.metadata_member(member('/cnb/order.toml')))
        for ignored in (member('cnb/buildpacks/x/1/bin/build'), member('../cnb/order.toml'),
                        member('cnb/buildpacks/x/1/buildpack.toml', tarfile.SYMTYPE), member('etc/passwd')):
            self.assertIsNone(catalog.metadata_member(ignored))

    def test_report_highlights_removed_versions_and_scan_counts(self):
        old = json.loads((HERE / 'cnb-catalog.json').read_text())
        new = json.loads(json.dumps(old))
        new['languages']['nodejs'] = [row for row in new['languages']['nodejs'] if not row['version'].startswith('22.')]
        new['languages']['nodejs'].append({'version': '26.15.0', 'default': False})
        new['inputs']['lifecycle']['version'] = '0.21.31'
        new['snapshot'] = '0123456789abcdef'
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory / 'old.json').write_text(json.dumps(old))
            (directory / 'new.json').write_text(json.dumps(new))
            scans = directory / 'trivy'
            scans.mkdir()
            (scans / 'builder-amd64.json').write_text(json.dumps({'Results': [{'Vulnerabilities': [
                {'Severity': 'HIGH', 'FixedVersion': '1.2'}, {'Severity': 'CRITICAL'}, {'Severity': 'LOW'}]}]}))
            catalog.main(['report', '--old', str(directory / 'old.json'), '--new', str(directory / 'new.json'),
                          '--trivy-dir', str(scans), '--output', str(directory / 'body.md')])
            body = (directory / 'body.md').read_text()
        self.assertIn('| nodejs | added 26.15.0; **REMOVED 22.23.4, 22.23.5** |', body)
        self.assertIn('retired in the UI', body)
        self.assertIn('- lifecycle: 0.21.30 -> 0.21.31', body)
        self.assertIn('| builder-amd64 | 1 | 1 | 1 |', body)
        self.assertNotIn('| java |', body)


class MirrorTest(unittest.TestCase):
    def test_present_objects_are_skipped_and_missing_ones_uploaded(self):
        artifact = {'path': 'nodejs/node-v24.tar.gz', 'uri': 'https://nodejs.org/dist/node-v24.tar.gz'}
        args = type('Args', (), {'prefix': 'tos://bucket/cnb/', 'tosutil': 'tosutil', 'tosutil_config': 'conf'})
        self.assertEqual('tos://bucket/cnb/releases/abc/dependencies/nodejs/node-v24.tar.gz',
                         mirror.destination(args.prefix, 'abc', artifact))
        with patch.object(mirror, 'exists', return_value=True), patch.object(mirror, 'download') as download:
            self.assertEqual('present', mirror.mirror_one(artifact, args, 'abc', '/tmp'))
            download.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / 'file'
            local.write_text('x')
            with patch.object(mirror, 'exists', return_value=False), patch.object(mirror, 'download', return_value=local), \
                    patch.object(mirror.subprocess, 'run') as upload:
                self.assertEqual('uploaded', mirror.mirror_one(artifact, args, 'abc', directory))
            self.assertEqual(['tosutil', 'cp', str(local), 'tos://bucket/cnb/releases/abc/dependencies/nodejs/node-v24.tar.gz',
                              '-conf=conf'], upload.call_args.args[0])
            self.assertFalse(local.exists())


class SmokeTest(unittest.TestCase):
    # capability_id: rainbond.release.cnb-smoke
    def test_fixtures_follow_catalog_architectures_and_defaults(self):
        value = json.loads((HERE / 'cnb-catalog.json').read_text())
        amd64 = smoke.select_fixtures(value, 'amd64')
        arm64 = smoke.select_fixtures(value, 'arm64')
        self.assertEqual({'java', 'go', 'python', 'dotnet', 'php', 'npm', 'pnpm', 'yarn', 'nginx'}, set(amd64))
        self.assertEqual(set(amd64) - {'php'}, set(arm64))
        self.assertEqual({'BP_JVM_VERSION': '17'}, amd64['java'][1])
        self.assertEqual('24.23.0', amd64['pnpm'][1]['BP_NODE_VERSION'])

    def test_build_uses_the_language_builder_and_dependency_mirror(self):
        value = json.loads((HERE / 'cnb-catalog.json').read_text())
        files, env = smoke.select_fixtures(value, 'amd64')['php']
        with patch.object(smoke.subprocess, 'run') as execute, patch.object(smoke, 'verify_http') as http:
            smoke.smoke(value, 'amd64', 'php', files, env)
        command = execute.call_args_list[0].args[0]
        self.assertEqual(value['images']['php_builder'], command[command.index('--builder') + 1])
        self.assertEqual(value['images']['php_run'], command[command.index('--run-image') + 1])
        self.assertIn('BP_DEPENDENCY_MIRROR=' + value['dependency_mirror'], command)
        http.assert_called_once_with('cnb-smoke-php:amd64', 'amd64')


if __name__ == '__main__':
    unittest.main()

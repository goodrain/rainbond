import hashlib
import io
import json
import tarfile
import tempfile
import subprocess
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import release


# capability_id: rainbond.release.cnb-snapshot
class SnapshotTests(unittest.TestCase):
    def test_stable_versions_exclude_prerelease_and_floating_tags(self):
        self.assertEqual(release.latest_stable(['latest', '2', 'v2.4.0', '2.5.0-rc.1', '2.3.9']), 'v2.4.0')
        with self.assertRaises(ValueError):
            release.latest_stable(['latest', '1.0.0-rc.1'])

    def test_snapshot_id_is_order_independent_and_changes_with_dependencies(self):
        self.assertEqual(release.snapshot_id({'a': 1, 'b': 2}), release.snapshot_id({'b': 2, 'a': 1}))
        self.assertNotEqual(release.snapshot_id({'a': 1}), release.snapshot_id({'a': 2}))

    def test_defaults_keep_same_release_line_and_never_fallback_to_another_major(self):
        languages = {'nodejs': [{'version': '22.1.0'}, {'version': '22.2.0'}, {'version': '24.1.0'}]}
        self.assertEqual(release.apply_defaults(languages, {'nodejs': '22.0.0'})['nodejs'], [
            {'version': '22.1.0', 'default': False}, {'version': '22.2.0', 'default': True}, {'version': '24.1.0', 'default': False}])
        with self.assertRaisesRegex(ValueError, 'default'):
            release.apply_defaults({'java': [{'version': '21'}]}, {'java': '17'})

    def test_toml_roundtrip_preserves_order_and_versions(self):
        import tomllib
        document = {'buildpack': {'id': 'goodrain/pnpm-start', 'version': '1.2.3'},
                    'order': [{'group': [{'id': 'a/b', 'version': '2.0.0', 'optional': True}]}],
                    'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]}
        self.assertEqual(tomllib.loads(release.toml_text(document)), document)

    def test_archive_extraction_only_reads_buildpack_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'image.tar'
            with tarfile.open(archive, 'w') as out:
                for name in ['cnb/buildpacks/a/1.0/buildpack.toml', '../../outside', 'usr/bin/tool']:
                    data = b'api = "0.7"\n'
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    out.addfile(entry, io.BytesIO(data))
            with self.assertRaises(ValueError):
                release.extract_metadata(archive, Path(tmp) / 'root')
            self.assertFalse((Path(tmp) / 'outside').exists())

    def test_rewrite_node_preserves_custom_pnpm_orders_and_pins_dependencies(self):
        recipe = {'buildpack': {'id': 'paketo-buildpacks/nodejs', 'version': '1.0.0'},
                  'order': [{'group': [{'id': 'goodrain/pnpm-install', 'version': '1.0.0'}]}]}
        package = {'buildpack': {'uri': 'build/buildpack.tgz'}, 'dependencies': [{'uri': 'docker://docker.io/rainbond/pnpm-install:1.0.0'}]}
        pin = 'docker.io/test/pnpm-install:2.0.0@sha256:' + 'a' * 64
        result, config = release.rewrite_node(recipe, package, {'pnpm-install': {'version': '2.0.0', 'image': pin}}, '1.0.0-rb.1')
        self.assertEqual(result['order'][0]['group'][0]['id'], 'goodrain/pnpm-install')
        self.assertEqual(result['order'][0]['group'][0]['version'], '2.0.0')
        self.assertEqual(config['dependencies'][0]['uri'], 'docker://' + pin)
        self.assertEqual(config['buildpack']['uri'], '.')

    def test_manifest_gate_rejects_missing_packages_and_tampered_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'recipe').write_text('fixed')
            manifest = {'schema_version': 1, 'release': 'v6.10.0-release', 'snapshot': '123456789abcdef0',
                        'sources': {}, 'images': {}, 'languages': {}, 'nginx_buildpack_version': '1.3.8',
                        'generated_files': {'recipe': hashlib.sha256(b'fixed').hexdigest()}, 'packages': []}
            with self.assertRaisesRegex(ValueError, 'packages'):
                release.verify_prepared(manifest, root, 'v6.10.0-release')

    def test_upload_reuses_identical_objects_but_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'artifact'
            source.write_bytes(b'new')
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                if args[1] == 'stat':
                    return '{}'
                if args[1] == 'cp' and args[2].startswith('tos://'):
                    Path(args[3]).write_bytes(b'old')
                return ''
            with patch.object(release, 'run', run):
                with self.assertRaisesRegex(ValueError, 'overwrite'):
                    release.upload_verified(source, 'tos://test/releases/abc/file', 'tosutil')
            self.assertFalse(any(c[1] == 'cp' and c[2] == str(source) for c in calls))

    def test_tos_stat_http404_formats_allow_new_object_upload_and_readback(self):
        formats = [
            'Error: Http status [404]',
            'Error: Http status code [404]',
            'tos: unexpected status code error: StatusCode=404, ExpectedCodes=[200]',
            'tos.UnexpectedStatusCodeError{StatusCode:404, ExpectedCodes:[200]}',
            'HTTP/1.1 404 Not Found',
            'StatusCode=404, Code=NoSuchKey',
        ]
        for message in formats:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'artifact'
                source.write_bytes(b'verified content')
                calls = []
                def command(args):
                    calls.append(args)
                    if args[1] == 'stat':
                        raise subprocess.CalledProcessError(6, args, output=message, stderr=None)
                    if args[1] == 'cp' and str(args[2]).startswith('tos://'):
                        Path(args[3]).write_bytes(source.read_bytes())
                    return ''
                with patch.object(release, 'run', command):
                    release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')
                self.assertEqual([args[1] for args in calls], ['stat', 'cp', 'cp'])
                self.assertEqual(calls[1][2], source)
                self.assertEqual(calls[1][3], calls[2][2])

    def test_tos_stat_failure_never_guesses_absence_from_exit_code_or_url(self):
        failures = [
            (6, '', ''),
            (6, 'command failed', ''),
            (6, 'Http status [403]', ''),
            (6, 'StatusCode=503, Code=ServiceUnavailable', ''),
            (6, 'StatusCode=404, Code=NoSuchBucket', ''),
            (6, 'StatusCode=404, Code=AccessDenied', ''),
            (6, 'StatusCode=404\nHttp status [403]', ''),
            (6, 'connection refused https://example.invalid/StatusCode=404', ''),
            (6, 'connection refused https://example.invalid/?StatusCode=404', ''),
            (6, 'AccessDenied: tos://bucket/NoSuchKey', ''),
            (6, 'Http status [4040]', ''),
            (5, 'configuration initialization failed', 'StatusCode=404'),
        ]
        for code, stdout, stderr in failures:
            with self.subTest(code=code, stdout=stdout, stderr=stderr), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'artifact'
                source.write_bytes(b'artifact')
                error = subprocess.CalledProcessError(code, ['tosutil', 'stat'], output=stdout, stderr=stderr)
                with patch.object(release, 'run', side_effect=error) as command:
                    with self.assertRaises(subprocess.CalledProcessError):
                        release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')
                self.assertEqual(command.call_count, 1)

    def test_tos_new_object_upload_still_rejects_bad_readback(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'artifact'
            source.write_bytes(b'expected')
            def command(args):
                if args[1] == 'stat':
                    raise subprocess.CalledProcessError(6, args, output='', stderr='StatusCode=404')
                if args[1] == 'cp' and str(args[2]).startswith('tos://'):
                    Path(args[3]).write_bytes(b'corrupted')
                return ''
            with patch.object(release, 'run', command):
                with self.assertRaisesRegex(ValueError, 'readback checksum'):
                    release.upload_verified(source, 'tos://test/releases/snapshot/file', 'tosutil')

    def test_cli_dispatches_readonly_and_preparation_phases_without_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'release.json'
            manifest.write_text('{}')
            cases = [
                ('resolve', ['--release', 'v6.10.0-release', '--registry', 'example.com/rainbond', '--public-base', 'https://example.com/cnb', '--output', str(manifest)]),
                ('build', ['--lock', str(manifest), '--work-dir', tmp, '--output', str(manifest), '--build-id', '123.1']),
                ('finalize', ['--manifest', str(manifest), '--repo', tmp]),
                ('summary', ['--manifest', str(manifest), '--output', str(manifest)]),
                ('publish', ['--manifest', str(manifest), '--work-dir', tmp, '--prefix', 'tos://bucket/cnb', '--tosutil', 'tosutil', '--resources-only']),
                ('verify', ['--manifest', str(manifest), '--repo', tmp, '--release', 'v6.10.0-release'])]
            for command, options in cases:
                target = 'verify_prepared' if command == 'verify' else command
                with self.subTest(command=command), patch.object(release, target) as called, patch('sys.argv', ['release.py', command, *options]):
                    release.main()
                    called.assert_called_once()
            with patch.object(release, 'resolve', side_effect=ValueError('bad release')), patch('sys.argv', ['release.py', 'resolve', *cases[0][1]]), patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    release.main()

    def test_summary_explains_removed_versions_and_application_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = {'release': 'v6.10.0-release', 'snapshot': 'a' * 16, 'nginx_buildpack_version': '1.3.8',
                       'languages': {'java': [{'version': '17', 'default': True}, {'version': '21', 'default': False}]}}
            release.write_json(root / 'current.json', current)
            release.write_json(root / 'previous.json', {'languages': {'java': [{'version': '13', 'default': True}]}})
            release.summary(SimpleNamespace(manifest=root / 'current.json', previous=root / 'previous.json', output=root / 'summary.md'))
            output = (root / 'summary.md').read_text()
            self.assertIn('| java | 17, 21 | 17, 21 | 13 | 17 |', output)
            self.assertIn('rebuild and deployment', output)

    def test_external_commands_keep_arguments_separate_and_surface_failure(self):
        with patch('release.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='result\n', stderr='')) as command:
            self.assertEqual(release.run(['tool', 'one argument']), 'result')
            self.assertEqual(command.call_args.args[0], ['tool', 'one argument'])
        with patch('release.subprocess.run', return_value=SimpleNamespace(returncode=1, stdout='', stderr='failure')):
            with self.assertRaises(subprocess.CalledProcessError):
                release.run(['tool'])
        with patch.dict(os.environ, {}, clear=True), patch('release.urllib.request.urlopen', return_value=io.BytesIO(b'{"ok":true}')):
            self.assertEqual(release.request_json('https://api.github.com/repos/goodrain/test'), {'ok': True})


if __name__ == '__main__':
    unittest.main()

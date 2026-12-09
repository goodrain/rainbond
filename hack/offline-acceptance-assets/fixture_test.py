"""Real package resolution and rejection tests; no public network required."""
import contextlib
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

import fixture_server
import cold_build


# capability_id: rainbond.offline-assets.internal-dependency-fixtures
class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'mirror'
        fixture_server.prepare(self.root)

    @contextlib.contextmanager
    def server(self):
        server = fixture_server.server(self.root, '127.0.0.1', 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def assert_http_service(self, output, language):
        app = output / 'app'
        commands = {'npm': ['node', 'index.js'], 'pip': [__import__('sys').executable, '-s', 'main.py'],
                    'go': [str(app / 'probe')], 'nuget': ['dotnet', str(app / 'bin/Release/net8.0/probe.dll')]}
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        environment = {'PATH': os.environ['PATH'], 'HOME': str(output / 'home'), 'PORT': str(port),
                       'PYTHONPATH': str(app / 'dependencies')}
        process = subprocess.Popen(commands[language], cwd=app, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                try:
                    with urlopen('http://127.0.0.1:' + str(port), timeout=1) as response:
                        self.assertEqual(response.read().decode(), fixture_server.MARKER)
                    return
                except OSError:
                    time.sleep(0.1)
            self.fail('fixture HTTP service did not become ready')
        finally:
            process.terminate()
            process.wait(timeout=10)

    def test_deterministic_packages_are_locked(self):
        another = Path(self.temp.name) / 'another'
        fixture_server.prepare(another)
        self.assertEqual((self.root / 'fixture-lock.json').read_bytes(),
                         (another / 'fixture-lock.json').read_bytes())
        lock = fixture_server.verify(self.root)
        self.assertEqual(set(lock['languages']), {'npm', 'pip', 'go', 'maven', 'nuget', 'composer'})
        self.assertGreater(len(lock['files']), 10)

    def test_corruption_and_unlisted_bytes_are_not_served(self):
        with self.server() as base:
            with urlopen(base + '/nuget/index.json') as response:
                self.assertIn(b'PackageBaseAddress', response.read())
            for path in ['/unknown', '/../fixture-lock.json', '/fixture-lock.json', '/npm/']:
                with self.assertRaises(HTTPError) as error:
                    urlopen(base + path)
                error.exception.close()
            package = self.root / 'npm/offline-fixture-1.0.0.tgz'
            package.write_bytes(b'corrupt')
            with self.assertRaises(HTTPError) as error:
                urlopen(base + '/npm/offline-fixture-1.0.0.tgz')
            error.exception.close()
        with self.assertRaises(ValueError):
            fixture_server.verify(self.root)

    def test_internal_composer_and_nuget_metadata(self):
        with self.server() as base:
            with urlopen(base + '/composer/packages.json') as response:
                metadata = json.loads(response.read())
            package = metadata['packages']['offline/fixture']['1.0.0']
            self.assertEqual(package['dist']['url'], base + '/composer/dist/offline-fixture-1.0.0.zip')
            with urlopen(package['dist']['url']) as response:
                self.assertEqual(__import__('hashlib').sha1(response.read()).hexdigest(), package['dist']['shasum'])
            with urlopen(base + '/nuget/flat/offlinefixture/index.json') as response:
                self.assertEqual(json.loads(response.read())['versions'], ['1.0.0'])

    def test_maven_producer_locks_captured_plugin_graph(self):
        def execute(command, **kwargs):
            repository = Path(next(item.split('=', 1)[1] for item in command if item.startswith('-Dmaven.repo.local=')))
            plugin = repository / 'org/apache/maven/plugins/probe/1.0/probe-1.0.jar'
            plugin.parent.mkdir(parents=True)
            plugin.write_bytes(b'captured-original-jar')
            plugin.with_suffix('.pom').write_bytes(b'<project/>')
            self.assertEqual(Path(kwargs['env']['HOME']).name, 'home')
        with mock.patch('fixture_server.subprocess.run', side_effect=execute):
            fixture_server.hydrate_maven(self.root)
        lock = fixture_server.verify(self.root)
        self.assertTrue(lock['maven_plugins_ready'])
        self.assertIn('maven/org/apache/maven/plugins/probe/1.0/probe-1.0.jar', lock['files'])
        self.assertEqual(lock['maven_origin'], 'https://repo.maven.apache.org/maven2/')

    def test_symlink_and_traversal_locks_rejected(self):
        path = self.root / 'npm/offline-fixture-1.0.0.tgz'
        path.unlink()
        path.symlink_to('/dev/null')
        with self.assertRaises(ValueError):
            fixture_server.verify(self.root)
        path.unlink()
        lock = json.loads((self.root / 'fixture-lock.json').read_bytes())
        lock['files']['../escape'] = lock['files'].pop('npm/offline-fixture-1.0.0.tgz')
        (self.root / 'fixture-lock.json').write_text(json.dumps(lock))
        with self.assertRaises(ValueError):
            fixture_server.verify(self.root)

    def test_fresh_output_and_internal_origin_required(self):
        for url in ['https://registry.npmjs.org', 'http://user:pass@127.0.0.1', 'http://127.0.0.1?x=y']:
            with self.assertRaises(ValueError):
                cold_build.build(self.root, 'npm', url, Path(self.temp.name) / 'invalid')
        with self.assertRaises(ValueError):
            cold_build.build(self.root, 'npm', 'http://127.0.0.1:1', self.root)

    def test_missing_maven_inventory_blocks_cold_build(self):
        with self.server() as base:
            with self.assertRaisesRegex(ValueError, 'Maven plugin'):
                cold_build.build(self.root, 'maven', base, Path(self.temp.name) / 'maven-run')

    def test_npm_and_pip_real_cold_builds(self):
        for language, tool in [('npm', 'npm'), ('pip', 'python3')]:
            if not shutil.which(tool):
                self.skipTest(tool + ' unavailable')
            with self.server() as base:
                result = cold_build.build(self.root, language, base, Path(self.temp.name) / (language + '-run'))
            self.assertEqual(result['output'], fixture_server.MARKER)
            self.assert_http_service(Path(self.temp.name) / (language + '-run'), language)
            self.assertTrue(result['fresh_caches'])
            self.assertFalse(result['egress_isolation_verified'])
            self.assertEqual(result['fixture_lock_sha256'], fixture_server.file_sha(self.root / 'fixture-lock.json'))

    def test_dotnet_framework_is_validated_before_output(self):
        with self.assertRaises(ValueError):
            cold_build.build(self.root, 'nuget', 'http://127.0.0.1:1', Path(self.temp.name) / 'invalid-framework', dotnet_framework='../oops')

    def test_nuget_real_cold_build(self):
        if not shutil.which('dotnet'):
            self.skipTest('dotnet unavailable')
        with self.server() as base:
            result = cold_build.build(self.root, 'nuget', base, Path(self.temp.name) / 'nuget-run')
        self.assertEqual(result['output'], fixture_server.MARKER)
        self.assert_http_service(Path(self.temp.name) / 'nuget-run', 'nuget')

    def test_go_real_proxy_cold_build(self):
        if not shutil.which('go'):
            self.skipTest('Go unavailable')
        with self.server() as base:
            result = cold_build.build(self.root, 'go', base, Path(self.temp.name) / 'go-run')
        self.assertEqual(result['output'], fixture_server.MARKER)
        self.assert_http_service(Path(self.temp.name) / 'go-run', 'go')

    def test_pip_cannot_inherit_public_extra_index_configuration(self):
        def command(_command, _cwd, environment):
            self.assertEqual(environment['PIP_CONFIG_FILE'], os.devnull)
            self.assertNotIn('PIP_EXTRA_INDEX_URL', environment)
            return fixture_server.MARKER
        with mock.patch('cold_build.run', side_effect=command):
            cold_build.build(self.root, 'pip', 'http://127.0.0.1:1', Path(self.temp.name) / 'pip-isolated')

    def test_real_command_failure_and_unknown_language_rejected(self):
        with self.assertRaisesRegex(ValueError, 'fixture command failed'):
            cold_build.run([__import__('sys').executable, '-c', 'raise SystemExit(3)'], self.root, {'PATH': os.environ['PATH']})
        with self.assertRaisesRegex(ValueError, 'unsupported'):
            cold_build.build(self.root, 'unknown', 'http://127.0.0.1:1', Path(self.temp.name) / 'unknown')

    def test_failed_command_cannot_emit_receipt(self):
        output = Path(self.temp.name) / 'failed'
        with self.server() as base:
            with mock.patch('cold_build.subprocess.run', side_effect=RuntimeError('failed')):
                with self.assertRaises(RuntimeError):
                    cold_build.build(self.root, 'npm', base, output)
        self.assertFalse((output / 'build-receipt.json').exists())


if __name__ == '__main__':
    unittest.main()

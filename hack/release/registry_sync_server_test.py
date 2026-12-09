"""Exercise the restricted SSH entry point without network or real credentials."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("registry_sync_server", Path(__file__).with_name("registry_sync_server.py"))
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)


class RegistrySyncServerTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.scripts = self.root / "trusted"
        self.scripts.mkdir()
        self.observed = self.root / "observed.json"
        self.install_script()

    def tearDown(self):
        self.directory.cleanup()

    def install_script(self, body=None):
        if body is None:
            body = '''import json, os, pathlib, stat, sys
folder = pathlib.Path(os.environ['DOCKER_CONFIG'])
path = folder / 'config.json'
(pathlib.Path(os.environ['RUNNER_TEMP']) / 'cached-layer').write_bytes(b'fixture')
record = {'args': sys.argv[1:], 'work': os.environ['RUNNER_TEMP'],
          'auth_file': str(path), 'auth_mode': stat.S_IMODE(path.stat().st_mode),
          'directory_mode': stat.S_IMODE(folder.stat().st_mode),
          'work_mode': stat.S_IMODE(pathlib.Path(os.environ['RUNNER_TEMP']).stat().st_mode),
          'auth_count': len(json.loads(path.read_text())['auths']),
          'retry': os.environ['RETRY_TIMEOUT'], 'upload': os.environ['SYNC_UPLOAD_TIMEOUT'],
          'injected': 'BASH_ENV' in os.environ}
pathlib.Path(OBSERVED).write_text(json.dumps(record))
args = sys.argv[1:]
source, target = args[-2:]
print('Downloading ' + source + ' to the runner', flush=True)
print('Uploading cached layers to ' + target, flush=True)
print(path.read_text(), flush=True)
print(path.read_text(), file=sys.stderr, flush=True)
print('Verified ' + target + '@' + source.rsplit('@', 1)[1], flush=True)
'''
        body = "OBSERVED = " + repr(str(self.observed)) + "\n" + body
        (self.scripts / "sync-image.sh").write_text("#!/usr/bin/env bash\npython3 - \"$@\" <<'SCRIPT'\n" + body + "SCRIPT\n")
        (self.scripts / "retry.sh").write_text("#!/usr/bin/env bash\nexit 0\n")

    def request(self):
        auth = base64.b64encode(("fixture:" + secrets.token_hex(16)).encode()).decode()
        return {'protocol': 1, 'source': 'docker.io/rainbond/rbd-api@sha256:' + 'a' * 64,
                'target': 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:v6.13.0-amd64',
                'index_only': False,
                'auths': {'https://index.docker.io/v1/': {'auth': auth},
                          'registry.cn-hangzhou.aliyuncs.com': {'auth': auth}},
                'script_sha256': {name: __import__('hashlib').sha256((self.scripts / name).read_bytes()).hexdigest()
                                  for name in ('sync-image.sh', 'retry.sh')}}

    def call(self, value=None, raw=None, command='rainbond-registry-sync-v1', total_timeout=10):
        value = value or self.request()
        output = io.StringIO()
        result = server.serve(io.BytesIO(raw if raw is not None else json.dumps(value).encode()), output,
                              {'SSH_ORIGINAL_COMMAND': command, 'BASH_ENV': '/untrusted'},
                              script_dir=self.scripts, total_timeout=total_timeout)
        return result, output.getvalue()

    # capability_id: rainbond.release.registry-sync-server
    def test_only_pinned_sync_runs_with_private_ephemeral_auth_and_safe_output(self):
        request = self.request()
        status, output = self.call(request)
        self.assertEqual(status, 0, output)
        record = json.loads(self.observed.read_text())
        self.assertEqual(record['args'], [request['source'], request['target']])
        self.assertEqual((record['auth_mode'], record['directory_mode'], record['work_mode']), (0o600, 0o700, 0o700))
        self.assertEqual((record['retry'], record['upload']), ('5m', '20m'))
        self.assertFalse(record['injected'])
        self.assertFalse(Path(record['work']).exists())
        self.assertFalse(Path(record['auth_file']).exists())
        stages = [json.loads(line)['stage'] for line in output.splitlines()]
        self.assertEqual(stages, ['started', 'download', 'upload', 'verified'])
        self.assertTrue(all(json.loads(line)['elapsed_seconds'] >= 0 for line in output.splitlines()))
        for row in request['auths'].values():
            self.assertNotIn(row['auth'], output)
            self.assertNotIn(base64.b64decode(row['auth']).decode(), output)

    def test_root_owned_skopeo_wrapper_precedes_system_clients(self):
        binary = self.scripts / 'bin'
        binary.mkdir()
        marker = self.root / 'trusted-client-used'
        wrapper = binary / 'skopeo'
        wrapper.write_text('#!/bin/bash\ntouch ' + shlex.quote(str(marker)) + '\n')
        wrapper.chmod(0o755)
        self.install_script("import subprocess\nsubprocess.run(['skopeo'], check=True)\n")
        status, output = self.call()
        self.assertEqual(status, 0, output)
        self.assertTrue(marker.exists())

    def test_only_fixed_registry_retry_warning_is_exposed(self):
        self.install_script("import sys\nprint('::warning::Registry command failed (exit 124, attempt 1/3)', file=sys.stderr)\nprint('private diagnostic', file=sys.stderr)\nsys.exit(42)\n")
        status, output = self.call()
        self.assertEqual(status, 42)
        rows = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([row['stage'] for row in rows], ['started', 'retry', 'failed'])
        self.assertEqual((rows[1]['exit_code'], rows[1]['attempt']), (124, 1))
        self.assertNotIn('private diagnostic', output)

    def test_term_allows_descendant_wrapper_cleanup_before_kill(self):
        marker = self.root / 'wrapper-term-cleaned'
        exit_marker = self.root / 'wrapper-exit-cleaned'
        ready = self.root / 'wrapper-ready.json'
        wrapper = self.scripts / 'wrapper.sh'
        wrapper.write_text('#!/bin/bash\ntrap ' + shlex.quote('sleep 0.2; touch ' + shlex.quote(str(marker)) + '; exit 0') + ' TERM\n'
                           + 'trap ' + shlex.quote('touch ' + shlex.quote(str(exit_marker))) + ' EXIT\n'
                           + 'python3 -c ' + shlex.quote("import json,os,pathlib; pathlib.Path(" + repr(str(ready)) + ").write_text(json.dumps({'work':os.environ['RUNNER_TEMP']}))") + '\n'
                           + 'sleep 30\n')
        (self.scripts / 'sync-image.sh').write_text('#!/bin/bash\nbash ' + shlex.quote(str(wrapper)) + ' &\nwait\n')
        status, output = self.call(total_timeout=0.3)
        self.assertEqual(status, 124, output)
        self.assertTrue(marker.exists(), 'TERM cleanup was killed before it could finish')
        self.assertTrue(exit_marker.exists(), 'EXIT cleanup did not execute')
        self.assertFalse(Path(json.loads(ready.read_text())['work']).exists())

    def test_index_only_uses_metadata_budget_and_propagates_child_exit_status(self):
        request = self.request()
        request.update(index_only=True, retry_timeout='12s', upload_timeout='3m')
        status, output = self.call(request)
        self.assertEqual(status, 0, output)
        record = json.loads(self.observed.read_text())
        self.assertEqual(record['args'][0], '--index-only')
        self.assertEqual((record['retry'], record['upload']), ('12s', '12s'))
        self.install_script("import sys\nsys.exit(42)\n")
        status, output = self.call()
        self.assertEqual(status, 42)
        self.assertEqual(json.loads(output.splitlines()[-1])['stage'], 'failed')
        self.assertNotIn('Traceback', output)

    def test_invalid_namespace_digest_auth_timeouts_and_fields_never_spawn(self):
        mutations = [
            {'source': 'docker.io/other/rbd-api@sha256:' + 'a' * 64},
            {'source': 'docker.io/rainbond/rbd-api:latest'},
            {'source': 'docker.io/rainbond/../rbd-api@sha256:' + 'a' * 64},
            {'target': 'registry.cn-hangzhou.aliyuncs.com/other/rbd-api:v1'},
            {'target': 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:v1'},
            {'target': 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:v1;id'},
            {'target': 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:-bad'},
            {'index_only': 1}, {'protocol': True}, {'command': 'id'}, {'script': 'id'},
            {'retry_timeout': '0s'}, {'retry_timeout': '1201s'}, {'upload_timeout': '21m'},
            {'upload_timeout': '20m;id'}, {'upload_timeout': 1200},
            {'auths': {'other.example': {'auth': 'invalid'}}},
            {'auths': {'registry.cn-hangzhou.aliyuncs.com': {'auth': 'invalid'}}},
            {'auths': {'registry.cn-hangzhou.aliyuncs.com': {'auth': base64.b64encode(b'no-colon').decode()}}},
            {'auths': {'registry.cn-hangzhou.aliyuncs.com': {'auth': base64.b64encode(b':empty-user').decode()}}},
            {'auths': {'registry.cn-hangzhou.aliyuncs.com': {'auth': base64.b64encode(b'u:p\n').decode()}}},
            {'auths': {'registry.cn-hangzhou.aliyuncs.com': {'auth': 'dTpw', 'credsStore': 'evil'}}},
            {'script_sha256': {'sync-image.sh': 'a' * 64, 'retry.sh': 'a' * 64}},
        ]
        with mock.patch.object(server.subprocess, 'Popen') as spawn:
            for mutation in mutations:
                with self.subTest(fields=list(mutation)):
                    request = self.request()
                    request.update(mutation)
                    status, output = self.call(request)
                    self.assertEqual(status, 2)
                    self.assertEqual(json.loads(output)['stage'], 'failed')
            spawn.assert_not_called()

    def test_oversized_duplicate_json_wrong_command_and_script_drift_are_rejected(self):
        for raw in (b' ' * (1024 * 1024 + 1), b'{', b'{"protocol":1,"protocol":1}'):
            self.assertEqual(self.call(raw=raw)[0], 2)
        self.assertEqual(self.call(command='bash -c id')[0], 2)
        request = self.request()
        (self.scripts / 'retry.sh').write_text('# changed\n')
        self.assertEqual(self.call(request)[0], 2)
        request = self.request()
        (self.scripts / 'retry.sh').unlink()
        (self.scripts / 'retry.sh').symlink_to(self.scripts / 'sync-image.sh')
        self.assertEqual(self.call(request)[0], 2)

    def delayed_script(self):
        ready = self.root / 'ready.json'
        escaped = self.root / 'escaped'
        self.install_script('''import json, os, pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, '-c', "import pathlib,time; time.sleep(1.2); pathlib.Path(" + repr(ESCAPED) + ").touch()"])
pathlib.Path(READY).write_text(json.dumps({'work': os.environ['RUNNER_TEMP']}))
time.sleep(30)
'''.replace('ESCAPED', repr(str(escaped))).replace('READY', repr(str(ready))))
        return ready, escaped

    def test_term_resistant_descendant_is_killed_after_cleanup_grace(self):
        ready = self.root / 'resistant-ready.json'
        escaped = self.root / 'resistant-escaped'
        self.install_script("import json,os,pathlib,signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                            + "pathlib.Path(" + repr(str(ready)) + ").write_text(json.dumps({'work':os.environ['RUNNER_TEMP']}))\n"
                            + "time.sleep(3.8)\npathlib.Path(" + repr(str(escaped)) + ").touch()\ntime.sleep(30)\n")
        status, output = self.call(total_timeout=0.3)
        self.assertEqual(status, 124, output)
        self.assertFalse(Path(json.loads(ready.read_text())['work']).exists())
        time.sleep(0.7)
        self.assertFalse(escaped.exists(), 'TERM-resistant transfer outlived the kill deadline')

    def test_total_deadline_kills_process_group_and_removes_credentials(self):
        ready, escaped = self.delayed_script()
        status, output = self.call(total_timeout=0.3)
        self.assertEqual(status, 124, output)
        self.assertFalse(Path(json.loads(ready.read_text())['work']).exists())
        time.sleep(1.3)
        self.assertFalse(escaped.exists())

    def start_cli(self):
        ready, escaped = self.delayed_script()
        entry = self.scripts / 'registry_sync_server.py'
        entry.write_bytes(Path(server.__file__).read_bytes())
        proc = subprocess.Popen([sys.executable, str(entry)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env={**os.environ, 'SSH_ORIGINAL_COMMAND': 'rainbond-registry-sync-v1'})
        proc.stdin.write(json.dumps(self.request()).encode())
        proc.stdin.close()
        proc.stdin = None
        deadline = time.monotonic() + 5
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), 'restricted entry did not start its trusted child')
        return proc, ready, escaped

    def test_sigterm_kills_child_group_and_cleans_auth(self):
        proc, ready, escaped = self.start_cli()
        proc.send_signal(signal.SIGTERM)
        output, error = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 143, (output, error))
        self.assertFalse(Path(json.loads(ready.read_text())['work']).exists())
        time.sleep(1.3)
        self.assertFalse(escaped.exists())

    def test_ssh_stdout_disconnect_kills_child_group_and_cleans_auth(self):
        proc, ready, escaped = self.start_cli()
        proc.stdout.close()
        proc.stdout = None
        _, error = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 141, error)
        self.assertFalse(Path(json.loads(ready.read_text())['work']).exists())
        time.sleep(1.3)
        self.assertFalse(escaped.exists())


if __name__ == '__main__':
    unittest.main()

"""Check the relay transport contract without external credentials or SSH access."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import signal
import time
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('sync-image-ssh.sh')
SOURCE = 'docker.io/rainbond/rbd-api@sha256:' + 'a' * 64
TARGET = 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:relay-test-amd64'


class SyncImageSSHTest(unittest.TestCase):
    def run_client(self, changes=None, args=None, status=0, auth=True, cancel=False):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            docker = root / 'docker'
            docker.mkdir()
            credential = base64.b64encode(b'fixture:fixture').decode()
            (docker / 'config.json').write_text(json.dumps({'auths': {
                **({'registry.cn-hangzhou.aliyuncs.com': {'auth': credential}} if auth else {}),
                'https://index.docker.io/v1/': {'auth': credential},
                'unrelated.example': {'auth': credential},
            }}))
            client = root / 'ssh'
            client.write_text('''#!/usr/bin/env python3
import json, os, pathlib, stat, sys, time
args = sys.argv[1:]
key = pathlib.Path(args[args.index('-i') + 1])
known = pathlib.Path(next(a.split('=', 1)[1] for a in args if a.startswith('UserKnownHostsFile=')))
body = sys.stdin.read()
request = json.loads(body) if body else None
pathlib.Path(os.environ['FAKE_LOG']).write_text(json.dumps({
    'args': args, 'request': request,
    'key_mode': stat.S_IMODE(key.stat().st_mode),
    'known_mode': stat.S_IMODE(known.stat().st_mode),
    'key_path': str(key), 'known_path': str(known),
    'key_in_env': 'REGISTRY_SYNC_SSH_KEY' in os.environ, 'pid': os.getpid(),
    'acr_in_env': 'REGISTRY_SYNC_ACR_PASSWORD' in os.environ or 'REGISTRY_SYNC_ACR_USERNAME' in os.environ,
}))
if os.environ.get('FAKE_HANG') == '1': time.sleep(30)
sys.exit(int(os.environ['FAKE_EXIT']))
''')
            client.chmod(0o755)
            env = {**os.environ, 'PATH': folder + os.pathsep + os.environ['PATH'],
                   'RUNNER_TEMP': folder, 'DOCKER_CONFIG': str(docker),
                   'REGISTRY_SYNC_SSH_HOST': 'relay.example', 'REGISTRY_SYNC_SSH_PORT': '52115',
                   'REGISTRY_SYNC_SSH_USER': 'relay', 'REGISTRY_SYNC_SSH_KEY': 'fixture-private-material',
                   'REGISTRY_SYNC_SSH_KNOWN_HOSTS': 'fixture-pinned-host',
                   'FAKE_LOG': str(root / 'request'), 'FAKE_EXIT': str(status)}
            env.pop('RETRY_TIMEOUT', None)
            env.pop('SYNC_UPLOAD_TIMEOUT', None)
            env.update(changes or {})
            command = ['bash', str(SCRIPT), *(args or [SOURCE, TARGET])]
            if cancel:
                env['FAKE_HANG'] = '1'
                process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 5
                    while not (root / 'request').exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue((root / 'request').exists())
                    process.send_signal(signal.SIGTERM)
                    stdout, stderr = process.communicate(timeout=5)
                    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
            else:
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            record = json.loads((root / 'request').read_text()) if (root / 'request').exists() else None
            cleaned = not list(root.glob('registry-ssh.*'))
            return result, record, cleaned

    # capability_id: rainbond.release.registry-sync-ssh-transport
    def test_credentials_use_stdin_and_host_identity_is_pinned(self):
        result, record, cleaned = self.run_client()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(record['args'][-1], 'rainbond-registry-sync-v1')
        self.assertIn('StrictHostKeyChecking=yes', record['args'])
        self.assertIn('BatchMode=yes', record['args'])
        self.assertIn('IdentitiesOnly=yes', record['args'])
        self.assertIn('PasswordAuthentication=no', record['args'])
        self.assertEqual(record['key_mode'], 0o600)
        self.assertEqual(record['known_mode'], 0o600)
        self.assertFalse(record['key_in_env'])
        request = record['request']
        self.assertEqual(request['source'], SOURCE)
        self.assertEqual(request['target'], TARGET)
        self.assertNotIn('unrelated.example', request['auths'])
        self.assertEqual(request['retry_timeout'], '5m')
        self.assertEqual(request['upload_timeout'], '20m')
        for name in ('sync-image.sh', 'retry.sh'):
            self.assertEqual(request['script_sha256'][name], hashlib.sha256(SCRIPT.with_name(name).read_bytes()).hexdigest())
        self.assertNotIn('fixture-private-material', result.stdout + result.stderr)
        self.assertNotIn('fixture:fixture', ' '.join(record['args']))
        self.assertTrue(cleaned)

    def test_offline_aliyun_credentials_need_no_runner_registry_login(self):
        result, record, cleaned = self.run_client({
            'REGISTRY_SYNC_ACR_USERNAME': 'fixture-user',
            'REGISTRY_SYNC_ACR_PASSWORD': 'fixture-pass'}, auth=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        encoded = record['request']['auths']['registry.cn-hangzhou.aliyuncs.com']['auth']
        self.assertEqual(base64.b64decode(encoded), b'fixture-user:fixture-pass')
        self.assertFalse(record['acr_in_env'])
        self.assertNotIn('fixture-pass', result.stdout + result.stderr)
        self.assertTrue(cleaned)

    def test_partial_offline_aliyun_credentials_fail_closed(self):
        result, _, cleaned = self.run_client({'REGISTRY_SYNC_ACR_USERNAME': 'fixture-user'})
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(cleaned)

    def test_index_and_explicit_timeout_overrides_are_preserved(self):
        result, record, _ = self.run_client({'RETRY_TIMEOUT': '10m'}, ['--index-only', SOURCE, TARGET])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(record['request']['index_only'])
        self.assertEqual(record['request']['retry_timeout'], '10m')
        self.assertEqual(record['request']['upload_timeout'], '10m')

    def test_invalid_connection_values_fail_before_ssh(self):
        for changes in ({'REGISTRY_SYNC_SSH_HOST': '-oProxyCommand=unsafe'},
                        {'REGISTRY_SYNC_SSH_USER': 'relay;id'},
                        {'REGISTRY_SYNC_SSH_PORT': '0'}, {'REGISTRY_SYNC_SSH_PORT': '65536'},
                        {'REGISTRY_SYNC_SSH_PORT': '22 -oBad'}, {'REGISTRY_SYNC_SSH_KEY': ''}):
            with self.subTest(changes=changes):
                result, record, cleaned = self.run_client(changes)
                self.assertNotEqual(result.returncode, 0)
                self.assertIsNone(record)
                self.assertTrue(cleaned)

    def test_ssh_failure_is_propagated_and_private_files_are_cleaned(self):
        result, _, cleaned = self.run_client(status=42)
        self.assertEqual(result.returncode, 42)
        self.assertTrue(cleaned)

    def test_cancelling_only_transport_parent_stops_ssh_and_removes_private_files(self):
        result, record, cleaned = self.run_client(cancel=True)
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertTrue(cleaned)
        with self.assertRaises(ProcessLookupError):
            os.kill(record['pid'], 0)

    def test_missing_registry_authentication_fails_without_exposing_credentials(self):
        result, _, cleaned = self.run_client(auth=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(base64.b64encode(b'fixture:fixture').decode(), result.stdout + result.stderr)
        self.assertTrue(cleaned)


if __name__ == '__main__':
    unittest.main()

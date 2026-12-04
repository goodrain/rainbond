import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import runtime_acceptance as acceptance
import check_python_runtime as check

CONFIG = 'sha256:' + 'a' * 64
GOOD = {'python': '3.14.10', 'pip': '26.3', 'msgpack': '1.2.4', 'urllib3': '2.8.0',
        'ensurepip': '26.3', 'venv': True, 'offline_wheel_install': True, 'msgpack_roundtrip': True}


class RuntimeAcceptanceTests(unittest.TestCase):
    def test_real_local_wheel_has_complete_hashed_record(self):
        import base64, csv, hashlib, io
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, 'fixture.whl'); check.wheel(path)
            with zipfile.ZipFile(path) as archive:
                rows = list(csv.reader(io.StringIO(archive.read('cnb_runtime_fixture-1.0.dist-info/RECORD').decode())))
                self.assertEqual(len(rows), 4)
                for name, digest, size in rows[:-1]:
                    data = archive.read(name)
                    self.assertEqual(int(size), len(data))
                    self.assertEqual(digest, 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode())
                self.assertEqual(rows[-1][1:], ['', ''])

    def execute(self, values=None, default='cnb-smoke'):
        calls = []
        def command(argv, timeout=300):
            calls.append(argv)
            if argv[1:3] == ['image', 'inspect']:
                return json.dumps([{'Id': CONFIG, 'Os': 'linux', 'Architecture': 'amd64'}])
            if '--entrypoint' in argv: return json.dumps(values or GOOD)
            return default
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory, 'check.py'); script.write_text('print("fixture")\n')
            with patch.object(acceptance, 'checked', side_effect=command):
                result = acceptance.run(CONFIG, 'amd64', script, '3.14')
        return result, calls

    def test_native_scanned_config_runs_isolated_cli_and_unchanged_default_process(self):
        result, calls = self.execute()
        self.assertEqual(set(result['runtime_checks']), acceptance.CHECKS)
        self.assertTrue(all(result['runtime_checks'].values()))
        runs = calls[1:]
        self.assertEqual(len(runs), 2)
        for command in runs:
            self.assertIn(CONFIG, command)
            self.assertEqual(command[command.index('--network') + 1], 'none')
            self.assertNotIn('/var/run/docker.sock', ' '.join(command))
            self.assertNotIn('DOCKER_CONFIG', ' '.join(command))
        self.assertEqual(runs[0][-4:], [CONFIG, '--', 'python', '/tmp/cnb_runtime_check.py'])
        self.assertEqual(runs[1][-1], CONFIG)

    def test_old_nested_versions_or_failed_original_application_remain_blocking(self):
        for key, value in [('pip', '26.2.2'), ('msgpack', '1.1.2'), ('urllib3', '2.7.0'),
                           ('ensurepip', '26.2.2'), ('venv', False), ('python', '3.13.12')]:
            with self.subTest(key=key):
                changed = {**GOOD, key: value}
                with self.assertRaises(ValueError): self.execute(changed)
        with self.assertRaises(ValueError): self.execute(default='some other output')


if __name__ == '__main__': unittest.main()

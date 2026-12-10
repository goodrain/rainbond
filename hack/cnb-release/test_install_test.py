"""Installer entry uses the independently defined ROI up/addon configuration flags."""
# capability_id: rainbond.cnb-release.offline-install-cli
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class OfflineInstallCLITests(unittest.TestCase):
    def test_install_and_sourcebuild_keep_their_real_cli_flags_and_config_argument(self):
        for action, expected in [('install', ['up', '--mode', 'offline', '--file']),
                                 ('sourcebuild', ['addon', 'sourcebuild', '--config'])]:
            with self.subTest(action=action), tempfile.TemporaryDirectory() as d:
                root = Path(d).resolve(); log = root / 'argv.jsonl'
                shutil.copyfile(Path(__file__).parent / 'test-install.sh', root / 'test-install.sh')
                stub = '''#!/usr/bin/env python3
import json, os, sys
with open(os.environ['ROI_ARGUMENT_TRACE'], 'a') as output:
    output.write(json.dumps([os.path.basename(sys.argv[0]), *sys.argv[1:]]) + '\\n')
if os.path.basename(sys.argv[0]) == 'roi':
    valid = sys.argv[1:5] == ['up', '--mode', 'offline', '--file'] or sys.argv[1:4] == ['addon', 'sourcebuild', '--config']
    raise SystemExit(0 if valid else 2)
'''
                for name in ('verify-cnb', 'roi'):
                    path = root / name; path.write_text(stub); path.chmod(0o755)
                config = 'cluster config.yaml'
                result = subprocess.run(['sh', str(root / 'test-install.sh'), action, config],
                    env={**os.environ, 'ROI_ARGUMENT_TRACE': str(log)}, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                rows = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual(rows, [['verify-cnb', '--bundle', str(root)],
                    ['verify-cnb', '--check-config', str(root), config], ['roi', *expected, config]])


if __name__ == '__main__': unittest.main()

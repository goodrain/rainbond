import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('private_preparer', Path(__file__).with_name('prepare_private.py'))
preparer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preparer)


class PrivateBoundaryTests(unittest.TestCase):
    def test_missing_read_scope_fails_without_fetch_or_user_prompt(self):
        env = {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
               'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'RUNNER_TEMP': '/private/tmp'}
        with patch.dict(os.environ, env, clear=True), patch('sys.argv', ['prepare_private.py', 'prepare']), patch.object(preparer.subprocess, 'run') as call:
            with self.assertRaisesRegex(SystemExit, 'configured CROSS_REPO_RELEASE_TOKEN is missing'):
                preparer.main()
            call.assert_not_called()

    def test_non_hosted_or_wrong_repo_cannot_read_private_source(self):
        with patch.dict(os.environ, {}, clear=True), patch('sys.argv', ['prepare_private.py', 'prepare']), patch.object(preparer.subprocess, 'run') as call:
            with self.assertRaisesRegex(SystemExit, 'dedicated official hosted job'):
                preparer.main()
            call.assert_not_called()


if __name__ == '__main__':
    unittest.main()

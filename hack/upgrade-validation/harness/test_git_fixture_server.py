import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
import http.server

from git_fixture_server import backend_environment, handler


class FixtureTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        work = self.root / 'work'
        work.mkdir()
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='fixture', GIT_COMMITTER_NAME='fixture',
                        GIT_AUTHOR_EMAIL='fixture@example.invalid', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=work, env=self.env, stderr=subprocess.PIPE, text=True).strip()
        git('init', '--initial-branch=main')
        (work / 'README').write_text('public generated fixture\n')
        git('add', '.')
        git('commit', '-m', 'test: add public fixture')
        self.commit = git('rev-parse', 'HEAD')
        git('tag', 'upgrade-fixture-v1')
        git('clone', '--bare', str(work), str(self.root / 'source.git'))
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler(self.root))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)

    def test_real_shallow_git_clone_of_tag_preserves_commit(self):
        destination = self.root / 'clone'
        subprocess.run(['git', 'clone', '--depth', '1', '--branch', 'upgrade-fixture-v1',
                        self.url + '/source.git', str(destination)], env=self.env, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        actual = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=destination, text=True).strip()
        self.assertEqual(actual, self.commit)

    def test_receive_pack_and_path_escape_are_not_exposed(self):
        for path in ['/source.git/info/refs?service=git-receive-pack', '/source.git/%2e%2e/private']:
            with self.assertRaises(HTTPError) as error:
                urlopen(self.url + path, timeout=5)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()

    def test_cgi_does_not_inherit_cross_repository_authorization(self):
        with patch.dict(os.environ, {'CROSS_REPO_RELEASE_TOKEN': '$CROSS_REPO_RELEASE_TOKEN'}):
            env = backend_environment(self.root, '/source.git/info/refs?service=git-upload-pack',
                                      'GET', {}, '127.0.0.1', 9080)
        self.assertNotIn('CROSS_REPO_RELEASE_TOKEN', env)


if __name__ == '__main__':
    unittest.main()

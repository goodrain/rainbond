"""Python 3.8-compatible exact prefix/suffix behavior; public local fixtures only."""
import base64
from contextlib import contextmanager
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import client_config
import remote_storage


class LegacyString(str):
    def removesuffix(self, *args):
        raise AssertionError('Python 3.9 str API used')
    def removeprefix(self, *args):
        raise AssertionError('Python 3.9 str API used')
    def __getitem__(self, key):
        return type(self)(super().__getitem__(key))


class ClientConfigCompatibilityTests(unittest.TestCase):
    def test_readonly_removes_only_one_exact_matching_manifest_suffix(self):
        public='https://public.example.com/cnb'
        suffix='/releases/'+'1'*16+'/dependencies'
        for mirror,expected in ((public+suffix,public),(public+suffix+suffix,public+suffix),
                                (public+suffix+'-extra',public+suffix+'-extra'),
                                (public+'/dependencies',public+'/dependencies')):
            with self.subTest(mirror=mirror),patch.object(client_config,'verify_anchor',return_value={'verified':True}) as verify:
                url=expected+'/tool/v1.tgz'
                result=client_config.verify_readonly({},dict(dependency_mirror=LegacyString(mirror),snapshot='1'*16),
                    dict(resources=[dict(disposition='reuse',source_url=url)]))
                self.assertEqual(result,{'verified':True})
                self.assertEqual(verify.call_args.args,({},expected,url))

    def test_anchor_removes_one_leading_slash_and_keeps_target_and_path_checks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve();public='https://public.example.com/cnb'
            raw=b'public test fixture configuration'
            profile=dict(client_path=str(root/'public-client'),client_sha256='2'*64,tos_prefix='tos://public-test/cnb',
                         tos_config_b64=base64.b64encode(raw).decode(),tos_config_sha256=hashlib.sha256(raw).hexdigest())
            memory_values=[];commands=[]
            @contextmanager
            def memory(config):
                memory_values.append(config)
                yield '/public-fixture-memory-config'
            def runner(argv,**kwargs):
                commands.append((argv,kwargs))
                return SimpleNamespace(returncode=0)
            with patch.object(client_config,'exact_client',return_value=64) as client:
                result=client_config.verify_anchor(profile,public,LegacyString(public+'/one/two'),runner=runner,memory_factory=memory)
                self.assertTrue(result['stat_succeeded'])
                self.assertEqual(commands[0][0][1:3],['stat','tos://public-test/cnb/one/two'])
                self.assertEqual(memory_values[0],bytearray(len(raw)))
                for suffix in ('//one/two','/../outside','/%2foutside','/'):
                    before=client.call_count
                    with self.subTest(suffix=suffix),self.assertRaises(remote_storage.Failure):
                        client_config.verify_anchor(profile,public,LegacyString(public+suffix),runner=runner,memory_factory=memory)
                    self.assertEqual(client.call_count,before,'invalid paths must stop before client/config use')
                self.assertEqual(len(commands),1)

if __name__=='__main__':unittest.main()

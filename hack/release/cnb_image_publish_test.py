"""Registry publication transport tests; only local fake executables are run."""
import copy
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cnb_image_publish as publish


class PublicationTransportTests(unittest.TestCase):
    # capability_id: rainbond.release.cnb-pair-publication-transport
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name).resolve();self.bin=self.root/'bin';self.bin.mkdir()
        self.log=self.root/'calls.jsonl'
        fake='''#!@PYTHON@
import json,os,sys,time
from pathlib import Path
args=sys.argv[1:]
with Path(@LOG@).open('a')as log:log.write(json.dumps({'tool':Path(sys.argv[0]).name,'args':args,'keys':sorted(os.environ),'config':os.environ.get('DOCKER_CONFIG'),'home':os.environ.get('HOME')})+'\\n')
if Path(sys.argv[0]).name=='docker':
 data=sys.stdin.read()
 if '--password-stdin'not in args or not data:sys.exit(91)
 if @AUTHFAIL@:print('unit-secret-marker',file=sys.stderr);sys.exit(2)
 sys.exit(0)
if args[-1].endswith(':typed-miss')or args[-1].endswith(':typed-bad'):
 print('MANIFEST_UNKNOWN: manifest unknown',file=sys.stderr)
 if '--verbose'in args:
  code=404 if args[-1].endswith(':typed-miss')else 500
  tag=args[-1].rsplit(':',1)[-1]
  print('<-- '+str(code)+' https://registry-1.docker.io/v2/rainbond/ubuntu-noble-builder/manifests/'+tag+' (1ms)',file=sys.stderr)
 sys.exit(1)
if 'huge' in args[-1]:sys.stdout.write('x'*4096);sys.exit(0)
if 'slow' in args[-1]:time.sleep(10);sys.exit(0)
if 'missing' in args[-1]:print('GET https://fixture.example/v2/x/manifests/missing: MANIFEST_UNKNOWN: manifest unknown; status code 404 Not Found',file=sys.stderr);sys.exit(1)
if 'denied' in args[-1]:print('UNAUTHORIZED: unit-secret-marker status code 401',file=sys.stderr);sys.exit(1)
if 'unknown' in args[-1]:print('unit-secret-marker not found',file=sys.stderr);sys.exit(1)
if args[0]=='copy':sys.exit(0)
print('{"schemaVersion":2,"fixture":true}')
'''
        self.fake_template=fake
        self.write_tools()
        self.env={'PATH':str(self.bin)+os.pathsep+os.environ['PATH'],'HOME':'/user/home-not-allowed',
            'GH_TOKEN':'unit-secret-marker','SSH_AUTH_SOCK':'/user/ssh-not-allowed',
            'HTTP_PROXY':'http://unit-secret-marker@proxy.invalid','DOCKER_CONFIG':'/user/config-not-allowed',
            'DOCKER_USERNAME':'unit-hub-user','DOCKER_PASSWORD':'unit-hub-value',
            'DOMESTIC_DOCKER_USERNAME':'unit-domestic-user','DOMESTIC_DOCKER_PASSWORD':'unit-domestic-value'}

    def write_tools(self,auth_fail=False):
        body=self.fake_template.replace('@PYTHON@',sys.executable).replace('@LOG@',repr(str(self.log))).replace('@AUTHFAIL@',repr(auth_fail))
        for name in ('crane','docker'):
            path=self.bin/name;path.write_text(body);path.chmod(0o700)

    def calls(self):return [json.loads(line)for line in self.log.read_text().splitlines()]if self.log.exists()else[]

    def inputs(self):
        manifest=self.root/'manifest.json';lock=self.root/'lock.json';selection=self.root/'selection.json'
        lock.write_text('{"registry":"docker.io/rainbond"}\n');manifest.write_text('{"release":"v6.13.0-release","lock_sha256":"'+publish.sha(lock.read_bytes())+'"}\n')
        return manifest,lock,selection

    def engine(self,*,missing=True):
        selection={'schema_version':1,'kind':'unit-cnb-selection','platform_version':'v6.13.0-release','platform_deployed':False}
        calls=[]
        def capture(version,manifest,manifest_sha,lock_sha,reader):
            calls.append(('capture',version));reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:latest');return copy.deepcopy(selection)
        def validate(value,manifest,manifest_sha,lock_sha,reader):calls.append(('validate',value));return True
        def commit(value,manifest,manifest_sha,lock_sha,reader,copier,authenticate):
            calls.append(('preflight','all-targets'))
            if missing:
                authenticate();calls.append(('authenticated',True));copier('registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder@sha256:'+'a'*64,'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:v6.13.0-release')
            return {'schema_version':1,'kind':'unit-publication','verified':True,'platform_deployed':False}
        return SimpleNamespace(capture=capture,validate=validate,publish=commit),calls

    def test_fixture_uses_the_real_configured_system_temporary_root(self):
        with patch.object(tempfile,'gettempdir',return_value=str(self.root)):
            other=PublicationTransportTests()
            try:
                other.setUp()
                self.assertEqual(other.root.parent,self.root)
            finally:
                other.doCleanups()

    def test_reader_uses_anonymous_private_profile_and_cleans_it(self):
        with publish.RegistryReader(self.env)as reader:
            directory=reader.directory
            raw=reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:latest')
            self.assertEqual(json.loads(raw)['schemaVersion'],2)
            reader.get_blob('docker.io/rainbond/ubuntu-noble-builder@sha256:'+'a'*64)
            self.assertEqual(json.loads((directory/'anonymous/config.json').read_bytes()),{'auths':{},'proxies':{}})
            for row in self.calls():
                self.assertEqual(row['config'],str(directory/'anonymous'))
                self.assertTrue(Path(row['home']).is_relative_to(directory))
                for key in ('GH_TOKEN','HTTP_PROXY','SSH_AUTH_SOCK','DOCKER_PASSWORD','DOMESTIC_DOCKER_PASSWORD'):self.assertNotIn(key,row['keys'])
        self.assertFalse(directory.exists())

    def test_only_explicit_registry_404_is_missing(self):
        with publish.RegistryReader(self.env)as reader:
            self.assertIsNone(reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:missing',missing=True))
            for suffix in ('denied','unknown'):
                with self.subTest(suffix=suffix),self.assertRaises(ValueError)as failure:reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:'+suffix,missing=True)
                self.assertNotIn('unit-secret-marker',str(failure.exception))
            with self.assertRaises(ValueError):reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:missing')

    def test_other_registry_diagnostics_or_wrong_target_404_never_mean_missing(self):
        target='registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:v6.13.0-release'
        for code in ('NAME_INVALID','DIGEST_INVALID','UNAVAILABLE','A_NEW_REGISTRY_ERROR'):
            raw=('MANIFEST_UNKNOWN: absent; '+code+': different error; status code 404 Not Found').encode()
            with self.subTest(code=code):self.assertFalse(publish._missing(raw,target))
        raw=b'MANIFEST_UNKNOWN: absent\n<-- 404 https://registry.cn-hangzhou.aliyuncs.com/v2/other/ubuntu-noble-builder/manifests/v6.13.0-release (1ms)'
        self.assertFalse(publish._missing(raw,target,verbose=True))

    def test_metadata_stdout_and_time_are_bounded_without_diagnostics(self):
        with publish.RegistryReader(self.env,max_metadata_bytes=128,timeout=.1)as reader:
            for suffix in ('huge','slow'):
                with self.subTest(suffix=suffix),self.assertRaises(ValueError)as failure:reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:'+suffix)
                self.assertNotIn('unit-secret-marker',str(failure.exception))

    def test_no_blob_tag_or_unsafe_reference_is_sent_to_crane(self):
        with publish.RegistryReader(self.env)as reader:
            for reference in ('--help','https://docker.io/x:y','docker.io/user:password@host/x:y','docker.io/rainbond/../x:y','docker.io/rainbond/x:y\n'):
                with self.subTest(reference=reference),self.assertRaises(ValueError):reader.get_manifest(reference)
            with self.assertRaises(ValueError):reader.get_blob('docker.io/rainbond/x:latest')
        self.assertEqual(self.calls(),[])

    def test_capture_and_verify_keep_full_version_and_original_sha(self):
        manifest,lock,selection=self.inputs();engine,calls=self.engine()
        with patch.object(publish,'pair',engine):
            result=publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
            self.assertEqual(result['platform_version'],'v6.13.0-release')
            publish.verify_selection('v6.13.0-release',manifest,lock,selection,self.env)
            with self.assertRaises(ValueError):publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
        self.assertEqual(calls[0],('capture','v6.13.0-release'))
        self.assertFalse(any(row['tool']=='docker'or row['args'][0]=='copy'for row in self.calls()))

    def test_missing_either_credential_pair_makes_zero_login_and_copy(self):
        for missing in ('DOMESTIC_DOCKER_USERNAME','DOMESTIC_DOCKER_PASSWORD'):
            manifest,lock,selection=self.inputs();engine,calls=self.engine()
            with patch.object(publish,'pair',engine):
                publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
                environment={k:v for k,v in self.env.items()if k!=missing}
                with self.assertRaises(ValueError):publish.publish_selection('v6.13.0-release',manifest,lock,selection,self.root/'receipt.json',environment)
            self.assertFalse(any(row['tool']=='docker'or row['args'][0]=='copy'for row in self.calls()))
            selection.unlink();self.log.unlink(missing_ok=True)

    def test_hub_and_generic_cnb_credentials_never_replace_the_domestic_pair(self):
        environment={key:value for key,value in self.env.items()if not key.startswith('DOMESTIC_')}
        environment.update(CNB_REGISTRY_USERNAME='unit-cnb-user',CNB_REGISTRY_PASSWORD='unit-cnb-value')
        for registry in ('docker.io/rainbond','registry.cn-hangzhou.aliyuncs.com/goodrain'):
            with self.subTest(registry=registry),self.assertRaises(ValueError):publish.publication_credentials({'registry':registry},environment)
        selected=publish.publication_credentials({'registry':'docker.io/rainbond'},self.env)
        self.assertEqual([row[0]for row in selected],['registry.cn-hangzhou.aliyuncs.com/goodrain'])
        self.assertEqual(selected[0][1]['CNB_REGISTRY_USERNAME'],'unit-domestic-user')

    def test_wrong_auth_is_generic_and_never_copies_or_writes_receipt(self):
        self.write_tools(auth_fail=True);manifest,lock,selection=self.inputs();engine,calls=self.engine()
        with patch.object(publish,'pair',engine):
            publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
            with self.assertRaises(ValueError)as failure:publish.publish_selection('v6.13.0-release',manifest,lock,selection,self.root/'receipt.json',self.env)
        self.assertNotIn('unit-secret-marker',str(failure.exception));self.assertFalse((self.root/'receipt.json').exists())
        self.assertFalse(any(row['args'][0]=='copy'for row in self.calls()))
        for row in self.calls():
            if row['tool']=='docker':
                self.assertIn('--password-stdin',row['args'])
                for key in ('DOCKER_PASSWORD','CNB_REGISTRY_PASSWORD','DOMESTIC_DOCKER_PASSWORD','GH_TOKEN','HTTP_PROXY'):self.assertNotIn(key,row['keys'])

    def test_publish_copies_only_after_module_preflight_and_auth(self):
        manifest,lock,selection=self.inputs();engine,calls=self.engine()
        with patch.object(publish,'pair',engine):
            publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
            result=publish.publish_selection('v6.13.0-release',manifest,lock,selection,self.root/'receipt.json',self.env)
        self.assertTrue(result['verified']);self.assertEqual(calls[-2:],[('preflight','all-targets'),('authenticated',True)])
        actual=self.calls();logins=[i for i,row in enumerate(actual)if row['tool']=='docker'];copies=[i for i,row in enumerate(actual)if row['args'][0]=='copy']
        self.assertEqual(len(logins),1);self.assertEqual(len(copies),1);self.assertLess(max(logins),copies[0])
        copy_row=actual[copies[0]];self.assertIn('@sha256:',copy_row['args'][-2]);self.assertTrue(copy_row['args'][-1].endswith(':v6.13.0-release'))

    def test_no_missing_targets_does_not_authenticate_even_without_credentials(self):
        manifest,lock,selection=self.inputs();engine,calls=self.engine(missing=False)
        environment={'PATH':self.env['PATH']}
        with patch.object(publish,'pair',engine):
            publish.capture_selection('v6.13.0-release',manifest,lock,selection,environment)
            publish.publish_selection('v6.13.0-release',manifest,lock,selection,self.root/'receipt.json',environment)
        self.assertFalse(any(row['tool']=='docker'or row['args'][0]=='copy'for row in self.calls()))

    def test_missing_original_manifest_or_lock_and_symlink_outputs_fail(self):
        manifest,lock,selection=self.inputs();engine,_=self.engine()
        with patch.object(publish,'pair',engine):
            manifest.unlink()
            with self.assertRaises(ValueError):publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
            self.assertFalse(selection.exists());self.assertEqual(self.calls(),[])


    def test_typed_missing_needs_exact_target_http404_probe(self):
        with publish.RegistryReader(self.env)as reader:
            self.assertIsNone(reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:typed-miss',missing=True))
            with self.assertRaises(ValueError):reader.get_manifest('docker.io/rainbond/ubuntu-noble-builder:typed-bad',missing=True)
        calls=self.calls();self.assertEqual(sum('--verbose'in row['args']for row in calls),2)
        self.assertFalse(any(row['tool']=='docker'for row in calls))

    def test_copy_cannot_write_hub_other_namespace_wrong_role_or_rewritten_tag(self):
        with publish.RegistryReader(self.env)as reader:
            writer=publish.RegistryPublisher(reader,{},self.env);writer.authenticated=True;writer.env=reader.env
            source='registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder@sha256:'+'a'*64
            targets=['docker.io/rainbond/ubuntu-noble-builder:v6.13.0-release',
                'registry.cn-hangzhou.aliyuncs.com/other/ubuntu-noble-builder:v6.13.0-release',
                'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run:v6.13.0-release',
                'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:6.13.0']
            for target in targets:
                with self.subTest(target=target),self.assertRaises(ValueError):writer.copy(source,target)
        self.assertEqual(self.calls(),[])

    def test_invalid_existing_or_linked_output_is_rejected_before_auth_or_copy(self):
        manifest,lock,selection=self.inputs();engine,_=self.engine()
        with patch.object(publish,'pair',engine):publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
        self.log.unlink();receipt=self.root/'receipt.json';receipt.write_text('{}')
        with patch.object(publish,'pair',engine):
            with self.assertRaises(ValueError):publish.publish_selection('v6.13.0-release',manifest,lock,selection,receipt,self.env)
            link=self.root/'linked.json';link.symlink_to(receipt)
            with self.assertRaises(ValueError):publish.publish_selection('v6.13.0-release',manifest,lock,selection,link,self.env)
        self.assertEqual(self.calls(),[])

    def test_cli_uses_only_explicit_full_platform_version(self):
        manifest,lock,selection=self.inputs();engine,calls=self.engine(missing=False)
        with patch.object(publish,'pair',engine),patch.dict(os.environ,{**self.env,'TAG':'v0.0.0-release','VERSION':'v1.1.1-release'},clear=True),contextlib.redirect_stdout(io.StringIO())as output:
            publish.main(['capture','--version','v6.13.0-release','--manifest',str(manifest),'--lock',str(lock),'--output',str(selection)])
            publish.main(['verify','--version','v6.13.0-release','--manifest',str(manifest),'--lock',str(lock),'--selection',str(selection)])
            publish.main(['publish','--version','v6.13.0-release','--manifest',str(manifest),'--lock',str(lock),'--selection',str(selection),'--output',str(self.root/'receipt.json')])
        self.assertEqual(calls[0],('capture','v6.13.0-release'))
        self.assertNotIn('unit-secret-marker',output.getvalue())
        self.assertEqual(sum('latest'in row['args'][-1]for row in self.calls()),1)

    def test_invalid_json_or_manifest_lock_drift_has_no_registry_side_effect(self):
        manifest,lock,selection=self.inputs();manifest.write_text('{"release":"bad","release":"other"}')
        with self.assertRaises(ValueError):publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
        manifest.write_text('{"lock_sha256":"'+'0'*64+'"}')
        with self.assertRaises(ValueError):publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
        self.assertFalse(selection.exists());self.assertEqual(self.calls(),[])


    def test_published_verification_requires_existing_correct_aliases_without_auth_or_copy(self):
        manifest,lock,selection=self.inputs();engine,calls=self.engine()
        checks=[]
        def targets(value,reader):
            checks.append('targets')
            raw=reader.get_manifest('registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:'+mode[0],missing=True)
            if raw is None or publish.sha(raw)!=mode[1]:raise ValueError('original published alias missing or different')
            return True
        engine.verify_targets=targets
        with patch.object(publish,'pair',engine):
            publish.capture_selection('v6.13.0-release',manifest,lock,selection,self.env)
            publish.verify_selection('v6.13.0-release',manifest,lock,selection,self.env)
            self.assertEqual(checks,[])  # Unpublished/dry-run selection remains valid.
            for suffix,expected in [('missing','0'*64),('v6.13.0-release','0'*64)]:
                mode=(suffix,expected)
                with self.assertRaises(ValueError):publish.verify_selection('v6.13.0-release',manifest,lock,selection,self.env,published=True)
            mode=('v6.13.0-release',publish.sha(b'{"schemaVersion":2,"fixture":true}\n'))
            result=publish.verify_selection('v6.13.0-release',manifest,lock,selection,self.env,published=True)
            self.assertEqual(result['platform_version'],'v6.13.0-release');self.assertEqual(len(checks),3)
        self.assertFalse(any(row['tool']=='docker'or row['args'][0]=='copy'for row in self.calls()))

    def test_cli_published_option_uses_only_readonly_target_verification(self):
        manifest,lock,selection=self.inputs();engine,_=self.engine();seen=[]
        engine.verify_targets=lambda value,reader:seen.append(value['platform_version'])or True
        with patch.object(publish,'pair',engine),patch.dict(os.environ,self.env,clear=True),contextlib.redirect_stdout(io.StringIO()):
            publish.main(['capture','--version','v6.13.0-release','--manifest',str(manifest),'--lock',str(lock),'--output',str(selection)])
            publish.main(['verify','--version','v6.13.0-release','--manifest',str(manifest),'--lock',str(lock),'--selection',str(selection),'--published'])
        self.assertEqual(seen,['v6.13.0-release'])
        self.assertFalse(any(row['tool']=='docker'or row['args'][0]=='copy'for row in self.calls()))


if __name__=='__main__':unittest.main()

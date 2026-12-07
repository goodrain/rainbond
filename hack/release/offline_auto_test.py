"""F invokes actual C preparation with small real ELFs and injected GHA I/O."""
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import offline_auto as auto
# The main release workflow discovers this suite from the repository root.
sys.path.append(str(Path(__file__).resolve().parents[1] / 'cnb-release'))
import offline_asset_prepare as assets
import offline_inputs
import offline_pipeline_test as fixtures
import offline_wire as wire
import platform_test_bundle
from continuation_contract_test import ContractTests


class AutomaticOfflineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('ROI_ELF_FIXTURES'):
            return
        go = os.environ.get('GO_TEST_BINARY') or shutil.which('go')
        if not go:
            raise unittest.SkipTest('Go is needed only for benign local ELF test fixtures')
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        directory = Path(temporary.name).resolve()
        source = directory / 'main.go'
        source.write_text('package main\nfunc main() {}\n')
        for architecture in ('amd64', 'arm64'):
            subprocess.run([go, 'build', '-trimpath', '-o', str(directory / ('roi-' + architecture)), str(source)],
                           env={**os.environ, 'GOOS': 'linux', 'GOARCH': architecture, 'CGO_ENABLED': '0',
                                'GOTOOLCHAIN': 'local', 'GOPROXY': 'off'},
                           capture_output=True, check=True, timeout=180)
        environment = patch.dict(os.environ, {'ROI_ELF_FIXTURES': str(directory)})
        environment.start()
        cls.addClassCleanup(environment.stop)

    def fixture(self,root):
        request,original_reader,env,objects,put=fixtures.PipelineTests().fixture(root)
        producer={k:request[k]for k in('mode','intent','platform','online_manifest','lock','online_gates')}
        bins=Path(os.environ['ROI_ELF_FIXTURES']);client=(bins/'roi-amd64').read_bytes()
        fixed={'schema_version':1,'kind':'rainbond-offline-source-preparation','mode':request['mode'],
            'base_inputs':{k:request[k]for k in('intent','online_manifest','lock','online_gates','platform','cnb_parts')},
            'roi_source':{'repository':'fixture/roi','commit':'a'*40,'existing_assets':None},
            'chart':request['roi_assets']['chart'],'cluster_config':request['roi_assets']['cluster_config'],
            'compressor_source':{'repository':'fixture/compressor','commit':'b'*40},
            'tosutil_source':{'url':'https://buildpack.rainbond.com/fixture/client','sha256':hashlib.sha256(client).hexdigest()},
            'image_reuse_evidence':None,'limits':{'platform_archive_limit':1024**2,'bootstrap_limit':1024**2}}
        prep_env={**env,'GITHUB_RUN_ID':'900','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'d'*40}
        identity={'repository':'goodrain/rainbond','run_id':900,'attempt':1,'source_sha':'d'*40,
                  'workflow_path':'.github/workflows/'+auto.PREPARE_WORKFLOW}
        records=ContractTests().records(identity,{'build':901})
        records['run'].update(event='workflow_dispatch',head_branch='main')
        records['jobs'][0]['name']='offline-assets-build'
        archives={};artifact_rows={};calls=[]
        def archive_files(folder,names):
            stream=io.BytesIO()
            with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED)as archive:
                for name in names:archive.write(folder/name,name)
            return stream.getvalue()
        def register(id,name,raw):
            archives[id]=raw;artifact_rows[id]={'id':id,'name':name,'expired':False,'size_in_bytes':len(raw),
                'digest':'sha256:'+hashlib.sha256(raw).hexdigest(),'workflow_run':{'id':900,'head_sha':'d'*40}}
        def read_api(path):
            if '/artifacts?'in path:return {'artifacts':list(artifact_rows.values())}
            if '/artifacts/'in path:
                id=int(path.split('/artifacts/')[1].split('/')[0])
                return {'redirect':'https://fixture.blob.core.windows.net/'+str(id)}if path.endswith('/zip')else artifact_rows[id]
            if '/jobs?'in path:return {'jobs':records['jobs']}
            return records['run']
        reader=offline_inputs.Resolver(root/'artifact-cache',{},api=read_api,
            public=lambda url,limit:archives[int(url.rsplit('/',1)[1])])
        class Resolver:
            api=staticmethod(read_api)
            public=staticmethod(lambda url,limit:archives[int(url.rsplit('/',1)[1])])
            def read(self,ref):return objects[ref['sha256']] if ref['sha256']in objects else reader.read(ref)
        resolver=Resolver()
        def api(method,path,inputs):
            calls.append((method,path,inputs))
            if method=='GET'and'/commits/main'in path:return {'sha':'d'*40}
            if method=='GET':return {'path':'.github/workflows/'+auto.PREPARE_WORKFLOW,'state':'active'}
            raw=wire.decode_bytes(inputs['inputs']['source_json']);expected=wire.decode_sha(inputs['inputs']['source_sha256'])
            def builder(source,lock,output):
                for arch in('amd64','arm64'):shutil.copyfile(bins/('roi-'+arch),output/('roi-linux-'+arch))
                shutil.copyfile(bins/'roi-amd64',output/'zstd-linux-amd64')
            target=root/'actual-prepared'
            assets.build(raw,expected,target,Path(assets.__file__).parent,prep_env,resolver=resolver,
                         builder=builder,opener=lambda *a,**k:io.BytesIO(client))
            binary_name='cnb-offline-source-binaries-900.1';register(1001,binary_name,(target/'binaries.zip').read_bytes())
            index={'repository':'goodrain/rainbond','run_id':900,'attempt':1,'artifact_id':1001,'name':binary_name}
            files=assets.metadata(target,index,prep_env,resolver=reader)
            metadata_name='cnb-offline-source-metadata-900.1';register(1002,metadata_name,archive_files(target/'metadata',files))
            assets.references(target,1002,metadata_name,prep_env)
            register(1003,'cnb-offline-preparation-900.1',archive_files(target,['preparation.json']))
            records['run'].update(status='completed',conclusion='success')
            return {'workflow_run_id':900}
        return producer,fixed,request['caller'],resolver,api,calls,reader,records

    def test_actual_C_ELF_ZIPs_and_refs_feed_a_complete_C_request_without_manual_JSON(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();producer,fixed,identity,resolver,api,calls,reader,records=self.fixture(root)
            before=copy.deepcopy((producer,fixed))
            value=auto.prepare(producer,fixed,identity,'d'*40,assets,wire,api,resolver,execution='execute_test')
            self.assertEqual(value['request']['online_manifest'],producer['online_manifest'])
            self.assertEqual(value['request']['roi_assets']['producer']['run_id'],900)
            self.assertFalse(value['ready']);self.assertTrue(value['inputs']['execute'])
            self.assertEqual((producer,fixed),before)
            self.assertEqual(len([v for v in calls if v[0]=='POST']),1)
            manifest=json.loads(reader.read(value['prepared']['roi_assets']['manifest']))
            for arch,row in manifest['architectures'].items():
                raw=reader.read_binary(row['roi'])
                file=root/('verified-'+arch);file.write_bytes(raw);platform_test_bundle.verify_elf(file,arch)
            self.assertEqual(wire.decode_ref(value['inputs']['request_json']),value['request'])

    def test_wrong_original_acceptance_gate_stops_before_dispatch(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();producer,fixed,identity,resolver,api,calls,_,_=self.fixture(root)
            fixed['base_inputs']['online_gates']=producer['lock']
            with self.assertRaises(ValueError):auto.prepare(producer,fixed,identity,'d'*40,assets,wire,api,resolver)
            self.assertEqual(calls,[])

    def test_CLI_emits_complete_machine_inputs_and_original_files(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();producer,fixed,identity,resolver,api,_,_,_=self.fixture(root)
            value=auto.prepare(producer,fixed,identity,'d'*40,assets,wire,api,resolver)
            for name,body in [('producer.json',producer),('sources.json',fixed)]:
                (root/name).write_text(json.dumps(body))
            output=root/'outputs';gh_output=root/'github-output'
            argv=['offline_auto.py','--producer',str(root/'producer.json'),'--sources',str(root/'sources.json'),
                  '--code-root',str(Path(assets.__file__).parent),'--output',str(output)]
            env={'GITHUB_REPOSITORY':identity['repository'],'GITHUB_RUN_ID':str(identity['run_id']),
                 'GITHUB_RUN_ATTEMPT':str(identity['attempt']),'GITHUB_SHA':identity['source_sha'],
                 'GITHUB_WORKFLOW_REF':'goodrain/rainbond/.github/workflows/release-publish.yml@refs/heads/main',
                 'GITHUB_OUTPUT':str(gh_output)}
            def prepare(*args,**kwargs):
                callback=args[6]
                self.assertEqual(callback('GET','repos/goodrain/rainbond/commits/main',None),{'fixture_read':True})
                with self.assertRaises(ValueError):callback('GET','repos/goodrain/rainbond/commits/main',{})
                return value
            with patch.dict(os.environ,env),patch('sys.argv',argv),patch.object(auto,'prepare',side_effect=prepare),\
                 patch.object(offline_inputs.Resolver,'api',return_value={'fixture_read':True})as scoped_read:
                auto.main()
            scoped_read.assert_called_once_with('/repos/goodrain/rainbond/commits/main')
            self.assertTrue(gh_output.read_text().endswith('\n'))
            fields=dict(line.split('=',1)for line in gh_output.read_text().splitlines())
            self.assertEqual(fields['execute'],'false')
            self.assertEqual(wire.decode_ref(fields['request_json']),value['request'])
            self.assertEqual(json.loads((output/'preparation-ref.json').read_bytes()),value['preparation_ref'])


if __name__=='__main__':unittest.main()

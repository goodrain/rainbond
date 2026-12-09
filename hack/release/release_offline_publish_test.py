import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import release_offline_publish as publisher
from dev_build_proof import canonical,sha
from offline_per_run_test import Store
import continuation_contract_test as contract_fixture


class OfflinePublicationTests(unittest.TestCase):
    def fixture(self,root):
        helper=contract_fixture.ContractTests();request=helper.request();request['mode']='production'
        request['intent']['platform_tag']=request['intent']['release']
        producer={k:copy.deepcopy(request[k])for k in('mode','intent','online_manifest','lock','online_gates','platform')}
        store=Store(root);platform=request['platform']['producer'];caller=request['caller']
        platform_records=helper.records(platform,request['platform']['native_jobs'],'completed','success')
        store.run(platform['run_id'],attempt=platform['attempt'],head=platform['source_sha'],jobs=platform_records['jobs'])
        jobs=[{'id':801+i,'run_id':caller['run_id'],'run_attempt':caller['attempt'],'status':'completed','conclusion':'success',
            'name':'offline-continuation / offline-consume ('+arch+')'}for i,arch in enumerate(('amd64','arm64'))]
        store.run(caller['run_id'],attempt=caller['attempt'],head=caller['source_sha'],status='in_progress',conclusion=None,
            path=caller['workflow_path'],jobs=jobs)
        store.run(900)
        refs=store.add('actual-fixture-files',{'descriptor.json':b'{"fixture_only":true}',
            'native-amd64.json':canonical({'original_roi_binary_help_executed':True,'platform19_graph_verified':True,'fixture_only':False}),
            'native-arm64.json':canonical({'original_roi_binary_help_executed':True,'platform19_graph_verified':True,'fixture_only':False})})
        result={'schema_version':2,'kind':'rainbond-offline-continuation-result','state':'verified','request_sha256':sha(canonical(request)),
            'ready':True,'formal_release':False,'customer_deployed':False,'original_online_manifest':producer['online_manifest'],
            'original_lock':producer['lock'],'online_gates':producer['online_gates'],'original_platform_producer':platform,
            'original_platform_provenance':producer['platform']['provenance'],
            'native_consumers':{arch:{'receipt':refs['native-'+arch+'.json'],'producer':caller,'job_id':jobs[i]['id']}for i,arch in enumerate(('amd64','arm64'))},
            **{name:refs['descriptor.json']for name in('offline_descriptor','offline_cnb','offline_set','publications','final_parent_records')}}
        result_ref=store.add('actual-fixture-result',{'result.json':canonical(result)})['result.json']
        owners=('rainbond','rainbond-console','rainbond-ui','rainbond-operator')
        origins={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':str(i)*40}for i,name in enumerate(owners,1)}
        roles=sorted(request['platform']['native_jobs']);unique=sorted({name.split('/')[0]for name in roles})
        proof={'test_only':False,'tag':request['intent']['release'],'source_origins':origins,
            'registry_refs':[{'role':unique[i%8],'reference':'docker.io/fixture/image'+str(i)+':release@sha256:'+'f'*64}for i in range(15)]}
        def api(method,path,missing=False):
            if'/git/ref/tags/'in path:return None
            return {'sha':origins[path.split('/')[2]]['commit']}
        return proof,producer,request,result,result_ref,store,api

    def test_complete_native_offline_result_allows_publication_without_waiting_current_caller(self):
        with tempfile.TemporaryDirectory()as d:
            proof,producer,request,result,ref,store,api=self.fixture(Path(d).resolve())
            accepted=publisher.authorize('production',proof,producer,request,ref,store.reader,api,
                image_digest=lambda image:'sha256:'+'f'*64)
            self.assertTrue(accepted['ready'])
            self.assertEqual(store.runs[request['caller']['run_id'],request['caller']['attempt']]['status'],'in_progress')
    def test_explicit_test_and_test_producer_cannot_reach_any_publication_mutation(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();proof,producer,request,result,ref,store,api=self.fixture(root)
            with self.assertRaises(ValueError):publisher.authorize('test',proof,producer,request,ref,store.reader,api)
            manifest=root/'cnb-release.json';manifest.write_bytes(b'{}')
            with self.assertRaises(ValueError):publisher.publish('test',proof['tag'],proof,{'mode':'production','intent':request['intent']},manifest,
                runner=lambda *args,**kwargs:self.fail('test must never mutate'),
                api=lambda *args,**kwargs:self.fail('test must never read publication state'))
            proof['test_only']=True
            with self.assertRaises(ValueError):publisher.authorize('production',proof,producer,request,ref,store.reader,api)
    def test_missing_offline_success_failed_native_wrong_binding_or_changed_tag_blocks(self):
        for change in('ready','native','binding','image','main'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as d:
                proof,producer,request,result,ref,store,api=self.fixture(Path(d).resolve())
                if change=='ready':result['ready']=False
                if change=='native':store.job_rows[request['caller']['run_id'],request['caller']['attempt']][0]['conclusion']='failure'
                if change=='binding':result['original_lock']={**result['original_lock'],'sha256':'f'*64}
                if change=='main':api=lambda *args,**kwargs:{'sha':'f'*40}
                ref=store.add('changed-fixture-result',{'result.json':canonical(result)})['result.json']
                with self.assertRaises(ValueError):publisher.authorize('production',proof,producer,request,ref,store.reader,api,
                    image_digest=lambda image:'sha256:'+('e'if change=='image'else'f')*64)
    def test_first_public_write_uses_original_snapshot_and_original_source_targets(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();proof,producer,request,result,ref,store,api=self.fixture(root)
            publisher.authorize('production',proof,producer,request,ref,store.reader,api,image_digest=lambda image:'sha256:'+'f'*64)
            manifest=root/'cnb-release.json';manifest.write_bytes(b'{"original":"fixture"}')
            calls=[]
            def run(argv,**kwargs):calls.append(argv);return SimpleNamespace(returncode=0,stdout=b'')
            with patch.dict(os.environ,{'RUNNER_TEMP':str(root)}):
                publisher.publish('production',proof['tag'],proof,{'mode':'production','intent':request['intent']},manifest,
                    runner=run,api=lambda *args,**kwargs:None)
            self.assertEqual(calls[0][:3],['gh','release','create'])
            self.assertIn(str(manifest),calls[0]);self.assertNotIn('--clobber',calls[0])
            self.assertEqual(calls[1][:4],['gh','workflow','run','trigger-downstream-releases.yml'])
            self.assertEqual(manifest.read_bytes(),b'{"original":"fixture"}')
    def publication_fixture(self,root):
        proof,producer,request,result,ref,store,original=self.fixture(root)
        manifest=root/'cnb-release.json';manifest.write_bytes(b'{"original":"fixture"}\n')
        payloads={11:manifest.read_bytes(),12:(sha(manifest.read_bytes())+'  cnb-release.json\n').encode()}
        release={'tag_name':proof['tag'],'name':proof['tag'],'draft':False,'prerelease':False,'body':'approved fixture notes',
            'assets':[{'id':number,'name':name,'size':len(payloads[number]),'state':'uploaded'}for number,name in
                ((11,'cnb-release.json'),(12,'cnb-release.json.sha256'))]}
        binding={'mode':'production','intent':request['intent'],'release_notes':release['body']}
        def api(method,path,missing=False):
            if '/releases/tags/'in path:return release
            if '/git/ref/tags/'in path:return {'object':{'type':'tag','sha':'c'*40}}
            if '/git/tags/'in path:return {'object':{'type':'commit','sha':proof['source_origins']['rainbond']['commit']}}
            self.fail('unexpected API read')
        def run(argv,**kwargs):
            if argv[:2]==['gh','api']:
                return SimpleNamespace(returncode=0,stdout=payloads[int(argv[2].rsplit('/',1)[1])])
            return SimpleNamespace(returncode=0,stdout=b'')
        return proof,binding,manifest,release,payloads,api,run
    def test_created_release_then_failed_dispatch_can_retry_without_recreating_release(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();proof,binding,manifest,release,payloads,existing,download=self.publication_fixture(root)
            calls=[];created=False
            def api(method,path,missing=False):
                if '/releases/tags/'in path and not created:return None
                return existing(method,path,missing)
            def run(argv,**kwargs):
                nonlocal created
                calls.append(argv)
                if argv[:3]==['gh','release','create']:
                    self.assertFalse(created);created=True
                if argv[:3]==['gh','workflow','run']and len([c for c in calls if c[:3]==argv[:3]])==1:
                    return SimpleNamespace(returncode=1,stdout=b'')
                return download(argv,**kwargs)
            with patch.dict(os.environ,{'RUNNER_TEMP':str(root)}):
                with self.assertRaises(ValueError):publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
                publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
            self.assertEqual(len([c for c in calls if c[:3]==['gh','release','create']]),1)
            dispatches=[c for c in calls if c[:3]==['gh','workflow','run']]
            self.assertEqual(len(dispatches),2);self.assertEqual(dispatches[0],dispatches[1])
            self.assertEqual(len([c for c in calls if c[:2]==['gh','api']]),2)
            self.assertEqual(manifest.read_bytes(),payloads[11])
    def test_existing_release_conflicts_or_incomplete_assets_block_dispatch_and_writes(self):
        for change in('draft','prerelease','tag','name','source','missing_tag','unsupported_tag','deep_tag','missing_asset',
                'duplicate_asset','asset_state','asset_size','asset_id','manifest_bytes','checksum_bytes','notes','download_failure'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as d:
                root=Path(d).resolve();proof,binding,manifest,release,payloads,original,download=self.publication_fixture(root)
                if change in('draft','prerelease'):release[change]=True
                if change=='tag':release['tag_name']='v9.9.9-release'
                if change=='name':release['name']='different fixture title'
                if change=='missing_asset':release['assets'].pop()
                if change=='duplicate_asset':release['assets'].append(copy.deepcopy(release['assets'][0]))
                if change=='asset_state':release['assets'][0]['state']='new'
                if change=='asset_size':release['assets'][0]['size']+=1
                if change=='asset_id':release['assets'][0]['id']=True
                if change=='manifest_bytes':payloads[11]=b'X'+payloads[11][1:]
                if change=='checksum_bytes':payloads[12]=b'X'+payloads[12][1:]
                if change=='notes':release['body']='different fixture notes'
                def api(method,path,missing=False):
                    if '/git/ref/tags/'in path:
                        if change=='missing_tag':return None
                        if change=='unsupported_tag':return {'object':{'type':'tree','sha':'f'*40}}
                    if '/git/tags/'in path:
                        if change=='source':return {'object':{'type':'commit','sha':'f'*40}}
                        if change=='deep_tag':return {'object':{'type':'tag','sha':'c'*40}}
                    return original(method,path,missing)
                def run(argv,**kwargs):
                    self.assertEqual(argv[:2],['gh','api'],'a conflict must not write or dispatch')
                    if change=='download_failure':return SimpleNamespace(returncode=1,stdout=b'')
                    return download(argv,**kwargs)
                with self.assertRaises(ValueError):publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
    def test_existing_release_with_generated_notes_uses_exact_original_assets(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();proof,binding,manifest,release,payloads,api,download=self.publication_fixture(root)
            binding.pop('release_notes');calls=[]
            def run(argv,**kwargs):calls.append(argv);return download(argv,**kwargs)
            publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
            self.assertEqual([c[:3]for c in calls],[['gh','api','repos/goodrain/rainbond/releases/assets/11'],
                ['gh','api','repos/goodrain/rainbond/releases/assets/12'],['gh','workflow','run']])
    def test_lost_create_response_can_resume_but_lookup_errors_cannot_create(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();proof,binding,manifest,release,payloads,existing,download=self.publication_fixture(root)
            created=False;calls=[]
            def api(method,path,missing=False):
                if '/releases/tags/'in path and not created:return None
                return existing(method,path,missing)
            def run(argv,**kwargs):
                nonlocal created
                calls.append(argv)
                if argv[:3]==['gh','release','create']:
                    created=True;return SimpleNamespace(returncode=1,stdout=b'')
                return download(argv,**kwargs)
            with patch.dict(os.environ,{'RUNNER_TEMP':str(root)}):
                with self.assertRaises(ValueError):publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
                publisher.publish('production',proof['tag'],proof,binding,manifest,runner=run,api=api)
            self.assertEqual(len([c for c in calls if c[:3]==['gh','release','create']]),1)
            def unavailable(*args,**kwargs):raise RuntimeError('fixture API unavailable')
            with self.assertRaises(RuntimeError):publisher.publish('production',proof['tag'],proof,binding,manifest,
                api=unavailable,runner=lambda *args,**kwargs:self.fail('lookup failure cannot create or dispatch'))
    def test_existing_annotated_tag_must_resolve_to_the_same_accepted_source(self):
        for wrong in(False,True):
            with self.subTest(wrong=wrong),tempfile.TemporaryDirectory()as d:
                proof,producer,request,result,ref,store,original=self.fixture(Path(d).resolve())
                def api(method,path,missing=False):
                    if'/git/ref/tags/'in path:return {'object':{'type':'tag','sha':'c'*40}}
                    if'/git/tags/'in path:return {'object':{'type':'commit','sha':('f'if wrong else'1')*40}}
                    return original(method,path,missing)
                if wrong:
                    with self.assertRaises(ValueError):publisher.authorize('production',proof,producer,request,ref,store.reader,api,
                        image_digest=lambda image:'sha256:'+'f'*64)
                else:self.assertTrue(publisher.authorize('production',proof,producer,request,ref,store.reader,api,
                        image_digest=lambda image:'sha256:'+'f'*64)['ready'])


if __name__=='__main__':unittest.main()

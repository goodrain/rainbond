import copy,tempfile,unittest
from pathlib import Path
import continuation_contract_test as fixtures
import offline_pipeline as p
import offline_pipeline_test as phase_fixture
import hashlib,json


class FinalizerGuardTests(unittest.TestCase):
    def test_only_original_platform_parent_is_waited_and_initial_records_stay_unchanged(self):
        helper=fixtures.ContractTests();request=helper.request();scope=request['platform']
        initial=helper.records(scope['producer'],scope['native_jobs']);done=copy.deepcopy(initial);done['run'].update(status='completed',conclusion='success')
        before=copy.deepcopy(initial);calls=[];times=[0]
        class Resolver:
            def records(self,identity):
                calls.append(identity);return initial if len(calls)==1 else done
        result=p.wait_original_parent(request,Resolver(),60,clock=lambda:times[0],pause=lambda value:times.__setitem__(0,times[0]+value))
        self.assertEqual(result['run']['conclusion'],'success');self.assertEqual(initial,before)
        self.assertTrue(all(c==scope['producer']for c in calls));self.assertNotEqual(scope['producer']['run_id'],request['caller']['run_id'])
    def test_pending_or_failed_original_parent_never_emits_ready(self):
        helper=fixtures.ContractTests();request=helper.request();scope=request['platform'];records=helper.records(scope['producer'],scope['native_jobs'])
        class Resolver:
            def records(self,identity):return records
        with self.assertRaises(ValueError):p.wait_original_parent(request,Resolver(),0,clock=lambda:1,pause=lambda _:None)
        records['run'].update(status='completed',conclusion='failure')
        with self.assertRaises(ValueError):p.wait_original_parent(request,Resolver(),0,clock=lambda:1,pause=lambda _:None)

    def test_finalizer_binds_real_job_identity_fields_and_publishes_separate_raw_receipts(self):
        # API/publication are injected; this asserts code flow, never a live Ready.
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,base,env,objects,put=phase_fixture.PipelineTests().fixture(root)
            raw=p.roi_authority.canonical(request);bundle_root=root/'bundle'
            p.validate(raw,hashlib.sha256(raw).hexdigest(),bundle_root,Path(__file__).parent,lambda _:True,env,resolver=base)
            bundle=p.Bundle(bundle_root);state=bundle.load();meta=bundle.put(b'public injected client')
            state['installed']={'tosutil':meta}
            cnb=put({'fixture_projection':'not executed by injected publisher'});view=put({'fixture_view':'not executed by injected publisher'});baseline=put({'fixture_baseline':True})
            descriptor={'schema_version':1,'kind':'rainbond-offline-continuation','online_mutated':False,'ready':False,
                'release':request['intent']['release'],'snapshot':request['intent']['snapshot'],'platform_tag':request['intent']['platform_tag'],
                'original_online_manifest_sha256':request['online_manifest']['sha256'],'original_lock_sha256':request['lock']['sha256'],
                'platform_provenance_sha256':request['platform']['provenance']['sha256'],
                'original_platform_producer':dict(request['platform']['producer'],jobs=request['platform']['native_jobs']),
                'offline_cnb':{k:v for k,v in cnb.items()if k!='kind'},'platform_view':{k:v for k,v in view.items()if k!='kind'},
                'baseline_selection':{k:v for k,v in baseline.items()if k!='kind'},'offline_set':{k:v for k,v in baseline.items()if k!='kind'}}
            desc_ref=put(descriptor);state['server_result']={'ready':False,'offline_set':{},'metadata':{'offline-continuation.json':desc_ref}}
            bundle.save(state);helper=fixtures.ContractTests();parent=helper.records(request['platform']['producer'],request['platform']['native_jobs'],'completed','success')
            identity=request['caller'];current=helper.records(identity,{'amd64':201,'arm64':202})
            for arch,row in zip(('amd64','arm64'),current['jobs']):row['name']='offline-consume ('+arch+')'
            native_refs={}
            for i,arch in enumerate(('amd64','arm64')):
                receipt={'architecture':arch,'offline_continuation_sha256':desc_ref['sha256'],'original_online_manifest_sha256':request['online_manifest']['sha256'],
                    'cnb_manifest_sha256':cnb['sha256'],'platform_provenance_sha256':request['platform']['provenance']['sha256'],
                    'original_roi_binary_help_executed':True,'platform19_graph_verified':True,'original_native_roi_verifier_executed':True,
                    'all_assets_sha256_verified':True,'original_cnb_selected_packages_verified':True,'actual_helm_render':True,'platform_deployed':False,'fixture_only':False}
                source=put(receipt);native_refs[arch]={'kind':'github_artifact','repository':identity['repository'],'run_id':identity['run_id'],
                    'attempt':identity['attempt'],'artifact_id':300+i,'name':'native-'+arch,'file':'native-consumer.json','sha256':source['sha256'],'size':source['size']}
            class Resolver:
                def read(self,ref):return objects[ref['sha256']]
                def records(self,who):return parent if who['run_id']==parent['run']['id']else current
                def api(self,path):return current['run']
            seen=[]
            def publisher(job,*args):
                seen.append(job)
                return {'ready':True,'metadata':{name:{'url':'https://buildpack.rainbond.com/result/'+entry['sha256'],
                    'sha256':entry['sha256'],'size':Path(entry['path']).stat().st_size}for name,entry in job['metadata'].items()}}
            value,_=p.finalize(bundle_root,Path(__file__).parent,env,root/'action',native_refs,lambda _:True,resolver=Resolver(),server_runner=publisher,parent_wait_seconds=0)
            self.assertTrue(value['ready']);self.assertEqual(value['original_platform_producer'],request['platform']['producer'])
            self.assertEqual(set(seen[0]['metadata']),{'native-acceptance.json','continuation-result.json','original-platform-parent.json','publication-receipts.json','native-amd64.json','native-arm64.json'})
            for arch in('amd64','arm64'):self.assertEqual(value['native_consumers'][arch]['producer'],identity)


if __name__=='__main__':unittest.main()

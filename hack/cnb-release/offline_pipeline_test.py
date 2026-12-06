"""Phase/API fixtures: no source re-resolution, no real package or cloud write."""
import copy,hashlib,json,tempfile,unittest
from pathlib import Path
import normal_release_adapter_test as normal_fixture
import continuation_contract_test as contract_fixture
import offline_pipeline as p
import offline_workflow


class PipelineTests(unittest.TestCase):
    def fixture(self,root):
        request,published,objects,put,read=normal_fixture.AdapterTests().fixture()
        helper=contract_fixture.ContractTests();identity=request['platform']['producer']
        lock={'release':request['intent']['release'],'immutable':'original lock fixture','go_version':'1.25.0'};request['lock']=put(lock)
        online={'schema_version':1,'release':lock['release'],'snapshot':request['intent']['snapshot'],'lock_sha256':request['lock']['sha256'],
            'packages':[],'artifacts':[],'images':{},'image_architectures':{},
            'dependency_mirror':'https://buildpack.rainbond.com/cnb/releases/'+request['intent']['snapshot']+'/dependencies'}
        request['online_manifest']=put(online)
        published.update(cnb_manifest_sha256=request['online_manifest']['sha256'],lock_sha256=request['lock']['sha256'])
        for key,ref in list(published['native_parts'].items()):
            part=json.loads(read(ref));part.update(cnb_manifest_sha256=request['online_manifest']['sha256'],lock_sha256=request['lock']['sha256'])
            published['native_parts'][key]=put(part)
        request['platform']['provenance']=put(published)
        platform=helper.records(identity,request['platform']['native_jobs'])
        request['platform']['producer_records']=put(platform)
        roi_identity=request['roi_assets']['producer'];roi_jobs={'binary/amd64':50,'binary/arm64':50};request['roi_assets']['binary_jobs']=roi_jobs
        roi_records=helper.records(roi_identity,{'release':50},'completed','failure');request['roi_assets']['producer_records']=put(roi_records)
        roi_manifest={'schema_version':1,'kind':'rainbond-roi-source-assets','scope':'binary_only','test_only':False,
            'producer':roi_identity,'roi_source_commit':request['roi_assets']['roi_source_commit'],'legacy_offline_job_in_scope':False,
            'architectures':{arch:{'job_id':50,'roi':{'url':'https://pkg.rainbond.com/roi/'+arch,'sha256':digit*64,'size':100}}for arch,digit in(('amd64','e'),('arm64','f'))}}
        request['roi_assets']['manifest']=put(roi_manifest)
        gates={'schema_version':1,'kind':'rainbond-online-acceptance-gates','online_manifest_sha256':request['online_manifest']['sha256'],
            'lock_sha256':request['lock']['sha256'],'producer':identity,'successful_jobs':request['platform']['native_jobs'],'producer_records':request['platform']['producer_records']}
        request['online_gates']=put(gates);request['runtime_kit']=put(offline_workflow.manifest(Path(__file__).parent))
        tools={'schema_version':1,'kind':'rainbond-offline-tools','roi_repository':'example/original-roi','go_version':'1.25.0',
            'compressor':{'url':'https://buildpack.rainbond.com/tool/zstd','sha256':'d'*64,'size':100},
            'tosutil':{'url':'https://buildpack.rainbond.com/tool/tosutil','sha256':'e'*64,'size':100},
            'platform_archive_limit':1024**2,'bootstrap_limit':1024**2,'server':{'host':'delivery.example.invalid','port':22}}
        request['tools']=put(tools);request['roi_assets']['chart']=put({'fixture_chart':'not executed by this metadata/API fixture'})
        request['roi_assets']['cluster_config']=put({'schema_version':1,'kind':'rainbond-offline-selection-config','rke2_version':'v1.31.6+rke2r1',
            'rainbond_version':online['release'],'cni':'canal','nfs_storage_class':True,'mysql':True})
        class Resolver:
            def __init__(self):self.root=root/'resolver';self.root.mkdir()
            def read(self,ref):
                raw=objects[ref['sha256']];(self.root/ref['sha256']).write_bytes(raw);return raw
            def records(self,producer):return platform if producer['run_id']==identity['run_id']else roi_records
        environment={'GITHUB_REPOSITORY':request['caller']['repository'],'GITHUB_RUN_ID':str(request['caller']['run_id']),
            'GITHUB_RUN_ATTEMPT':str(request['caller']['attempt']),'GITHUB_SHA':request['caller']['source_sha'],
            'CNB_TRANSFER_SSH_HOST':'delivery.example.invalid','CNB_TRANSFER_SSH_PORT':'22'}
        return request,Resolver(),environment,objects,put

    def test_validation_materializes_exact_originals_and_only_missing_packages_are_produced(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,resolver,env,objects,put=self.fixture(root);request['execution']='execute_test'
            raw=p.roi_authority.canonical(request);target=root/'bundle'
            result=p.validate(raw,hashlib.sha256(raw).hexdigest(),target,Path(__file__).parent,lambda _:True,env,resolver=resolver)
            self.assertFalse(result['ready']);self.assertEqual(len(result['missing_cnb_parts']),3)
            bundle=p.Bundle(target);state=bundle.load();self.assertEqual(bundle.read(state['originals']['online_manifest']),objects[request['online_manifest']['sha256']])
            state['installed']={'tosutil':bundle.put(b'public fake client for an injected packager')}
            state['platform_view']=bundle.put(b'upstream assets phase is injected in this API fixture');bundle.save(state)
            calls=[]
            def packager(args,environment,**kwargs):
                key=args.kind+'-'+args.architecture;calls.append(key);body=('tiny-'+key).encode();digest=hashlib.sha256(body).hexdigest()
                name='cnb-'+('packages'if args.kind=='dependencies'else'images')+'-'+args.architecture+'.tar.gz'
                return {'base_manifest_sha256':state['originals']['online_manifest']['sha256'],'artifacts':[],
                    'package':{'kind':args.kind,'architecture':args.architecture,'name':name,'sha256':digest,'size':len(body),
                        'url':'https://buildpack.rainbond.com/cnb/releases/'+request['intent']['snapshot']+'/packages/'+digest+'/'+name}}
            p.package_missing(target,Path(__file__).parent,env,root/'unused-action',packager=packager)
            self.assertEqual(calls,['dependencies-amd64','dependencies-arm64','images-all'])
            identity=request['caller'];records=contract_fixture.ContractTests().records(identity,{'offline-produce':90})
            complete=p.combine_parts(target,identity,records,90)
            projected=json.loads(bundle.read(complete['offline_cnb']))
            self.assertEqual(len(projected['packages']),3);self.assertEqual(projected['offline_continuation']['original_online_manifest_sha256'],request['online_manifest']['sha256'])
            self.assertFalse(complete['reuse']['whole_run_promoted_to_success'])
    def test_original_online_rejection_and_current_producer_self_wait_fail_before_server_io(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,resolver,env,_,_=self.fixture(root);raw=p.roi_authority.canonical(request)
            with self.assertRaises(ValueError):p.validate(raw,hashlib.sha256(raw).hexdigest(),root/'rejected',Path(__file__).parent,lambda _:False,env,resolver=resolver)
            env['GITHUB_RUN_ID']=str(request['platform']['producer']['run_id'])
            with self.assertRaises(ValueError):p.current_context(request,env)


if __name__=='__main__':unittest.main()

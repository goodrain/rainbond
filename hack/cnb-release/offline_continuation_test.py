"""Offline projections keep original accepted online/platform/SDK producers intact."""
import base64,copy,hashlib,json,tempfile,unittest
from pathlib import Path
import offline_continuation as c

class ContinuationTests(unittest.TestCase):
    def fixture(self,root):
        def put(name,value):
            raw=value if isinstance(value,bytes)else c.canonical(value)+b'\n';(root/name).write_bytes(raw);return {'path':name,'sha256':c.sha(raw)}
        body=b'raw fixture';item={'id':'node','version':'1','path':'sdk/node.tgz','uri':'https://public.example/sdk/node.tgz','buildpack':'example/node@1','architectures':['amd64','arm64'],'sha256':c.sha(body)}
        lock={'release':'v0.0.1-release','immutable':'original'};lockref=put('lock.json',lock)
        online={'schema_version':1,'release':lock['release'],'snapshot':'1'*16,'lock_sha256':lockref['sha256'],'packages':[],
            'dependency_mirror':'https://public.example/cnb/releases/'+'1'*16+'/dependencies','artifacts':[item],'languages':{'nodejs':[{'version':'1','default':True}]},'images':{'role':'unchanged@sha256:'+'2'*64},'image_architectures':{'role':['amd64','arm64']},'native_acceptance_fixture':True}
        onlineref=put('online.json',online);published={'schema_version':1,'test_only':True,'tag':'dev-cnb-'+'1'*16+'-10.1','cnb_snapshot':online['snapshot'],'cnb_manifest_sha256':onlineref['sha256'],'images':{str(i):{}for i in range(8)},'baseline_images':{str(i+8):{}for i in range(11)}}
        producer={'repository':'example/platform','run_id':10,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/test.yml','jobs':{'publish':20}}
        records={'run':{'id':10,'run_attempt':1,'head_sha':'a'*40,'path':producer['workflow_path'],'repository':{'full_name':producer['repository']},'status':'completed','conclusion':'success'},'jobs':[{'id':20,'run_id':10,'run_attempt':1,'status':'completed','conclusion':'success'}]}
        req={'schema_version':1,'kind':'offline-continuation-request','snapshot':online['snapshot'],'platform_tag':published['tag'],'online_manifest':onlineref,'lock':lockref,'platform_provenance':put('published.json',published),'platform_producer_records':put('platform-records.json',records),'platform_producer':producer,'cnb_parts':{}}
        for kind,arch in sorted(c.PAIRS):
            old=copy.deepcopy(online)
            if kind=='dependencies':old['images']={'original-sdk-image':'preserved'};old['sources']={'old_producer':'preserved'}
            original=put(kind+'-'+arch+'-source.json',old);name='cnb-'+('packages'if kind=='dependencies'else'images')+'-'+arch+'.tar.gz';sha=hashlib.sha256((kind+arch).encode()).hexdigest()
            part={'base_manifest_sha256':original['sha256'],'artifacts':[item]if kind=='dependencies'else[],'package':{'kind':kind,'architecture':arch,'name':name,'sha256':sha,'size':123,'url':'https://public.example/cnb/releases/'+'1'*16+'/packages/'+sha+'/'+name}}
            req['cnb_parts'][kind+'-'+arch]={'source_manifest':original,'part':put(kind+'-'+arch+'-part.json',part),'producer_records':put(kind+'-'+arch+'-records.json',records),'producer':producer}
            if kind=='dependencies':req['cnb_parts'][kind+'-'+arch]['resource_proof']=put(kind+'-'+arch+'-resources.json',{
                'complete':True,'architecture':arch,'snapshot':online['snapshot'],'base_manifest_sha256':original['sha256'],
                'resources':[{'path':item['path'],'bytes':len(body),'sha256':item['sha256'],'verified':True}]})
        return req,online,published,put
    def validator(self,online):self.assertTrue(online['native_acceptance_fixture']);self.assertEqual(online['packages'],[]);return True
    def test_projection_keeps_original_input_platform_and_sdk_evidence_bytes(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);req,online,pub,put=self.fixture(root);before={p.name:p.read_bytes()for p in root.iterdir()}
            raw=c.project_cnb(req,root,online_validator=self.validator);offline=json.loads(raw);self.assertEqual(c.verify_projection(offline),(root/'online.json').read_bytes());self.assertEqual(len(offline['packages']),3)
            self.assertNotEqual(c.sha(raw),req['online_manifest']['sha256']);self.assertEqual(pub['cnb_manifest_sha256'],req['online_manifest']['sha256']);self.assertEqual(before,{p.name:p.read_bytes()for p in root.iterdir()})
    def test_missing_parts_plan_requests_only_packaging_without_dependency_resolve(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);req,*_=self.fixture(root);req['cnb_parts'].pop('dependencies-arm64');p=c.plan(req,root,online_validator=self.validator)
            self.assertEqual(p['missing_cnb_parts'],[{'kind':'dependencies','architecture':'arm64'}]);self.assertFalse(p['dependencies_reselected'])
            with self.assertRaises(ValueError):c.project_cnb(req,root,online_validator=self.validator)
    def test_online_validation_source_sha_failed_jobs_and_sdk_semantic_changes_fail(self):
        for case in('online','sha','run','job','sdk'):
            with self.subTest(case=case),tempfile.TemporaryDirectory()as d:
                root=Path(d);req,online,pub,put=self.fixture(root)
                if case=='sha':req['online_manifest']['sha256']='0'*64
                elif case in('run','job'):
                    records=json.loads((root/'platform-records.json').read_bytes());records['run'if case=='run'else'jobs'][0 if case=='job'else'head_sha']='f'*40 if case=='run'else {'id':20,'run_id':10,'run_attempt':1,'status':'completed','conclusion':'failure'}
                    req['platform_producer_records']=put('platform-records.json',records)
                elif case=='sdk':
                    part=json.loads((root/'dependencies-amd64-part.json').read_bytes());part['artifacts'][0]['sha256']='f'*64;req['cnb_parts']['dependencies-amd64']['part']=put('dependencies-amd64-part.json',part)
                with self.assertRaises(ValueError):c.plan(req,root,online_validator=(lambda _:False)if case=='online'else self.validator)
    def test_projection_cannot_change_images_languages_or_original_online_sha(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);req,*_=self.fixture(root);offline=json.loads(c.project_cnb(req,root,online_validator=self.validator))
            for field in('images','languages'):
                bad=copy.deepcopy(offline);bad[field]={}
                with self.assertRaises(ValueError):c.verify_projection(bad)
            bad=copy.deepcopy(offline);bad['offline_continuation']['original_online_manifest_sha256']='0'*64
            with self.assertRaises(ValueError):c.verify_projection(bad)

    def test_prepare_keeps_running_parent_but_final_requires_original_upstream_success(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);req,online,pub,put=self.fixture(root)
            records=json.loads((root/'platform-records.json').read_bytes());records['run'].update(status='in_progress',conclusion=None)
            req['platform_producer_records']=put('platform-records.json',records)
            plan=c.plan(req,root,online_validator=self.validator)
            self.assertEqual(plan['original_platform_producer'],req['platform_producer'])
            self.assertIsNone(json.loads((root/'platform-records.json').read_bytes())['run']['conclusion'])
            with self.assertRaises(ValueError):c.validate_producer(records,req['platform_producer'])
            req['caller']=copy.deepcopy(req['platform_producer'])
            with self.assertRaises(ValueError):c.plan(req,root,online_validator=self.validator)

    def test_final_checks_only_original_platform_parent_and_actual_consumer_jobs(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);req,*_=self.fixture(root);plan=c.plan(req,root,online_validator=self.validator)
            meta={'url':'https://public.example/metadata.json','sha256':'c'*64,'size':100}
            images=[{'architecture':arch,'url':'https://public.example/platform.tar.zst','sha256':'d'*64}for arch in c.ARCHES]
            body=c.canonical(c.delivery_descriptor(plan,meta,meta,images,roi_source_commit='b'*40))
            expectations={};records={};receipts={}
            for i,arch in enumerate(c.ARCHES):
                expected=copy.deepcopy(req['platform_producer']);expected.update(run_id=40+i,workflow_path='.github/workflows/consumer.yml',jobs={arch:50+i})
                record=json.loads((root/'platform-records.json').read_bytes());record['run'].update(id=40+i,path=expected['workflow_path'],status='in_progress',conclusion=None)
                record['jobs']=[dict(id=50+i,run_id=40+i,run_attempt=1,status='completed',conclusion='success')]
                expectations[arch]=expected;records[arch]=record
                receipts[arch]=c.canonical(dict(architecture=arch,offline_continuation_sha256=c.sha(body),
                    original_online_manifest_sha256=plan['online_manifest_sha256'],cnb_manifest_sha256=meta['sha256'],
                    platform_provenance_sha256=plan['platform_provenance_sha256'],original_native_roi_verifier_executed=True,
                    all_assets_sha256_verified=True,original_cnb_selected_packages_verified=True,actual_helm_render=True,platform_deployed=False))
            parent=json.loads((root/'platform-records.json').read_bytes());online_raw=(root/'online.json').read_bytes()
            args=dict(original_platform_records=parent,original_online_bytes=online_raw,online_validator=self.validator)
            result=c.finalize_acceptance(body,receipts,records,expectations,**args)
            self.assertTrue(result['offline_delivery_verified'])
            for bad in(records['amd64'],{**parent,'run':{**parent['run'],'status':'in_progress','conclusion':None}}):
                with self.assertRaises(ValueError):c.finalize_acceptance(body,receipts,records,expectations,**{**args,'original_platform_records':bad})
            with self.assertRaises(ValueError):c.finalize_acceptance(body,receipts,records,expectations,**{**args,'online_validator':lambda _:False})

if __name__=='__main__':unittest.main()

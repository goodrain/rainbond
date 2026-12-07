import copy,hashlib,io,json,tarfile,tempfile,unittest
from pathlib import Path
import continuation_contract as c
import continuation_contract_test as fixtures
import offline_reuse as reuse


class ReuseTests(unittest.TestCase):
    def fixture(self):
        bundle=(Path(__file__).parent/'fixtures/offline/original-image-evidence.tar.gz').read_bytes();values={}
        with tarfile.open(fileobj=io.BytesIO(bundle))as archive:
            for name in('source-input-manifest.json','source-image-part.json','source-registry-producer.json'):
                values[name]=archive.extractfile(name).read()
        request=fixtures.ContractTests().request();source=json.loads(values['source-input-manifest.json']);registry=json.loads(values['source-registry-producer.json'])
        request['intent']['snapshot']=source['snapshot'];request['intent']['platform_tag']='dev-cnb-'+source['snapshot']+'-10.2'
        data={}
        def ref(raw):
            if not isinstance(raw,bytes):raw=json.dumps(raw,sort_keys=True,separators=(',',':')).encode()
            digest=hashlib.sha256(raw).hexdigest();data[digest]=raw
            return {'kind':'https','url':'https://buildpack.rainbond.com/evidence/'+digest,'sha256':digest,'size':len(raw)}
        identity={'repository':registry['repository'],'run_id':registry['run_id'],'attempt':registry['run_attempt'],
            'source_sha':registry['source_sha'],'workflow_path':'.github/workflows/original-image-producer.yml'}
        names=['Verify the independent successful server-plan source and current archive job identity','Send only missing SHA chunks and assemble the complete archive on the server']
        job_id=registry['jobs']['images']
        records={'run':{'id':identity['run_id'],'run_attempt':identity['attempt'],'repository':{'full_name':identity['repository']},
            'head_sha':identity['source_sha'],'path':identity['workflow_path'],'status':'completed','conclusion':'failure'},
            'jobs':[{'id':job_id,'run_id':identity['run_id'],'run_attempt':identity['attempt'],'status':'completed','conclusion':'failure',
                'steps':[{'name':name,'status':'completed','conclusion':'success'}for name in names]}]}
        intent={'schema_version':1,'kind':'cnb-image-reuse-intent','archive_sha256':'10a798deabe0f3cfbee5f9e0bc356f55df63821a47c9cdcfac27723639530d9f','allowed_metadata_fields':[]}
        request['cnb_parts']={'images-all':{'kind':'image_graph','source_manifest':ref(values['source-input-manifest.json']),
            'part':ref(values['source-image-part.json']),'producer_records':ref(records),'producer':identity,'successful_jobs':{},
            'registry_steps':{'images':{'job_id':job_id,'successful_steps':names}},'association':ref(intent)}}
        class Resolver:
            def read(self,reference):return data[reference['sha256']]
            def records(self,expected):return records
        return request,Resolver(),values['source-input-manifest.json'],{'image_reuse_evidence':ref(bundle)},records,ref

    def test_actual_10a_graph_evidence_reused_without_archive_read_or_failed_job_promotion(self):
        request,resolver,online,kit,records,_=self.fixture();before=copy.deepcopy(records)
        with tempfile.TemporaryDirectory()as d:
            result=reuse.select(request,resolver,online,kit,Path(d)/'selected')
        self.assertEqual(result['packages'][0]['sha256'],'10a798deabe0f3cfbee5f9e0bc356f55df63821a47c9cdcfac27723639530d9f')
        self.assertEqual(result['packages'][0]['size'],5120088865)
        self.assertEqual(result['explicit_reuse'][0]['original_registry_job_conclusions'],{'145491149646':'failure'})
        self.assertFalse(result['explicit_reuse'][0]['archive_gha_success_claimed']);self.assertEqual(records,before)
        self.assertEqual(len(result['missing']),2)
    def test_changed_import_graph_or_failed_required_step_is_rejected(self):
        for case in('graph','step'):
            with self.subTest(case=case),tempfile.TemporaryDirectory()as d:
                request,resolver,online,kit,records,ref=self.fixture()
                if case=='graph':
                    value=json.loads(online);value['images']['run']=value['images']['run'].replace('@sha256:','-changed@sha256:');online=json.dumps(value).encode()
                else:
                    records['jobs'][0]['steps'][0]['conclusion']='failure';request['cnb_parts']['images-all']['producer_records']=ref(records)
                with self.assertRaises(ValueError):reuse.select(request,resolver,online,kit,Path(d)/'selected')


if __name__=='__main__':unittest.main()

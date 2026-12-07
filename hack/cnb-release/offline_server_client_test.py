import hashlib,json,tempfile,unittest
from pathlib import Path
import offline_server_client as client


class ClientTests(unittest.TestCase):
    def fixture(self,root):
        calls=[];body=b'original OCI layer fixture';runtime=b'original public native tool fixture'
        tool=root/'tool';tool.write_bytes(runtime)
        digest=hashlib.sha256(body).hexdigest();tool_sha=hashlib.sha256(runtime).hexdigest()
        rows=[{'digest':'sha256:'+digest,'size':len(body),'sources':[{'kind':'blob','reference':'docker.io/example/image@sha256:'+digest}]},
              {'digest':'sha256:'+tool_sha,'size':len(runtime),'sources':[{'kind':'runner','reference':tool_sha}]}]
        job={'context':{'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'10','attempt':1,'source':'a'*40},
             'runtime_inputs':[{'path':str(tool),'sha256':tool_sha,'size':len(runtime)}],'bootstrap_inputs':[],
             'client_sha256':tool_sha,'tos_prefix':'tos://buildpack/cnb','cnb':{'sha256':'b'*64},'published':{'sha256':'c'*64},
             'runner_crane':str(tool),'runner_tosutil':str(tool),'artifact_upload_action':str(root/'action'),
             'expected_required':{r['digest'][7:]:r['size']for r in rows}}
        class Session:
            def __init__(self,*args):self.plans=0
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def request(self,op,**kw):
                calls.append(op)
                if op=='plan':
                    self.plans+=1;return {'required':rows,'missing':rows if self.plans==1 else rows[:1]}
                if op=='reserve':return {'reservation_id':'d'*64,'files':job['expected_required']}
                if op=='client-gate':return {'stat_succeeded':True}
                if op=='resolve-sdk':return {'complete':True}
                if op=='complete':return {'ready':False,'native_acceptance_pending':['amd64','arm64']}
        def bootstrap(*args):calls.append('bootstrap')
        def download(row,path):calls.append('download');self.assertIn('reserve',calls);path.write_bytes(body)
        def handoff(path,sha,folder,env,**kw):
            calls.append('handoff');self.assertTrue(kw['work_root'].is_dir())
            self.assertEqual(set(kw['pins']),{'namespace.py','ssh_receiver.py','artifact_receive.py'})
            self.assertTrue(set(r['sha256']for r in json.loads(path.read_bytes())['files'])<=set(job['expected_required']))
            return {'verified':True}
        opaque=bytearray(b'not-real-config-fixture')
        options=dict(bootstrap=bootstrap,session_factory=Session,download=download,handoff=handoff,opaque_factory=lambda *a:opaque)
        return job,calls,options,opaque
    def test_budget_precedes_missing_io_and_unchanged_B_api_receives_exact_files(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();job,calls,options,opaque=self.fixture(root)
            result=client.run(job,Path(__file__).parent,root/'execution',{},**options)
            self.assertFalse(result['ready']);self.assertEqual(calls,['bootstrap','plan','reserve','handoff','client-gate','resolve-sdk','plan','reserve','download','handoff','complete'])
            self.assertEqual(opaque,bytearray(len(opaque)))
    def test_server_graph_drift_rejected_before_download(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();job,calls,options,_=self.fixture(root);job['expected_required']={}
            with self.assertRaises(ValueError):client.run(job,Path(__file__).parent,root/'execution',{},**options)
            self.assertEqual(calls,['bootstrap','plan'])


if __name__=='__main__':unittest.main()

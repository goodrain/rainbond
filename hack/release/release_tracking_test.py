import copy
import tempfile
from pathlib import Path
import unittest

from dev_build_proof import canonical
from release_build_proof import encode
import release_handoff
import release_status
import release_trace
from offline_per_run_test import Store
import release_offline_publish_test as publication_fixture
import offline_wire


class TrackingTests(unittest.TestCase):
    def test_handoff_records_actual_returned_id_and_exact_correlation_without_latest_guess(self):
        env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40}
        ref={'repository':'goodrain/rainbond','run_id':'500','run_attempt':1,'workflow_source':'a'*40,
             'version':'v6.11.1-release','file_sha256':'b'*64,'offline_inputs':{'mode':'production'}}
        calls=[]
        def api(method,path,body):
            calls.append((method,path,body))
            if'/commits/main'in path:return {'sha':'a'*40}
            return {'path':'.github/workflows/release-publish.yml','state':'active'}if method=='GET'else{'workflow_run_id':900}
        result=release_handoff.dispatch(encode(ref),ref['version'],env,api)
        self.assertEqual(result['publication']['run_id'],900)
        self.assertEqual(result['parent']['run_id'],500)
        self.assertEqual(calls[-1][2]['inputs']['handoff_id'],result['handoff_id'])
        with self.assertRaises(ValueError):release_handoff.dispatch(encode(ref),ref['version'],env,lambda *a:{})
    def test_read_only_status_follows_journal_handoff_not_a_concurrent_newer_successful_run(self):
        with tempfile.TemporaryDirectory()as d:
            store=Store(Path(d).resolve());store.run(500);store.run(900,path='.github/workflows/release-publish.yml',
                jobs=[{'id':i,'name':name,'status':'completed','conclusion':'success'}for i,name in enumerate(('release-after-offline','publish','verify'),1)])
            store.run(999,path='.github/workflows/release-publish.yml')
            handoff={'schema_version':1,'kind':'rainbond-release-handoff','intent_id':'9'*64,'handoff_id':'f'*64,
                'parent':{'run_id':500,'attempt':1,'source_sha':'a'*40},'publication':{'run_id':900}}
            trace={'kind':'rainbond-release-trace','mode':'production','intent_id':'9'*64,'handoff_id':'f'*64,
                'caller':{'run_id':900,'source_sha':'a'*40},'ready':True,'state':'offline_verified'}
            store.add('release-offline-handoff-500.1',{'handoff.json':canonical(handoff)},run=500)
            store.add('release-offline-trace-900.1',{'trace.json':canonical(trace)},run=900)
            state={'id':'9'*64,'mode':'production','phase':'formal_handoff','origin_run_id':'100','delivery':{'run_id':'500'},'candidate':None}
            result=release_status.status(state,'production',lambda *a:self.fail('no mutation or extra lookup'),store.reader,'goodrain/rainbond')
            self.assertEqual(result['publication_run']['id'],900)
            self.assertEqual(result['status'],'production_verified');self.assertTrue(result['success'])
    def test_waiting_approval_uses_actual_environment_not_a_queued_job_guess(self):
        run={'status':'in_progress'};jobs=[{'name':'release-after-offline','status':'queued'}];trace={'ready':True}
        self.assertEqual(release_status.publication_state(run,jobs,trace,'production'),'offline_pending')
        self.assertEqual(release_status.publication_state(run,jobs,trace,'production',['release-go']),'approval1_waiting')
        jobs[0].update(status='completed',conclusion='success')
        self.assertEqual(release_status.publication_state(run,jobs,trace,'production',['release-publish']),'approval2_waiting')
        with self.assertRaises(ValueError):release_status.publication_state({'status':'completed','conclusion':'success'},jobs,trace,'production')
    def test_trace_ready_requires_actual_current_result_not_only_successful_wrapper(self):
        with tempfile.TemporaryDirectory()as d:
            proof,producer,request,result,ref,store,api=publication_fixture.OfflinePublicationTests().fixture(Path(d).resolve())
            env={'RELEASE_MODE':'test','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':str(request['caller']['run_id']),'GITHUB_RUN_ATTEMPT':str(request['caller']['attempt']),
                'GITHUB_SHA':'a'*40,'CONTINUATION_JOB_RESULT':'success','OFFLINE_READY':'true','RESULT_REF':offline_wire.encode_ref(ref)}
            value=release_trace.collect(env,request,store.reader,offline_wire)
            self.assertTrue(value['ready']);self.assertFalse(value['formal_release'])
            wrong=copy.deepcopy(request);wrong['intent']['release']='v9.9.9-release'
            with self.assertRaises(ValueError):release_trace.collect(env,wrong,store.reader,offline_wire)


if __name__=='__main__':unittest.main()

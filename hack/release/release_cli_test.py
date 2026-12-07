"""Exercise workflow CLI entrypoints and the read-only status boundary."""
import contextlib
import io
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))

import offline_source_request as source
import release_handoff,release_trace,release_status
import release_entry,release_intent
from release_entry_test import MemoryAPI
from release_build_proof import encode
import offline_wire
import offline_per_run_test as per_run
import release_offline_publish_test as pub_fixture


class ReleaseCLITests(unittest.TestCase):
    def test_handoff_CLI_persists_actual_API_returned_id(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();ref={'repository':'goodrain/rainbond','run_id':'500','run_attempt':1,'workflow_source':'a'*40,
                'version':'v6.11.1-release','file_sha256':'b'*64,'offline_inputs':{'mode':'production'}}
            env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,'GITHUB_WORKFLOW_SHA':'a'*40,
                'TAG':ref['version'],'PRODUCER_REF_AP':encode(ref),'RUNNER_TEMP':str(root)}
            calls=[]
            def run(argv,**kwargs):
                calls.append(argv);path=argv[-1]
                value={'sha':'a'*40}if'/commits/'in path else {'path':'.github/workflows/release-publish.yml','state':'active'}if argv[3]=='GET'else{'workflow_run_id':900}
                return SimpleNamespace(returncode=0,stdout=json.dumps(value).encode())
            with patch.dict(os.environ,env),patch.object(release_handoff.subprocess,'run',side_effect=run):release_handoff.main()
            self.assertEqual(json.loads((root/'release-handoff/handoff.json').read_bytes())['publication']['run_id'],900)
            self.assertTrue(any('POST'in call for call in calls))
    def test_trace_CLI_and_planned_failed_paths_do_not_claim_publication(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();_,_,request,result,ref,store,_=pub_fixture.OfflinePublicationTests().fixture(root)
            (root/'offline-request').mkdir();(root/'offline-request/request.json').write_text(json.dumps(request))
            env={'RELEASE_MODE':'test','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':str(request['caller']['run_id']),
                'GITHUB_RUN_ATTEMPT':str(request['caller']['attempt']),'GITHUB_SHA':request['caller']['source_sha'],'GITHUB_WORKFLOW_SHA':request['caller']['source_sha'],
                'CONTINUATION_JOB_RESULT':'success','OFFLINE_READY':'true','RESULT_REF':offline_wire.encode_ref(ref),'RUNNER_TEMP':str(root)}
            with contextlib.chdir(root),patch.dict(os.environ,env),patch('offline_inputs.Resolver',return_value=store.reader):release_trace.main()
            self.assertTrue(json.loads((root/'release-trace/trace.json').read_bytes())['ready'])
            planned={**env,'OFFLINE_READY':'false','RESULT_REF':'','PLAN_REF':offline_wire.encode_ref(ref)}
            self.assertEqual(release_trace.collect(planned,request,store.reader,offline_wire)['state'],'planned')
            failed={**env,'CONTINUATION_JOB_RESULT':'failure'}
            self.assertFalse(release_trace.collect(failed,request,store.reader,offline_wire)['ready'])
    def test_status_CLI_reads_the_real_journal_only_and_verifies_test_E2E_scope(self):
        memory=MemoryAPI();state=release_intent.create('v6.11.1-release','goodrain/rainbond','100',mode='test')
        journal=release_entry.Journal(memory,state['repository'],state['id']);journal.save(state,{})
        memory.calls.clear();out=io.StringIO()
        with patch('sys.argv',['release_status.py','--version',state['version'],'--mode','test']),\
             patch.object(release_status,'ReadOnlyAPI',return_value=memory),patch('offline_inputs.Resolver',return_value=object()),contextlib.redirect_stdout(out):release_status.main()
        self.assertEqual(json.loads(out.getvalue())['intent_id'],state['id'])
        self.assertFalse(json.loads(out.getvalue())['success']);self.assertTrue(all(call[0]=='GET'for call in memory.calls))
        state['phase']='test_verified'
        with patch.object(release_entry,'verify_current_e2e')as check:
            result=release_status.status(state,'test',memory,object(),state['repository'])
        check.assert_called_once();self.assertEqual(result['status'],'test_verified')
        self.assertIn('no8role',result['scope'])
        with self.assertRaises(ValueError):release_status.ReadOnlyAPI()('POST','repos/goodrain/rainbond/actions/workflows/x.yml/dispatches',{})
    def test_chart_source_CLI_uses_fixed_commit_and_checks_actual_checkout(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();origin={'kind':'git','repository':'https://github.com/goodrain/rainbond-chart','commit':'e'*40}
            proof={'source_origins':{'rainbond-chart':origin}};binding={'chart_origin':origin}
            (root/'proof.json').write_text(json.dumps(proof));(root/'binding.json').write_text(json.dumps(binding));calls=[]
            def run(argv,**kwargs):calls.append(argv);return SimpleNamespace(returncode=0,stdout=('e'*40+'\n').encode())
            original=source.checkout_chart
            with patch('sys.argv',['offline_source_request.py','chart','--proof',str(root/'proof.json'),'--bindings',str(root/'binding.json'),'--root',str(root/'chart')]),\
                 patch.object(source,'checkout_chart',side_effect=lambda p,b,r:original(p,b,r,runner=run)):
                source.main()
            self.assertTrue(any('fetch'in argv and'e'*40 in argv for argv in calls))
    def test_readonly_existing_login_adapter_checks_missing_and_size_without_exposing_credentials(self):
        client=release_status.ReadOnlyAPI();calls=[]
        def successful(argv,**kwargs):calls.append(argv);return SimpleNamespace(returncode=0,stdout=b'{"observed":true}',stderr=b'')
        with patch.object(release_status.subprocess,'run',side_effect=successful):
            self.assertEqual(client('GET','repos/goodrain/rainbond/actions/runs/1'),{'observed':True})
            with self.assertRaises(ValueError):client.download('repos/goodrain/rainbond/actions/artifacts/1/zip',1)
        self.assertTrue(all('auth'not in call for call in calls))
        def missing(*args,**kwargs):return SimpleNamespace(returncode=1,stdout=b'',stderr=b'HTTP 404')
        with patch.object(release_status.subprocess,'run',side_effect=missing):
            self.assertIsNone(client('GET','repos/goodrain/rainbond/git/ref/heads/missing',missing=True))


if __name__=='__main__':unittest.main()

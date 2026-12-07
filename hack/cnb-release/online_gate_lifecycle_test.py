"""The normal entry stores an actual new gate ref and resumes it from its journal."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import online_gate
import release_entry as entry
import release_intent as intent
from release_entry_test import MemoryAPI
from release_intent_test import fixture,prepared,observation,e2e_result


class GateJournalTests(unittest.TestCase):
    def test_export_upload_bind_store_and_context_reuse_actual_ref_without_editing_source_JSON(self):
        sys.path.append(str(Path(__file__).resolve().parents[1]/'release'))
        from offline_per_run_test import Store
        state,lock,manifest=fixture('production');doc=json.loads(manifest)
        doc.update(smoke_architectures=['amd64','arm64'],buildkit_smoke={a:{'fixture_native':a}for a in online_gate.ARCHES})
        manifest=intent.canonical(doc);state=prepared(state,lock,manifest)
        state=entry.continuation.advance(state,observation(state));state['e2e']=e2e_result(state)
        memory=MemoryAPI();journal=entry.Journal(memory,state['repository'],state['id']);journal.save(state,{'manifest.json':manifest,'lock.json':lock})
        original=copy.deepcopy(journal.load()['files'])
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);native=state['candidate']['producer'];id=int(native['id'])
            jobs=[{'id':id*10+i,'run_id':id,'run_attempt':native['attempt'],'status':'completed','conclusion':'success',
                'name':'prepare / smoke-'+a+' / smoke','steps':[{'name':s,'status':'completed','conclusion':'success'}for s in online_gate.REQUIRED_STEPS]}
                for i,a in enumerate(online_gate.ARCHES,1)]
            store.run(id,attempt=native['attempt'],head=native['source'],jobs=jobs)
            store.run(500,head='e'*40,status='in_progress',conclusion=None)
            def api(method,path,body=None,missing=False):
                if '/git/'in path:return memory(method,path,body,missing)
                self.assertEqual(method,'GET');return store.api(path)
            env={'GITHUB_REPOSITORY':state['repository'],'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'e'*40,
                'GITHUB_WORKFLOW_SHA':'e'*40,'CONTINUATION_ID':state['id'],'GITHUB_OUTPUT':str(root/'outputs'),
                'E2E_READ_TOKEN':'test-only-fixture'}
            target=root/'gate'
            def cli(command):
                with patch.dict(os.environ,env,clear=True),patch('sys.argv',['online_gate.py',command,'--version',state['version'],'--output',str(target)]),\
                     patch.object(entry,'API',return_value=api),patch.object(online_gate,'accepted_online',return_value=True),\
                     patch('offline_inputs.Resolver',return_value=store.reader):online_gate.main()
            cli('prepare')
            ref=store.add('native-api-500.1',{'records.json':(target/'records.json').read_bytes()},run=500)['records.json']
            env.update(GATE_ARTIFACT_ID=str(ref['artifact_id']),GATE_ARTIFACT_NAME=ref['name']);cli('bind')
            actual=store.add('actual-online-gate-500.1',{'online-gates.json':(target/'online-gates.json').read_bytes()},run=500)['online-gates.json']
            env.update(GATE_ARTIFACT_ID=str(actual['artifact_id']),GATE_ARTIFACT_NAME=actual['name']);cli('store')
            saved=journal.load();self.assertEqual(saved['state']['online_gate_ref'],actual)
            self.assertEqual(saved['files'],original)
            cli('prepare');self.assertIn('reused=true',(root/'outputs').read_text())
            with patch.dict(os.environ,env,clear=True),patch('sys.argv',['release_entry.py','gate','--version',state['version'],'--mode','production']),\
                 patch.object(entry,'API',return_value=api),patch.object(entry,'observe',return_value=observation(saved['state'])),\
                 patch.object(entry,'verify_current_e2e'):
                entry.main()
            line=next(line for line in(root/'outputs').read_text().splitlines()if line.startswith('producer_context_ap='))
            context=intent.record(entry.decode(line.split('=',1)[1]))
            self.assertEqual(context['online_gate_ref'],actual)
            self.assertEqual(journal.load()['files'],original)


if __name__=='__main__':unittest.main()

import copy
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release_entry as entry
import private_e2e_access as access
from release_entry_test import MemoryAPI
from release_intent_test import fixture,prepared,observation,e2e_result


class E2ECredentialRoutingTests(unittest.TestCase):
    def setup_state(self,complete=False):
        state,lock,manifest=fixture('production');state=prepared(state,lock,manifest);observed=observation(state)
        if complete:
            state=entry.continuation.advance(state,observed);observed['e2e']=e2e_result(state);state=entry.continuation.advance(state,observed)
        memory=MemoryAPI();journal=entry.Journal(memory,state['repository'],state['id']);journal.save(state,{'lock.json':lock,'manifest.json':manifest})
        posts=[]
        def root_api(method,path,body=None,missing=False):
            if '/matching-refs/'in path:return [{'ref':'refs/'+name}for name in memory.refs]
            if '/git/'in path:return memory(method,path,body,missing)
            if method=='POST':posts.append((path,body));return {'workflow_run_id':300}
            self.fail('unexpected public API operation')
        return state,observed,journal,root_api,posts

    # capability_id: rainbond.release.dedicated-e2e-automation-credential
    def test_private_observe_and_controlled_dispatch_use_dedicated_credential_not_cross(self):
        state,observed,journal,root_api,public_posts=self.setup_state();private_posts=[];used=[]
        def e2e_api(method,path,body=None,missing=False):
            self.assertTrue(path.startswith('repos/goodrain/rainbond-e2e-tests/'))
            if method=='GET':return {'workflow_runs':[]}
            private_posts.append((path,body));return {'workflow_run_id':200}
        def factory(value):used.append(value);self.assertEqual(value,'$E2E_READ_TOKEN');return e2e_api
        def observe(api,actual,e2e_api=None):self.assertIs(e2e_api,private_client);return copy.deepcopy(observed)
        private_client=e2e_api
        with patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$E2E_READ_TOKEN','CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN'},clear=True),patch.object(entry,'API',side_effect=factory),patch.object(entry,'observe',side_effect=observe):
            result=entry.scan_intents(root_api,'goodrain/rainbond')
        self.assertEqual(result['failed'],0);self.assertEqual(used,['$E2E_READ_TOKEN']);self.assertEqual(public_posts,[])
        self.assertEqual(len(private_posts),1);path,body=private_posts[0];self.assertTrue(path.endswith('/prerelease.yml/dispatches'));self.assertEqual(body['inputs']['test_cmd'],'pnpm test:full');self.assertEqual(body['inputs']['keep'],'false')

    def test_saved_private_proof_is_rechecked_with_dedicated_but_formal_release_uses_public_api(self):
        state,observed,journal,root_api,public_posts=self.setup_state(complete=True);private_calls=[]
        def e2e_api(method,path,body=None,missing=False):
            private_calls.append((method,path));self.assertEqual(method,'GET');return {**state['e2e']['run'],'run_attempt':1,'repository':{'full_name':'goodrain/rainbond-e2e-tests'}}
        with patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$E2E_READ_TOKEN','CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN'},clear=True),patch.object(entry,'API',return_value=e2e_api),patch.object(entry,'observe',return_value=copy.deepcopy(observed)):
            result=entry.scan_intents(root_api,'goodrain/rainbond')
        self.assertEqual(result['failed'],0);self.assertTrue(private_calls);self.assertEqual(len(public_posts),1);self.assertIn('/goodrain/rainbond/actions/workflows/release.yml/',public_posts[0][0])

    def test_missing_dedicated_credential_does_not_fallback_to_cross_or_request_new_permission(self):
        state,observed,journal,root_api,posts=self.setup_state()
        with patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN','GH_TOKEN':'$GITHUB_TOKEN'},clear=True),patch.object(entry,'API')as factory:
            result=entry.scan_intents(root_api,'goodrain/rainbond')
        factory.assert_not_called();self.assertEqual(posts,[]);self.assertEqual(result['failed'],1);self.assertEqual(result['intents'][0]['code'],'e2e_credential_missing')

    def test_missing_read_or_actions_scope_403_404_blocks_without_dispatch(self):
        for status in(403,404):
            with self.subTest(status=status):
                state,observed,journal,root_api,posts=self.setup_state()
                def denied(*args,**kwargs):raise entry.APIError(status)
                with patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$E2E_READ_TOKEN'},clear=True),patch.object(entry,'API',return_value=denied),patch.object(entry,'observe',side_effect=lambda api,state,e2e_api:e2e_api('GET','repos/goodrain/rainbond-e2e-tests/pulls/50')):
                    result=entry.scan_intents(root_api,'goodrain/rainbond')
                self.assertEqual(posts,[]);self.assertEqual(result['failed'],1);self.assertEqual(result['intents'][0]['http_status'],status)

    def test_actions_write_403_is_reported_without_promoting_the_intent(self):
        state,observed,journal,root_api,posts=self.setup_state()
        def e2e_api(method,path,body=None,missing=False):
            if method=='GET':return {'workflow_runs':[]}
            raise entry.APIError(403)
        with patch.dict(os.environ,{'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$E2E_READ_TOKEN'},clear=True),patch.object(entry,'API',return_value=e2e_api),patch.object(entry,'observe',return_value=observed):result=entry.scan_intents(root_api,'goodrain/rainbond')
        self.assertEqual(result['failed'],1);self.assertEqual(result['intents'][0]['stage'],'e2e_dispatch');self.assertEqual(journal.load()['state']['phase'],'e2e');self.assertIsNone(journal.load()['state']['e2e'])

    def test_workflow_scan_steps_receive_the_existing_dedicated_secret(self):
        import yaml
        root=Path(__file__).resolve().parents[2]
        for name in('release.yml','cnb-release-continuation.yml'):
            workflow=yaml.safe_load((root/'.github/workflows'/name).read_text());steps=[s for job in workflow['jobs'].values()for s in job.get('steps',[])if 'release_entry.py scan'in s.get('run','')]
            self.assertTrue(steps)
            for step in steps:
                self.assertEqual(step['env']['E2E_READ_TOKEN'],'${{ secrets.E2E_READ_TOKEN }}');self.assertIn('CROSS_REPO_RELEASE_TOKEN',step['env'])

    def entry_steps(self):
        import yaml
        root=Path(__file__).resolve().parents[2]
        return yaml.safe_load((root/'.github/workflows/release.yml').read_text())['jobs']

    def run_entry_preflight(self,environment,status):
        step=next(s for s in self.entry_steps()['cnb-state']['steps']if s.get('id')=='e2e-source-preflight')
        original=access.probe;calls=[];out=io.StringIO()
        def fake_status(path,value):
            calls.append(path)
            return status
        try:
            with patch.dict(os.environ,environment,clear=True),patch.object(access,'probe',side_effect=lambda env:original(env,fake_status)),contextlib.redirect_stdout(out):
                exec(compile(step['run'],'<release entry preflight>','exec'),{})
        finally:
            self.preflight_log=out.getvalue()
        return calls,out.getvalue()

    def test_entry_preflight_is_before_intent_and_blocks_every_heavy_path(self):
        jobs=self.entry_steps();steps=jobs['cnb-state']['steps']
        preflight=next(i for i,s in enumerate(steps)if s.get('id')=='e2e-source-preflight')
        persist=next(i for i,s in enumerate(steps)if s.get('id')=='intent')
        self.assertLess(preflight,persist)
        self.assertEqual(steps[preflight]['if'],"github.repository == 'goodrain/rainbond'")
        self.assertNotIn('continue-on-error',steps[preflight])
        self.assertEqual(steps[preflight]['env'],{'E2E_READ_TOKEN':'${{ secrets.E2E_READ_TOKEN }}'})
        self.assertEqual(jobs['prepare']['needs'],'cnb-state')
        self.assertNotIn('always()',jobs['prepare']['if'])
        for name in('gate','continuation'):
            self.assertIn('cnb-state',jobs[name]['needs'])
            self.assertIn("needs.cnb-state.result == 'success'",jobs[name]['if'])
        self.assertEqual(jobs['build']['needs'],'gate')
        self.assertIn("needs.gate.result == 'success'",jobs['images']['if'])
        root=Path(__file__).resolve().parents[2]
        public_prepare=(root/'.github/workflows/prepare-cnb-release.yml').read_text()
        self.assertNotIn('e2e-source-preflight',public_prepare)
        self.assertNotIn('private_e2e_access',public_prepare)

    def test_rendered_preflight_rejects_missing_401_403_404_before_intent_or_heavy_effect(self):
        for status in(None,401,403,404):
            with self.subTest(status=status):
                state,observed,journal,api,posts=self.setup_state()
                memory=journal.api;before=copy.deepcopy((memory.refs,memory.objects));effects=[]
                environment={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond'}
                if status is not None:environment['E2E_READ_TOKEN']='$DEDICATED_FIXTURE_VALUE'
                with patch.object(entry,'API',return_value=api)as public_api:
                    with self.assertRaises(SystemExit):
                        self.run_entry_preflight(environment,status)
                        effects.append('intent-start')
                        entry.main()
                        effects.append('prepare-or-native-build')
                public_api.assert_not_called()
                self.assertEqual(effects,[]);self.assertEqual(posts,[])
                self.assertIn('E2E_READ_TOKEN fixed-source configuration preflight failed',self.preflight_log)
                self.assertNotIn('$DEDICATED_FIXTURE_VALUE',self.preflight_log)
                self.assertEqual((memory.refs,memory.objects),before)
                self.assertEqual(journal.load()['state'],state)

    def test_retry_after_successful_preflight_resumes_same_intent_without_advancing_candidate(self):
        state,observed,journal,api,posts=self.setup_state();before=copy.deepcopy(journal.load())
        environment={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond',
                     'E2E_READ_TOKEN':'$DEDICATED_FIXTURE_VALUE','GH_TOKEN':'$PUBLIC_FIXTURE_VALUE',
                     'GITHUB_RUN_ID':'999','GITHUB_SHA':'e'*40,'GITHUB_RUN_ATTEMPT':'1'}
        with tempfile.TemporaryDirectory()as folder:
            environment['GITHUB_OUTPUT']=str(Path(folder)/'output')
            calls,log=self.run_entry_preflight(environment,200)
            self.assertEqual(len(calls),4)
            self.assertTrue(all(p.startswith('/repos/'+access.REPOSITORY)for p in calls))
            self.assertNotIn('$DEDICATED_FIXTURE_VALUE',log)
            with patch.dict(os.environ,environment,clear=True),patch.object(entry,'API',return_value=api),patch('sys.argv',['release_entry.py','start','--version',state['version'],'--mode','production']):
                entry.main()
            values=(Path(folder)/'output').read_text()
            self.assertIn('prepare=false',values);self.assertIn('intent_id='+state['id'],values)
        self.assertEqual(journal.load(),before);self.assertEqual(posts,[])


if __name__=='__main__':unittest.main()

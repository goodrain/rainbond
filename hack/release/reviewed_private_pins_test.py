import base64
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import offline_source_rules as rules
import offline_asset_prepare
import release_entry as entry
from release_intent_test import fixture,prepared,observation

ROI='fcc4a7030c9707453917e6c6f66609d0448be776'
E2E='9cdfdc43bd4a930b18839a1fd4dd844bee59338f'


class ReviewedPrivatePinsTests(unittest.TestCase):
    def test_start_persists_reviewed_private_pins_and_resume_cannot_reselect_them(self):
        from release_entry_test import MemoryAPI
        memory=MemoryAPI()
        with tempfile.TemporaryDirectory()as folder:
            env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'1','GITHUB_SHA':'a'*40,'GH_TOKEN':'$GITHUB_TOKEN',
                'GITHUB_OUTPUT':str(Path(folder)/'outputs'),'REVIEWED_ROI_SOURCE_SHA':ROI,'REVIEWED_E2E_PR':'50','REVIEWED_E2E_HEAD_SHA':E2E}
            with patch.dict(os.environ,env,clear=True),patch.object(entry,'API',return_value=memory),patch('sys.argv',['release_entry.py','start','--version','v6.13.0-release']):entry.main()
            identity=entry.intent.create('v6.13.0-release','goodrain/rainbond','1')['id'];saved=entry.Journal(memory,'goodrain/rainbond',identity).load()['state']
            self.assertEqual(saved['reviewed_private_sources'],{'roi_source_sha':ROI,'e2e_pr':'50','e2e_head_sha':E2E})
            with patch.dict(os.environ,{**env,'REVIEWED_ROI_SOURCE_SHA':'b'*40},clear=True),patch.object(entry,'API',return_value=memory),patch('sys.argv',['release_entry.py','start','--version','v6.13.0-release']),self.assertRaises(ValueError):entry.main()

    # capability_id: rainbond.release.reviewed-private-source-pins
    def test_fixed_roi_capture_ignores_moving_main_and_preserves_original_selection(self):
        calls=[];reads=[]
        def api(path):
            calls.append(path)
            if path=='repos/goodrain/roi/commits/'+ROI:return {'sha':ROI}
            if path=='repos/facebook/zstd/commits/v1.5.7':return {'sha':'b'*40}
            self.fail('unexpected source resolution: '+path)
        def read(repo,path,sha):reads.append((repo,path,sha));return b'DefaultRKE2Version = "v1.32.7+rke2r1"\n'
        env={'ROI_REPO':'goodrain/roi','REVIEWED_ROI_SOURCE_SHA':ROI,'TOSUTIL_URL':'https://fixture.volces.com/linux/tosutil','TOSUTIL_SHA256':'a'*64}
        value=rules.capture(api,read,env);self.assertEqual(value['roi_source']['commit'],ROI);self.assertEqual(reads[0][2],ROI);self.assertFalse(any('/commits/main'in p for p in calls))
        with self.assertRaises(ValueError):rules.capture(lambda path:{'sha':'c'*40},read,env)

    def test_private_raw_checkout_rejects_other_commits_and_repositories_before_credential_or_git(self):
        env={'GITHUB_REPOSITORY':'goodrain/rainbond','RUNNER_ENVIRONMENT':'github-hosted','ROI_REPO':'goodrain/roi'}
        with tempfile.TemporaryDirectory()as folder,patch.object(offline_asset_prepare.offline_inputs,'github_token')as token:
            for repo,sha in [('goodrain/roi','d'*40),('other/roi',ROI)]:
                with self.subTest(repo=repo):
                    other={**env,'ROI_REPO':repo}
                    with self.assertRaises(ValueError):offline_asset_prepare.checkout_source(repo,sha,Path(folder)/'unused',other,private=True)
            token.assert_not_called()

    def observer(self,state,merged=True,head=E2E):
        calls=[];contract=observation(state)['e2e_contract'];merge='b'*40
        def api(method,path,body=None,missing=False):
            calls.append(path)
            if '/commits/main'in path:
                self.assertNotIn('rainbond-e2e-tests',path);return {'sha':'a'*40}
            if path.endswith('/rainbond-e2e-tests/pulls/50'):
                return {'merged':merged,'head':{'sha':head},'base':{'ref':'main','repo':{'full_name':'goodrain/rainbond-e2e-tests'}},'merge_commit_sha':merge}
            if '/pulls/'in path:
                repo='/'.join(path.split('/')[1:3]);return {'base':{'repo':{'full_name':repo},'ref':'main'},'head':{'ref':'codex/cnb-release-'+state['version']},'merged':True}
            if '/contents/'in path:
                data=entry.intent.canonical(contract if 'release-continuation.json'in path else{'fixture':True})
                return {'type':'file','encoding':'base64','size':len(data),'content':base64.b64encode(data).decode()}
            if '/runs?'in path:return {'workflow_runs':[]}
            self.fail('unexpected observer route: '+path)
        return api,calls,merge

    def test_reviewed_e2e_merge_is_locked_in_intent_and_reused_without_main_or_pr_reselection(self):
        state,lock,manifest=fixture();state=prepared(state,lock,manifest);state['reviewed_private_sources']={'e2e_pr':'50','e2e_head_sha':E2E,'roi_source_sha':ROI}
        api,calls,merge=self.observer(state)
        with patch.dict(os.environ,{},clear=True):observed=entry.observe(api,state)
        self.assertEqual(observed['e2e_contract']['source'],merge)
        observed.update(files=copy.deepcopy(state['candidate']['files']))
        fixed=entry.continuation.advance(state,observed);self.assertEqual(fixed['e2e_workflow_source'],merge)
        calls.clear()
        with patch.dict(os.environ,{},clear=True):again=entry.observe(api,fixed)
        self.assertEqual(again['e2e_contract']['source'],merge);self.assertFalse(any('/rainbond-e2e-tests/pulls/'in p or'/rainbond-e2e-tests/commits/main'in p for p in calls))
        changed=copy.deepcopy(observed);changed['e2e_contract']['source']='c'*40
        with self.assertRaises(ValueError):entry.continuation.advance(fixed,changed)

    def test_unmerged_or_changed_reviewed_e2e_head_blocks_before_private_contract_read(self):
        for merged,head in[(False,E2E),(True,'f'*40)]:
            state,lock,manifest=fixture();state=prepared(state,lock,manifest);state['reviewed_private_sources']={'e2e_pr':'50','e2e_head_sha':E2E}
            api,calls,_=self.observer(state,merged,head)
            with patch.dict(os.environ,{},clear=True),self.assertRaises(ValueError):entry.observe(api,state)
            self.assertFalse(any('/rainbond-e2e-tests/contents/'in p for p in calls))

    def test_moving_private_main_cannot_dispatch_unreviewed_workflow_code(self):
        state,lock,manifest=fixture();state=prepared(state,lock,manifest);state['reviewed_private_sources']={'e2e_pr':'50','e2e_head_sha':E2E}
        observed=observation(state);fixed=entry.continuation.advance(state,observed);posts=[]
        def api(method,path,body=None,missing=False):
            if method=='GET':return {'sha':'f'*40}
            posts.append(body);return {'workflow_run_id':1}
        with self.assertRaises(ValueError):entry.dispatch(api,fixed,fixed['effect'])
        self.assertEqual(posts,[])

    def test_official_workflows_pin_roi_cleanup_and_install_yaml_before_normal_image_gate(self):
        import yaml
        root=Path(__file__).resolve().parents[2];release=yaml.safe_load((root/'.github/workflows/release.yml').read_text())
        self.assertEqual(release['env']['REVIEWED_ROI_SOURCE_SHA'],ROI);self.assertEqual(release['env']['REVIEWED_E2E_HEAD_SHA'],E2E)
        steps=release['jobs']['images']['steps'];install=next(i for i,s in enumerate(steps)if 'PyYAML==6.0.2'in s.get('run',''));gate=next(i for i,s in enumerate(steps)if 'platform_runtime_security.py'in s.get('run',''));self.assertLess(install,gate)
        workflow=yaml.safe_load((root/'.github/workflows/offline-main-acceptance.yml').read_text());self.assertEqual(workflow['jobs']['linux']['env']['REVIEWED_ROI_SOURCE_SHA'],ROI)
        cleanup=next(s for s in workflow['jobs']['linux']['steps']if s.get('name','').startswith('Delete the private ROI'));self.assertEqual(cleanup['if'],'always()')
        self.assertIn("/'.acceptance-roi'",cleanup['run'])
        self.assertIn("('verify-cnb','render-check')",cleanup['run'])


if __name__=='__main__':unittest.main()

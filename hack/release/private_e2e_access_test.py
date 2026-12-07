import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

import private_e2e_access as access


class PrivateE2EAccessTests(unittest.TestCase):
    # capability_id: rainbond.release.private-e2e-read-capability
    def test_public_controller_uses_only_existing_E2E_reader_and_ROI_keeps_cross_reader(self):
        env={'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$E2E_READ_TOKEN','CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN','GH_TOKEN':'$GITHUB_TOKEN'}
        self.assertEqual(access.read_credential(env),('E2E_READ_TOKEN','$E2E_READ_TOKEN'))
        for missing in ({'CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN'},{'GH_TOKEN':'$GITHUB_TOKEN'}):
            with self.assertRaises(ValueError):access.read_credential({'GITHUB_REPOSITORY':'goodrain/rainbond',**missing})
        sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import offline_inputs
        self.assertEqual(offline_inputs.github_token('goodrain/roi',env),'$CROSS_REPO_RELEASE_TOKEN')

    def test_existing_private_repository_job_can_use_its_own_read_capability(self):
        self.assertEqual(access.read_credential({'GITHUB_REPOSITORY':access.REPOSITORY,'GITHUB_TOKEN':'$GITHUB_TOKEN'}),('GITHUB_TOKEN','$GITHUB_TOKEN'))

    def test_repository_capability_and_fixed_ref_not_found_are_distinguished(self):
        cases=[((200,200,200,200),'contents_and_fixed_refs_readable'),((404,404,404,404),'repository_or_read_capability_unavailable'),
            ((200,200,404,404),'contents_readable_fixed_ref_unavailable'),((200,404,404,404),'repository_visible_git_contents_unconfirmed'),
            ((403,403,403,403),'repository_policy_or_permission_denied'),((401,401,401,401),'credential_not_authenticated'),
            ((None,None,None,None),'transport_or_service_unavailable')]
        for values,expected in cases:
            with self.subTest(values=values):
                statuses={'repository':values[0],'git_contents':values[1],'fixed_commits':dict(zip(access.FIXED_COMMITS,values[2:]))}
                self.assertEqual(access.classify(statuses),expected)

    def test_probe_exports_status_only_and_missing_reader_never_makes_a_request(self):
        calls=[]
        def status(path,value):calls.append(path);return 404
        report=access.probe({'GITHUB_REPOSITORY':'goodrain/rainbond','E2E_READ_TOKEN':'$PRIVATE_FIXTURE_VALUE'},status)
        self.assertEqual(len(calls),4);self.assertFalse(report['SSO_policy_determined']);self.assertFalse(report['private_source_fetched'])
        self.assertNotIn('$PRIVATE_FIXTURE_VALUE',json.dumps(report));self.assertEqual(report['capabilities'][0]['classification'],'repository_or_read_capability_unavailable')
        calls.clear();missing=access.probe({'CROSS_REPO_RELEASE_TOKEN':'$CROSS_REPO_RELEASE_TOKEN'},status)
        self.assertFalse(missing['configured']);self.assertEqual(calls,[])

    def test_http_status_does_not_read_response_data_or_follow_redirects(self):
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self,*args):raise AssertionError('response data must not be consumed')
            @property
            def headers(self):raise AssertionError('response metadata must not be exported')
        opener=SimpleNamespace(open=lambda *args,**kwargs:Response())
        with patch.object(access.urllib.request,'build_opener',return_value=opener):
            self.assertEqual(access.http_status('/repos/'+access.REPOSITORY,'$E2E_READ_TOKEN'),200)
        self.assertIsNone(access.NoRedirect().redirect_request(None,None,302,'','',None))
        with self.assertRaises(ValueError):access.http_status('/repos/other/private','$E2E_READ_TOKEN')

    def test_http_failures_never_export_error_text(self):
        for code in(401,403,404,302):
            error=urllib.error.HTTPError('https://api.github.com/fixed',code,'$PRIVATE_ERROR_DATA',None,io.BytesIO(b'$PRIVATE_ERROR_DATA'))
            opener=SimpleNamespace(open=lambda *args,**kwargs:(_ for _ in()).throw(error))
            with patch.object(access.urllib.request,'build_opener',return_value=opener):
                self.assertEqual(access.http_status('/repos/'+access.REPOSITORY,'$E2E_READ_TOKEN'),code)

    def test_missing_403_and_404_stop_preflight_without_stdout_or_raw_diagnostics(self):
        for value in(None,403,404,200):
            with self.subTest(value=value),tempfile.TemporaryDirectory()as folder:
                target=Path(folder)/'status.json';env={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond'}
                if value is not None:env['E2E_READ_TOKEN']='$E2E_READ_TOKEN'
                out=io.StringIO();err=io.StringIO()
                original=access.probe
                with patch.dict(os.environ,env,clear=True),patch('sys.argv',['private_e2e_access.py','--output',str(target)]),patch.object(access,'probe',side_effect=lambda environment:original(environment,lambda *args:value)),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
                    if value==200:access.main()
                    else:
                        with self.assertRaises(SystemExit):access.main()
                self.assertTrue(target.is_file());self.assertEqual(target.stat().st_mode&0o777,0o600);self.assertEqual(out.getvalue()+err.getvalue(),'')
                self.assertNotIn('$E2E_READ_TOKEN',target.read_text())

    def test_actual_helper_uses_reader_but_preserves_fixed_five_file_hash_and_cleanup(self):
        path=Path(__file__).resolve().parents[1]/'upgrade-validation/harness/prepare_private.py'
        spec=importlib.util.spec_from_file_location('fixed_e2e_preparer',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder)/'public';root.mkdir();(root/'harness').mkdir();temporary=Path(folder)/'temporary';temporary.mkdir()
            names={'client.ts','apps.api.ts','components.api.ts','source-build.api.ts','lifecycle.api.ts'}
            import hashlib
            payload={name:('fixed fixture '+name).encode()for name in names}
            pins={'repository':access.REPOSITORY,'commit':access.FIXED_COMMITS[0],'files':{name:hashlib.sha256(body).hexdigest()for name,body in payload.items()}}
            (root/'private-helper-pins.json').write_text(json.dumps(pins));env={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'1','GITHUB_RUN_ATTEMPT':'1','RUNNER_TEMP':str(temporary),'E2E_READ_TOKEN':'$E2E_READ_TOKEN'}
            def git(argv,**kwargs):
                if 'rev-parse'in argv:return SimpleNamespace(returncode=0,stdout=(access.FIXED_COMMITS[0]+'\n').encode())
                if 'show'in argv:return SimpleNamespace(returncode=0,stdout=payload[argv[-1].rsplit('/',1)[-1]])
                return SimpleNamespace(returncode=0,stdout=b'')
            with patch.object(module,'ROOT',root),patch.dict(os.environ,env,clear=True),patch.object(module.subprocess,'run',side_effect=git),patch('sys.argv',['prepare_private.py','prepare']),contextlib.redirect_stdout(io.StringIO()):module.main()
            self.assertTrue((root/'harness/api').is_symlink());self.assertEqual({p.name for p in(root/'harness/api').iterdir()},names)
            with patch.object(module,'ROOT',root),patch.dict(os.environ,{k:v for k,v in env.items()if k!='E2E_READ_TOKEN'},clear=True),patch('sys.argv',['prepare_private.py','cleanup']):module.main()
            self.assertFalse((root/'harness/api').is_symlink());self.assertFalse((temporary/'cnb-upgrade-private-1-1').exists())

    def test_workflow_routes_only_helper_read_to_the_existing_reader_and_keeps_ROI_unchanged(self):
        import yaml
        root=Path(__file__).resolve().parents[2];workflow=yaml.safe_load((root/'.github/workflows/cnb-upgrade-612-613.yml').read_text());steps=workflow['jobs']['upgrade']['steps']
        helper=next(s for s in steps if s.get('name','').startswith('Read only the pinned private E2E'))
        self.assertEqual(helper['env'],{'E2E_READ_TOKEN':'${{ secrets.E2E_READ_TOKEN }}'})
        probe=next(s for s in steps if 'private_e2e_access.py'in s.get('run',''));self.assertFalse(probe.get('continue-on-error',False))
        acceptance=yaml.safe_load((root/'.github/workflows/offline-main-acceptance.yml').read_text());roi=next(s for s in acceptance['jobs']['linux']['steps']if s.get('id')=='roi')
        self.assertIn('CROSS_REPO_RELEASE_TOKEN',roi['env']);self.assertNotIn('E2E_READ_TOKEN',roi['env'])


if __name__=='__main__':unittest.main()

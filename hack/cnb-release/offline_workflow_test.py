import ast,copy,hashlib,importlib.util,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import yaml
import offline_workflow as cli
import offline_pipeline as pipeline
import offline_pipeline_test as fixtures


class WorkflowTests(unittest.TestCase):
    def workflow(self):return yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/cnb-offline-continuation.yml').read_bytes())
    def test_only_new_reusable_readonly_workflow_and_real_native_consumers(self):
        value=self.workflow();jobs=value['jobs'];self.assertEqual(value['permissions'],{'contents':'read','actions':'read'})
        # PyYAML1.1 reads the key "on" as True; both representations are accepted.
        events=value.get('on',value.get(True));self.assertEqual(set(events),{'workflow_call','workflow_dispatch'})
        self.assertFalse(events['workflow_call']['inputs']['execute']['default'])
        self.assertEqual(set(jobs),{'prepare','produce','archive','consume','finalize'})
        self.assertEqual({x['arch']:x['runner']for x in jobs['consume']['strategy']['matrix']['include']},
            {'amd64':'ubuntu-24.04','arm64':'ubuntu-24.04-arm'})
        self.assertNotIn('environment',jobs['consume'])
        self.assertNotIn('secrets.',json.dumps(jobs['consume']))
        self.assertEqual(jobs['consume']['needs'],'archive');self.assertEqual(jobs['finalize']['needs'],['archive','consume'])
        text=json.dumps(value);self.assertNotIn('gh release',text);self.assertNotIn('git push',text);self.assertNotIn('roi-package.yml',text)
        for job in jobs.values():
            for step in job['steps']:
                if step.get('uses','').startswith('actions/github-script@'):
                    self.assertIn("execFileSync('python3'",step['with']['script'])
                    self.assertIn('env:process.env',step['with']['script'])
    def test_execute_input_and_sealed_request_must_both_authorize_big_phases(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,resolver,env,objects,put=fixtures.PipelineTests().fixture(root)
            request['execution']='execute_test';raw=pipeline.roi_authority.canonical(request)
            for execute,expected in(('false','false'),('true','true')):
                output=root/('output-'+execute);output.touch()
                environment={**env,'OFFLINE_REQUEST_JSON':raw.decode(),'OFFLINE_REQUEST_SHA256':hashlib.sha256(raw).hexdigest(),
                    'OFFLINE_EXECUTE_REQUESTED':execute,'GITHUB_OUTPUT':str(output)}
                with patch.dict(os.environ,environment,clear=True),patch.object(cli,'online_validator',return_value=True),\
                    patch.object(pipeline.offline_inputs,'Resolver',return_value=resolver),\
                    patch('sys.argv',['offline_workflow','validate','--root',str(root/execute)]):
                    self.assertEqual(cli.main(),0)
                self.assertIn('execute='+expected,output.read_text())


if __name__=='__main__':unittest.main()

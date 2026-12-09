import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import offline_request as request
from dev_build_proof import canonical,sha


def fixture():
    ref={'kind':'https','url':'https://buildpack.rainbond.com/fixture/immutable.json','sha256':'a'*64,'size':1}
    identity={'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'b'*40,'workflow_path':'.github/workflows/release.yml'}
    producer={'mode':'production','intent':{'release':'v6.11.1-release','snapshot':'a'*16,'platform_tag':'v6.11.1-release'},
        'online_manifest':ref,'lock':ref,'online_gates':ref,'platform':{'producer':identity,'provenance':ref}}
    assets={'roi_assets':{'fixture':'machine output'},'runtime_kit':ref,'tools':ref,'cnb_parts':{}}
    env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'700','GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'c'*40,
        'GITHUB_WORKFLOW_REF':'goodrain/rainbond/.github/workflows/release-publish.yml@refs/heads/main'}
    return producer,assets,env


class OfflineRequestTests(unittest.TestCase):
    def test_actual_caller_identity_and_machine_outputs_are_assembled_without_metadata_inline(self):
        producer,assets,env=fixture();seen=[]
        value,raw,inputs=request.assemble(producer,assets,request.caller(env),lambda v:seen.append(v))
        self.assertEqual(value['schema_version'],2)
        self.assertEqual(value['caller']['run_id'],700)
        self.assertEqual(inputs['request_sha256'],sha(raw))
        self.assertFalse(inputs['execute'])
        self.assertEqual(len(seen),1)
        self.assertEqual(json.loads(inputs['request_json']),value)
        self.assertLessEqual(len(canonical(inputs)),request.MAX_INPUT)
        with patch.object(request,'MAX_INPUT',len(raw)-1):
            with self.assertRaises(ValueError):request.assemble(producer,assets,request.caller(env),lambda v:None)

    def test_incomplete_inputs_production_execute_and_missing_workflow_are_rejected(self):
        producer,assets,env=fixture()
        with self.assertRaises(ValueError):request.assemble(producer,{},request.caller(env),lambda v:None)
        with self.assertRaises(ValueError):request.assemble(producer,assets,request.caller(env),lambda v:None,'execute_test')
        with self.assertRaises(ValueError):request.caller({})
        with self.assertRaises(ValueError):request.dispatch({},lambda *a:{'state':'disabled'})

    def test_cli_uses_exact_pinned_C_validator_and_returned_run_receipt(self):
        producer,assets,env=fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);module=root/'contract.py';module.write_text('def validate_request(v):\n    assert v["schema_version"] == 2\n    return True\n')
            for name,value in [('producer.json',producer),('assets.json',assets)]: (root/name).write_bytes(canonical(value))
            argv=['offline_request.py','assemble','--producer',str(root/'producer.json'),'--assets',str(root/'assets.json'),
                '--contract',str(module),'--contract-sha256',sha(module.read_bytes()),'--output',str(root/'out')]
            with patch.dict(os.environ,env,clear=True),patch('sys.argv',argv):request.main()
            raw=(root/'out/request.json').read_bytes();self.assertEqual((root/'out/request.sha256').read_text().strip(),sha(raw))
            with self.assertRaises(ValueError):request.contract(module,'f'*64)
            calls=[]
            def api(method,path,body):
                calls.append((method,path,body))
                return {'path':'.github/workflows/cnb-offline-continuation.yml','state':'active'}if method=='GET'else{'workflow_run_id':900}
            receipt=request.dispatch({'request_json':raw.decode(),'request_sha256':sha(raw),'execute':False},api)
            self.assertEqual(receipt['workflow_run_id'],900)
            self.assertEqual(len(calls),2)


if __name__=='__main__':unittest.main()

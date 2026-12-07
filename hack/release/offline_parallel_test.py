import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import platform_runtime_security as security
import release_build_proof as producer
import upgrade_release_gate_test as upgrade_fixture
import platform_runtime_security_test as security_fixture


class ParallelTests(unittest.TestCase):
    def fixture(self,root):
        proof,_,identity,reference,_,store,_=upgrade_fixture.UpgradeGateTests().producer_fixture(root/'store')
        platform=reference['offline_inputs']['platform'];inputs={'platform':platform,'mode':'production','intent':{'release':'v6.13.0-release'},
            'online_manifest':{'sha256':'1'*64},'lock':{'sha256':'2'*64},'online_gates':{'fixture':'original'}}
        binding={'schema_version':1,'kind':'rainbond-release-offline-bindings','producer':identity,'mode':inputs['mode'],'intent':inputs['intent'],
            'online_manifest_sha256':'1'*64,'lock_sha256':'2'*64,'online_gate_ref':inputs['online_gates'],'native_jobs':platform['native_jobs']}
        ref=store.add('binding',{'binding.json':security.evidence.canonical(binding)},run=500)['binding.json'];proof['metadata']={ref['sha256']:ref};reference['binding_ref']=ref;reference['offline_inputs']=inputs
        file=store.add('release-producer-receipt-1',{'release-provenance.json':security.evidence.canonical(proof)},run=500)['release-provenance.json']
        reference.update(file_ref=file,artifact_id=file['artifact_id'],artifact_name=file['name'],file_sha256=file['sha256'],artifact_digest=store.artifacts[file['artifact_id']]['digest'])
        def api(path):return store.api('/'+path)
        def command(argv):
            if argv[0]=='crane':return ('sha256:'+'a'*64).encode()
            (Path(argv[argv.index('--dir')+1])/'release-provenance.json').write_bytes(security.evidence.canonical(proof));return b''
        return proof,reference,store,api,command

    # capability_id: rainbond.release.offline-upgrade-parallel-preparation
    def test_pending_parent_can_prepare_only_after_security_and_cannot_authorize_final_publication(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);proof,ref,store,api,command=self.fixture(root)
            with patch.object(security,'verify_preparation',return_value={'actual':'security-ref'})as verified:
                value=producer.fetch_reference(producer.encode(ref),'v6.13.0-release',root/'prepare',api,command,producer_only=True,preparation_only=True,resolver=store.reader)
            verified.assert_called_once_with(ref,proof,store.reader);self.assertEqual(value,proof)
            self.assertFalse(json.loads((root/'prepare/preparation-only.json').read_text())['formal_publication_authorized'])
            self.assertTrue((root/'prepare/parent-run-preparation.json').is_file());self.assertFalse((root/'prepare/parent-run-final.json').exists())
            self.assertEqual((root/'prepare/release-provenance.json').read_bytes(),security.evidence.canonical(proof))
            with self.assertRaises(ValueError):producer.fetch_reference(producer.encode(ref),'v6.13.0-release',root/'final',api,command,producer_only=True,resolver=store.reader,wait_seconds=0)
            self.assertFalse((root/'final/release-provenance.json').exists())

    def test_failed_parent_missing_security_or_flag_misuse_blocks_preparation(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);_,ref,store,api,command=self.fixture(root)
            with self.assertRaises(ValueError):producer.fetch_reference(producer.encode(ref),'v6.13.0-release',root/'misuse',api,command,preparation_only=True,resolver=store.reader)
            with patch.object(security,'verify_preparation',side_effect=ValueError('security failed')):
                with self.assertRaises(ValueError):producer.fetch_reference(producer.encode(ref),'v6.13.0-release',root/'security',api,command,producer_only=True,preparation_only=True,resolver=store.reader)
            store.runs[500,1]['status']='completed';store.runs[500,1]['conclusion']='failure'
            with self.assertRaises(ValueError):producer.fetch_reference(producer.encode(ref),'v6.13.0-release',root/'failed',api,command,producer_only=True,preparation_only=True,resolver=store.reader)

    def test_preparation_rechecks_all17_native_jobs_images_job_and_same_raw_sidecar(self):
        from offline_per_run_test import Store
        proof,original_reader,value,raws=security_fixture.PlatformSecurityTests().fixture();identity=proof['producer'];keys=[r+'/'+a for r in security.ROLES.values()for a in security.ARCHES]
        jobs=[{'id':i,'name':'native','run_id':500,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}for i in range(1,17)]
        jobs.extend([{'id':90,'name':'producer-receipt','run_id':500,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'},
                     {'id':91,'name':'images','run_id':500,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}])
        reference={'file_sha256':'f'*64,'offline_inputs':{'platform':{'producer':identity,'native_jobs':dict(zip(keys,range(1,17)))}}}
        with tempfile.TemporaryDirectory()as d:
            store=Store(d);store.run(500,status='in_progress',conclusion=None,jobs=jobs)
            for ref in proof['metadata'].values():store.https[ref['url']]=original_reader.read(ref)
            store.add('platform-runtime-security-500.1',{'platform-security.json':security.evidence.canonical(value),**raws},run=500)
            self.assertEqual(security.verify_preparation(reference,proof,store.reader)['file'],'platform-security.json')
            with self.assertRaises(ValueError):security.verify_publication(reference,proof,store.reader)
            store.runs[500,1]['status']='completed';store.runs[500,1]['conclusion']='failure'
            with self.assertRaises(ValueError):security.verify_preparation(reference,proof,store.reader)
            store.runs[500,1]['status']='in_progress';store.runs[500,1]['conclusion']=None
            store.job_rows[500,1][0]['conclusion']='failure'
            with self.assertRaises(ValueError):security.verify_preparation(reference,proof,store.reader)

    def test_workflow_parallelism_keeps_final_parent_wait_and_final_revalidation(self):
        import yaml
        root=Path(__file__).resolve().parents[2];release=yaml.safe_load((root/'.github/workflows/release.yml').read_text())
        self.assertEqual(release['jobs']['offline-handoff']['needs'],['gate','build','images']);self.assertIn('images',release['jobs']['upgrade-acceptance']['needs'])
        continuation=yaml.safe_load((root/'.github/workflows/cnb-offline-continuation.yml').read_text())
        self.assertEqual(continuation['jobs']['finalize']['timeout-minutes'],360)
        self.assertIn('19800',(root/'.github/workflows/cnb-offline-continuation.yml').read_text())
        self.assertIn('final-producer',(root/'hack/release/release_offline_publish.py').read_text())

    def test_formal_publication_refetches_final_proof_and_stops_before_publish_on_failure(self):
        import os
        import release_offline_publish as publish
        import offline_inputs,offline_wire,release_entry
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);proof={'same':'original producer bytes'};source={'online_manifest':{'immutable':'ref'}}
            for name,value in [('proof.json',proof),('producer-reference.json',{'immutable':'original-ref'}),('producer.json',source),('bindings.json',{}),('request.json',{})]:
                (root/name).write_text(json.dumps(value))
            class Reader:
                def read(self,ref):return b'{}'
            argv=['release_offline_publish.py','--mode','production','--tag','v6.13.0-release','--proof',str(root/'proof.json'),
                  '--producer',str(root/'producer.json'),'--bindings',str(root/'bindings.json'),'--request',str(root/'request.json'),
                  '--code-root',str(Path(__file__).resolve().parents[1]/'cnb-release'),'--work',str(root/'work')]
            (root/'work').mkdir()
            def final_fetch(*args,**kwargs):
                output=Path(args[2]);output.mkdir();(output/'release-provenance.json').write_bytes((root/'proof.json').read_bytes());return proof
            with patch('sys.argv',argv),patch.dict(os.environ,{'OFFLINE_READY':'true','OFFLINE_RESULT_REF':'fixture','GH_TOKEN':'fixture'}),\
                 patch.object(offline_inputs,'Resolver',return_value=Reader()),patch.object(release_entry,'API',return_value=object()),\
                 patch.object(offline_wire,'decode_ref',return_value={}),patch.object(producer,'fetch_reference',side_effect=final_fetch)as fresh,\
                 patch.object(publish,'authorize',return_value={})as authorized,patch.object(publish,'publish')as published:
                publish.main();self.assertTrue(fresh.call_args.kwargs['producer_only']);self.assertNotIn('preparation_only',fresh.call_args.kwargs)
                authorized.assert_called_once();published.assert_called_once()
            with patch('sys.argv',argv),patch.dict(os.environ,{'OFFLINE_READY':'true','OFFLINE_RESULT_REF':'fixture','GH_TOKEN':'fixture'}),\
                 patch.object(offline_inputs,'Resolver',return_value=Reader()),patch.object(release_entry,'API',return_value=object()),\
                 patch.object(producer,'fetch_reference',side_effect=ValueError('parent or security or upgrade failed')),\
                 patch.object(publish,'authorize')as authorized,patch.object(publish,'publish')as published:
                with self.assertRaises(ValueError):publish.main()
                authorized.assert_not_called();published.assert_not_called()


if __name__=='__main__':unittest.main()

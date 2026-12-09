import copy
import json
import tempfile
import unittest
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import upgrade_release_gate as gate


class UpgradeGateTests(unittest.TestCase):
    def fixture(self,architecture="amd64"):
        sources={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':str(i)*40}
                 for i,name in enumerate(gate.REPOSITORIES,1)}
        images={role:{'image':'docker.io/rainbond/'+role+':'+gate.VERSION+'@sha256:'+'a'*64,
            'children':{arch:'docker.io/rainbond/'+role+':'+gate.VERSION+'@sha256:'+digest*64 for arch,digest in [('amd64','c'),('arm64','e')]},
            'configs':{'amd64':'sha256:'+'d'*64,'arm64':'sha256:'+'f'*64}} for role in set(gate.ROLES.values())}
        proof={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':False,'tag':gate.VERSION,
               'source_origins':sources,'images':images,'registry_refs':[{'role':role,'reference':row['image'],'alias_of':None}for role,row in images.items()]}
        candidate=gate.candidate_images(proof);results=[];files={}
        for language in gate.LANGUAGES-({"php"}if architecture=="arm64"else set()):
            name=language+'-existing';row={'name':name,'language':language,'commit':'b'*40,'expected':{'kind':'retained','version':'1'}};results.append(row)
            record={'service_id':name,'git_commit':row['commit'],'pod_uid':name,'actual_response':'cnb-upgrade-accept 1','images':[{'ready':True}]}
            files[name+'-before-build.json']=copy.deepcopy(record);files[name+'-after-build.json']=copy.deepcopy(record)
        files.update({'result.json':{'actual_upgrade_executed':True,'complete':True,'architecture':architecture,'baseline':gate.BASELINE,
            'candidate':candidate,'results':results,'coverage_gaps':([{'language':'php','architecture':'arm64','kind':'unsupported'}]if architecture=='arm64'else [])},'run-status.json':{'status':'passed','expected_status':'passed',
            'actual_test_body_executed':True,'upgrade_request_acknowledged':True,'candidate_pods_verified':True},
            'candidate-pods.json':{role:{'native_digest':'sha256:'+('c'if architecture=='amd64'else'e')*64,'pods':[{'uid':role,'imageID':'sha256:'+('d'if architecture=='amd64'else'f')*64,'image':image}]}for role,image in candidate.items()}})
        return proof,files

    def producer_fixture(self,root):
        from offline_per_run_test import Store
        from release_build_proof import encode
        proof,files=self.fixture();identity={'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
        keys=[role+'/'+arch for role in gate.ROLES.values()for arch in gate.ARCHES]
        jobs=[{'id':i,'name':'native-'+key,'run_id':500,'run_attempt':1,'status':'completed','conclusion':'success','head_sha':'a'*40}for i,key in enumerate(keys,1)]
        jobs.append({'id':90,'name':'build / producer-receipt','run_id':500,'run_attempt':1,'status':'completed','conclusion':'success','head_sha':'a'*40})
        store=Store(root);store.run(500,status='in_progress',conclusion=None,jobs=jobs);proof['producer']=identity
        raw=gate.canonical(proof);ref=store.add('release-producer-receipt-1',{'release-provenance.json':raw},run=500)['release-provenance.json']
        # Generate the public reference through the real CLI: provenance is
        # nested in offline_inputs.platform, never a synthetic file_ref field.
        import release_build_proof as producer
        root=Path(root);root.mkdir(parents=True,exist_ok=True)
        metadata=root/'release-provenance.json';metadata.write_bytes(raw)
        (root/'offline-platform-inputs.json').write_bytes(gate.canonical({'platform':{
            'kind':'rainbond-normal-release-platform-producer/v2','producer':identity,
            'native_jobs':dict(zip(keys,range(1,17)))}}))
        context=root/'context.json';context.write_bytes(gate.canonical({'version':gate.VERSION}))
        output=root/'producer-output';output.write_text('')
        with patch.dict('os.environ',{'GITHUB_REPOSITORY':identity['repository'],'GITHUB_RUN_ID':'500',
            'GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,'GITHUB_WORKFLOW_SHA':'a'*40,
            'PRODUCER_ARTIFACT_ID':str(ref['artifact_id']),'PRODUCER_ARTIFACT_NAME':ref['name'],
            'PRODUCER_ARTIFACT_DIGEST':store.artifacts[ref['artifact_id']]['digest'],'GITHUB_OUTPUT':str(output)}),\
             patch.object(sys,'argv',['release_build_proof.py','reference','--context',str(context),'--metadata',str(metadata)]):
            producer.main()
        reference=producer.decode(output.read_text().strip().split('=',1)[1])
        self.assertNotIn('file_ref',reference)
        self.assertEqual(reference['offline_inputs']['platform']['provenance'],ref)
        env={'GITHUB_REPOSITORY':identity['repository'],'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,
             'EXPECTED_SOURCES':json.dumps(gate.source_commits(proof))}
        return proof,files,identity,reference,env,store,encode(reference)

    def test_same_in_progress_parent_requires_all17_successful_native_and_aggregate_jobs(self):
        with tempfile.TemporaryDirectory()as d:
            proof,_,identity,reference,env,store,encoded=self.producer_fixture(d)
            result=gate.current_producer(encoded,env,store.reader)
            self.assertEqual(result[4],identity);self.assertEqual(result[3],gate.source_commits(proof))
            store.job_rows[500,1][0]['conclusion']='failure'
            with self.assertRaises(ValueError):gate.current_producer(encoded,env,store.reader)


    def test_synthetic_top_level_file_ref_cannot_replace_original_nested_provenance(self):
        from release_build_proof import encode
        with tempfile.TemporaryDirectory()as d:
            _,_,_,reference,env,store,_=self.producer_fixture(d)
            reference['file_ref']=reference['offline_inputs']['platform'].pop('provenance')
            with self.assertRaises(ValueError):gate.current_producer(encode(reference),env,store.reader)

    def test_publication_rechecks_original_gate_and_real_completed_upgrade_artifacts(self):
        with tempfile.TemporaryDirectory()as d:
            proof,files,identity,reference,env,store,_=self.producer_fixture(d)
            store.run(600,path='.github/workflows/'+gate.WORKFLOW,jobs=[{'id':201+i,'name':'upgrade ('+arch+')','run_id':600,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}for i,arch in enumerate(gate.ARCHES)])
            refs={arch:store.add('isolated-upgrade-'+arch+'-1',{name:gate.canonical(value)for name,value in self.fixture(arch)[1].items()},run=600)['result.json']for arch in gate.ARCHES}
            binding={'schema_version':2,'kind':'real-612-613-upgrade-gate','ready':True,'producer':identity,'producer_file_sha256':reference['file_sha256'],
                     'candidate':gate.candidate_images(proof),'source_commits':gate.source_commits(proof),'upgrade_result_refs':refs}
            store.add('release-upgrade-gate-500.1',{'upgrade-gate.json':gate.canonical(binding)},run=500)
            gate_job={'id':91,'name':'upgrade-acceptance','run_id':500,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}
            store.run(500,jobs=store.job_rows[500,1]+[gate_job])
            ref=gate.verify_publication(reference,proof,store.reader);self.assertEqual(ref['file'],'upgrade-gate.json')
            store.runs[600,1]['conclusion']='failure'
            with self.assertRaises(ValueError):gate.verify_publication(reference,proof,store.reader)
            store.runs[600,1]['conclusion']='success';store.job_rows[500,1][-1]['conclusion']='skipped'
            with self.assertRaises(ValueError):gate.verify_publication(reference,proof,store.reader)

    def test_original_producer_consumer_requires_upgrade_and_preserves_raw_provenance_bytes(self):
        import release_build_proof as producer
        import platform_runtime_security
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);proof,_,_,reference,_,store,encoded=self.producer_fixture(root/'store')
            store.run(500,jobs=store.job_rows[500,1])
            def api(path):
                if '/git/ref/tags/'in path:return {'object':{'type':'commit','sha':proof['source_origins']['rainbond']['commit']}}
                return store.api('/'+path)
            def command(argv):
                if argv[0]=='crane':return ('sha256:'+'a'*64).encode()
                (Path(argv[argv.index('--dir')+1])/'release-provenance.json').write_bytes(gate.canonical(proof));return b''
            with patch.object(gate,'verify_publication',return_value={'verified':'immutable-ref'})as verified,\
                 patch.object(platform_runtime_security,'verify_publication',return_value={'verified':'platform-ref'}):
                producer.fetch_reference(encoded,gate.VERSION,root/'out',api,command,resolver=store.reader)
            verified.assert_called_once_with(reference,proof,store.reader)
            self.assertEqual((root/'out/release-provenance.json').read_bytes(),gate.canonical(proof))
            with patch.object(gate,'verify_publication',side_effect=ValueError('upgrade failed')),\
                 patch.object(platform_runtime_security,'verify_publication',return_value={'verified':'platform-ref'}):
                with self.assertRaises(ValueError):producer.fetch_reference(encoded,gate.VERSION,root/'blocked',api,command,resolver=store.reader)
            self.assertFalse((root/'blocked/release-provenance.json').exists())

    # capability_id: rainbond.release.real-upgrade-gate
    def test_real_six_language_build_and_candidate_pod_evidence_matches_the_five_role_producer(self):
        proof,files=self.fixture();candidate=gate.candidate_images(proof)
        self.assertEqual(set(candidate),{'rbd-api','rbd-app-ui','rbd-worker','rbd-chaos','rbd-mq'})
        self.assertEqual(candidate['rbd-app-ui'],proof['images']['rainbond']['image'])
        self.assertEqual(gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))['complete'],True)

    def test_changed_digest_source_scope_or_test_producer_cannot_authorize_upgrade(self):
        proof,_=self.fixture()
        for mutate in (lambda p:p.update(test_only=True),lambda p:p.update(tag='v6.12.0-release'),
                       lambda p:p['registry_refs'].clear(),lambda p:p['images']['rainbond'].update(image='docker.io/example/other:v1@sha256:'+'a'*64)):
            bad=copy.deepcopy(proof);mutate(bad)
            with self.assertRaises(ValueError):gate.candidate_images(bad)

    def test_incomplete_failed_or_other_candidate_upgrade_fails_closed(self):
        proof,original=self.fixture();candidate=gate.candidate_images(proof)
        mutations=[lambda f:f['result.json'].update(actual_upgrade_executed=False),lambda f:f['result.json'].update(complete=False),
            lambda f:f['result.json'].update(coverage_gaps=[{'kind':'not_exercised'}]),lambda f:f['result.json']['candidate'].update({'rbd-api':candidate['rbd-mq']}),
            lambda f:f['run-status.json'].update(status='failed'),lambda f:f['result.json']['results'].pop(),
            lambda f:f['result.json'].update(test_only=True),lambda f:f['result.json'].update(execution_test_only=True),
            lambda f:f['result.json'].update(platform_deployed=False),
            lambda f:f['candidate-pods.json']['rbd-api']['pods'][0].update(image=candidate['rbd-mq']),
            lambda f:f.pop('java-existing-before-build.json'),lambda f:f['java-existing-after-build.json'].update(service_id='recreated')]
        for mutate in mutations:
            bad=copy.deepcopy(original);mutate(bad)
            with self.assertRaises((ValueError,KeyError)):gate.validate_upgrade(bad.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))

    def test_sources_must_match_all_four_reviewed_candidate_commits(self):
        proof,_=self.fixture();expected={name:row['commit']for name,row in proof['source_origins'].items()}
        self.assertEqual(gate.source_commits(proof,expected),expected)
        expected['rainbond']='f'*40
        with self.assertRaises(ValueError):gate.source_commits(proof,expected)


    def test_native_arm_upgrade_accepts_only_explicit_php_support_boundary(self):
        proof,files=self.fixture('arm64');candidate=gate.candidate_images(proof)
        self.assertTrue(gate.validate_upgrade(files.__getitem__,candidate,'arm64',gate.candidate_native(proof,'arm64'))['complete'])
        for gaps in ([],[{'language':'nodejs','architecture':'arm64','kind':'unsupported'}],
                     [{'language':'php','architecture':'arm64','kind':'not_exercised'}]):
            bad=copy.deepcopy(files);bad['result.json']['coverage_gaps']=gaps
            with self.assertRaises(ValueError):gate.validate_upgrade(bad.__getitem__,candidate,'arm64',gate.candidate_native(proof,'arm64'))

    def test_observed_native_digest_and_image_id_must_belong_to_producer_architecture(self):
        proof,files=self.fixture();candidate=gate.candidate_images(proof);native=gate.candidate_native(proof,'amd64')
        for mutate in (lambda f:f['candidate-pods.json']['rbd-api'].update(native_digest='sha256:'+'e'*64),
                       lambda f:f['candidate-pods.json']['rbd-api']['pods'][0].update(imageID='unrelated-image'),
                       lambda f:f['candidate-pods.json']['rbd-api']['pods'][0].update(imageID='sha256:'+'f'*64)):
            bad=copy.deepcopy(files);mutate(bad)
            with self.assertRaises(ValueError):gate.validate_upgrade(bad.__getitem__,candidate,'amd64',native)

    def test_current_producer_rejects_non_main_branch_or_non_dispatch_event(self):
        for key,value in [('head_branch','review-branch'),('event','pull_request')]:
            with tempfile.TemporaryDirectory()as d:
                _,_,_,_,env,store,encoded=self.producer_fixture(d)
                store.runs[500,1][key]=value
                with self.assertRaises(ValueError):gate.current_producer(encoded,env,store.reader)

    def test_child_requires_both_original_native_jobs_and_ref_architecture(self):
        with tempfile.TemporaryDirectory()as d:
            proof,_,_,_,_,store,_=self.producer_fixture(d)
            jobs=[{'id':201+i,'name':'upgrade ('+arch+')','run_id':600,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}for i,arch in enumerate(gate.ARCHES)]
            store.run(600,path='.github/workflows/'+gate.WORKFLOW,jobs=jobs)
            refs={arch:store.add('isolated-upgrade-'+arch+'-1',{name:gate.canonical(value)for name,value in self.fixture(arch)[1].items()},run=600)['result.json']for arch in gate.ARCHES}
            gate.verify_children(refs,'a'*40,proof,store.reader)
            for mutate in (lambda r:r.pop('arm64'),lambda r:r.update(arm64=r['amd64']),
                           lambda r:r['arm64'].update(run_id=601),lambda r:r['arm64'].update(attempt=2),
                           lambda r:r['arm64'].update(repository='elsewhere/rainbond')):
                bad=copy.deepcopy(refs);mutate(bad)
                with self.assertRaises(ValueError):gate.verify_children(bad,'a'*40,proof,store.reader)
            store.job_rows[600,1][-1]['conclusion']='skipped'
            with self.assertRaises(ValueError):gate.verify_children(refs,'a'*40,proof,store.reader)


    def test_candidate_native_requires_original_children_and_config_digests_for_each_architecture(self):
        proof,_=self.fixture()
        for mutate in (lambda p:p['images']['rbd-api']['children'].pop('arm64'),
                       lambda p:p['images']['rbd-api']['configs'].update(arm64='unknown'),
                       lambda p:p['images']['rbd-api']['children'].update(arm64='docker.io/other/image@sha256:'+'e'*64)):
            bad=copy.deepcopy(proof);mutate(bad)
            with self.assertRaises(ValueError):gate.candidate_native(bad,'arm64')
        with self.assertRaises(ValueError):gate.candidate_native(proof,'riscv64')

    def test_upgrade_cannot_use_an_unrelated_architecture_result_or_failed_original_run(self):
        with tempfile.TemporaryDirectory()as d:
            proof,_,_,_,_,store,_=self.producer_fixture(d)
            jobs=[{'id':201+i,'name':'upgrade ('+arch+')','run_id':600,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}for i,arch in enumerate(gate.ARCHES)]
            store.run(600,path='.github/workflows/'+gate.WORKFLOW,jobs=jobs)
            refs={arch:store.add('isolated-upgrade-'+arch+'-1',{name:gate.canonical(value)for name,value in self.fixture('amd64')[1].items()},run=600)['result.json']for arch in gate.ARCHES}
            with self.assertRaises(ValueError):gate.verify_children(refs,'a'*40,proof,store.reader)
            for key,value in [('head_sha','b'*40),('head_branch','old-green'),('conclusion','failure'),('status','in_progress')]:
                saved=copy.deepcopy(store.runs[600,1]);store.runs[600,1][key]=value
                with self.assertRaises(ValueError):gate.verify_child(refs['amd64'],'a'*40,proof,store.reader,'amd64')
                store.runs[600,1]=saved

    def test_dispatch_always_includes_arm_and_binds_both_result_artifacts(self):
        with tempfile.TemporaryDirectory()as d:
            proof,files,identity,reference,env,store,encoded=self.producer_fixture(d)
            env.update(RUNNER_TEMP=d,PRODUCER_REF_AP=encoded)
            receipt={'repository':'goodrain/rainbond','workflow':gate.WORKFLOW,'run_id':600,'attempt':1}
            refs={arch:{'run_id':600,'attempt':1,'name':'isolated-upgrade-'+arch+'-1'}for arch in gate.ARCHES}
            with patch.dict('os.environ',env,clear=True),patch.object(gate.offline_inputs,'Resolver',return_value=store.reader),\
                 patch.object(gate.workflow_receipts,'dispatch',return_value=receipt)as dispatch,\
                 patch.object(gate.workflow_receipts,'result',side_effect=[(files['result.json'],refs[arch])for arch in gate.ARCHES]),\
                 patch.object(gate,'verify_children')as verified:
                gate.main()
            self.assertIs(dispatch.call_args.args[1]['include_arm'],True)
            verified.assert_called_once_with(refs,identity['source_sha'],proof,store.reader)
            output=json.loads((Path(d)/'release-upgrade-gate/upgrade-gate.json').read_text())
            self.assertEqual(output['schema_version'],2);self.assertEqual(output['upgrade_result_refs'],refs)


if __name__=='__main__':unittest.main()

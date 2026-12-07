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
    def fixture(self):
        sources={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':str(i)*40}
                 for i,name in enumerate(gate.REPOSITORIES,1)}
        images={role:{'image':'docker.io/rainbond/'+role+':'+gate.VERSION+'@sha256:'+'a'*64}for role in set(gate.ROLES.values())}
        proof={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':False,'tag':gate.VERSION,
               'source_origins':sources,'images':images,'registry_refs':[{'role':role,'reference':row['image'],'alias_of':None}for role,row in images.items()]}
        candidate=gate.candidate_images(proof);results=[];files={}
        for language in gate.LANGUAGES:
            name=language+'-existing';row={'name':name,'language':language,'commit':'b'*40,'expected':{'kind':'retained','version':'1'}};results.append(row)
            record={'service_id':name,'git_commit':row['commit'],'pod_uid':name,'actual_response':'cnb-upgrade-accept 1','images':[{'ready':True}]}
            files[name+'-before-build.json']=copy.deepcopy(record);files[name+'-after-build.json']=copy.deepcopy(record)
        files.update({'result.json':{'actual_upgrade_executed':True,'complete':True,'architecture':'amd64','baseline':gate.BASELINE,
            'candidate':candidate,'results':results,'coverage_gaps':[]},'run-status.json':{'status':'passed','expected_status':'passed',
            'actual_test_body_executed':True,'upgrade_request_acknowledged':True,'candidate_pods_verified':True},
            'candidate-pods.json':{role:{'native_digest':'sha256:'+'c'*64,'pods':[{'uid':role,'imageID':'sha256:'+'d'*64,'image':image}]}for role,image in candidate.items()}})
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
        reference={'schema_version':1,'repository':identity['repository'],'run_id':'500','run_attempt':1,'workflow_source':'a'*40,'version':gate.VERSION,
            'artifact_id':ref['artifact_id'],'artifact_name':ref['name'],'artifact_digest':store.artifacts[ref['artifact_id']]['digest'],
            'file_name':ref['file'],'file_sha256':ref['sha256'],'file_ref':ref,
            'offline_inputs':{'platform':{'producer':identity,'native_jobs':dict(zip(keys,range(1,17)))}}}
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

    def test_publication_rechecks_original_gate_and_real_completed_upgrade_artifacts(self):
        with tempfile.TemporaryDirectory()as d:
            proof,files,identity,reference,env,store,_=self.producer_fixture(d)
            store.run(600,path='.github/workflows/'+gate.WORKFLOW,jobs=[{'id':201,'name':'upgrade (amd64)','run_id':600,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}])
            refs=store.add('isolated-upgrade-amd64-1',{name:gate.canonical(value)for name,value in files.items()},run=600)
            binding={'schema_version':1,'kind':'real-612-613-upgrade-gate','ready':True,'producer':identity,'producer_file_sha256':reference['file_sha256'],
                     'candidate':gate.candidate_images(proof),'source_commits':gate.source_commits(proof),'upgrade_result_ref':refs['result.json']}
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
        self.assertEqual(gate.validate_upgrade(files.__getitem__,candidate)['complete'],True)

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
            lambda f:f['candidate-pods.json']['rbd-api']['pods'][0].update(image=candidate['rbd-mq']),
            lambda f:f.pop('java-existing-before-build.json'),lambda f:f['java-existing-after-build.json'].update(service_id='recreated')]
        for mutate in mutations:
            bad=copy.deepcopy(original);mutate(bad)
            with self.assertRaises((ValueError,KeyError)):gate.validate_upgrade(bad.__getitem__,candidate)

    def test_sources_must_match_all_four_reviewed_candidate_commits(self):
        proof,_=self.fixture();expected={name:row['commit']for name,row in proof['source_origins'].items()}
        self.assertEqual(gate.source_commits(proof,expected),expected)
        expected['rainbond']='f'*40
        with self.assertRaises(ValueError):gate.source_commits(proof,expected)

    def test_formal_workflow_waits_for_upgrade_before_both_publication_paths(self):
        import yaml
        root=Path(__file__).resolve().parents[2];value=yaml.safe_load((root/'.github/workflows/release.yml').read_text())
        for job in ('draft','go'):
            self.assertIn('upgrade-acceptance',value['jobs'][job]['needs'])
            self.assertIn("needs.upgrade-acceptance.result == 'success'",value['jobs'][job]['if'])
        self.assertNotIn('upgrade-acceptance',value['jobs']['offline-handoff']['needs'])
        self.assertEqual(value['jobs']['go']['environment'],'release-go')
        self.assertTrue(any('release_entry.py gate' in step.get('run','')for step in value['jobs']['gate']['steps']))


if __name__=='__main__':unittest.main()

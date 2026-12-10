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
        proof['registry_refs'] += [{'role':role,'reference':row['image'].replace('docker.io/rainbond/','registry.cn-hangzhou.aliyuncs.com/goodrain/'),
            'alias_of':row['image']}for role,row in images.items()if role!='rainbond-ui']
        candidate=gate.candidate_images(proof);results=[];files={}
        for language in gate.LANGUAGES-({"php"}if architecture=="arm64"else set()):
            name=language+'-existing';row={'name':name,'language':language,'commit':'b'*40,'expected':{'kind':'retained','version':'1'}};results.append(row)
            record={'service_id':name,'git_commit':row['commit'],'pod_uid':name,'actual_response':'cnb-upgrade-accept 1','images':[{'ready':True}]}
            files[name+'-before-build.json']=copy.deepcopy(record);files[name+'-after-build.json']=copy.deepcopy(record)
        files.update({'result.json':{'actual_upgrade_executed':True,'complete':True,'architecture':architecture,'baseline':gate.BASELINE,
            'candidate':candidate,'results':results,'coverage_gaps':([{'language':'php','architecture':'arm64','kind':'unsupported'}]if architecture=='arm64'else [])},'run-status.json':{'status':'passed','expected_status':'passed',
            'actual_test_body_executed':True,'upgrade_request_acknowledged':True,'candidate_pods_verified':True},
            'candidate-pods.json':{role:{'native_digest':'sha256:'+('c'if architecture=='amd64'else'e')*64,'pods':[{'uid':role,'imageID':'sha256:'+('d'if architecture=='amd64'else'f')*64,'image':image}]}for role,image in candidate.items()}})
        mq_image='registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:v6.12.0-release'
        snapshot={'schema_version':1,'kind':'rainbond-mq-retention-snapshot',
            'scope':{'operation':'online-upgrade','updated_components':['rbd-api','rbd-app-ui','rbd-chaos','rbd-worker'],
                'retained_component':'rbd-mq','policy':'retain-original-process'},
            'namespace':{'name':'rbd-system','uid':'mq-namespace'},
            'component':{'name':'rbd-mq','uid':'mq-cr','generation':2,'image':mq_image,'spec_sha256':'8'*64},
            'deployment':{'name':'rbd-mq','uid':'mq-workload','generation':3,'template_sha256':'9'*64},
            'pods':[{'uid':'mq-pod','name':'rbd-mq-original','node_name':'native-1',
                'container':{'name':'rbd-mq','container_id':'containerd://'+'1'*64,
                    'image_id':'registry.example/rbd-mq@sha256:'+'2'*64,
                    'running_started_at':'2026-12-09T12:00:00Z','restart_count':0,'ready':True}}]}
        files['result.json']['retained_components']={'rbd-mq':{'before':copy.deepcopy(snapshot),'after':copy.deepcopy(snapshot)}}
        files['result.json']['updated_components']=copy.deepcopy(files['candidate-pods.json'])
        return proof,files

    def test_updated_component_receipt_cannot_be_missing_or_claim_different_roles(self):
        proof,original=self.fixture()
        for replacement in (None, {}, {'rbd-mq': {}}, {'rbd-api': {}}):
            files=copy.deepcopy(original)
            if replacement is None:files['result.json'].pop('updated_components')
            else:files['result.json']['updated_components']=replacement
            with self.subTest(updated=replacement),self.assertRaises(ValueError):
                gate.validate_upgrade(files.__getitem__,gate.candidate_images(proof),'amd64',gate.candidate_native(proof,'amd64'))

    def test_candidate_policy_matches_the_one_canonical_upgrade_mapping(self):
        self.assertEqual(gate.UPGRADE_ROLES, gate._policy.UPGRADE_COMPONENTS)
        self.assertNotIn('rbd-mq', gate.UPGRADE_ROLES)
        self.assertIn('docker.io/rainbond/rbd-mq', gate._policy.RELEASE_IMAGES)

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
    def test_four_updated_roles_keep_the_complete_producer_and_require_six_language_business_evidence(self):
        proof,files=self.fixture();candidate=gate.candidate_images(proof)
        self.assertEqual(set(candidate),{'rbd-api','rbd-app-ui','rbd-worker','rbd-chaos'})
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
            lambda f:f['result.json'].update(coverage_gaps=[{'kind':'not_exercised'}]),lambda f:f['result.json']['candidate'].update({'rbd-api':candidate['rbd-worker']}),
            lambda f:f['run-status.json'].update(status='failed'),lambda f:f['result.json']['results'].pop(),
            lambda f:f['result.json'].update(test_only=True),lambda f:f['result.json'].update(execution_test_only=True),
            lambda f:f['result.json'].update(platform_deployed=False),
            lambda f:f['candidate-pods.json']['rbd-api']['pods'][0].update(image=candidate['rbd-worker']),
            lambda f:f.pop('java-existing-before-build.json'),lambda f:f['java-existing-after-build.json'].update(service_id='recreated')]
        for mutate in mutations:
            bad=copy.deepcopy(original);mutate(bad)
            with self.assertRaises((ValueError,KeyError)):gate.validate_upgrade(bad.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))


    def test_updated_targets_exclude_mq_but_original_eight_role_fifteen_ref_producer_is_complete(self):
        proof, _ = self.fixture()
        self.assertEqual(len(proof['images']), 8); self.assertEqual(len(proof['registry_refs']), 15)
        self.assertIn('rbd-mq', proof['images'])
        self.assertNotIn('rbd-mq', gate.candidate_images(proof))
        self.assertEqual(set(gate.candidate_native(proof, 'amd64')), set(gate.UPGRADE_ROLES))
        for mutate in (lambda value:value['images'].pop('rbd-mq'),
                       lambda value:value['registry_refs'].pop(),
                       lambda value:value['registry_refs'].append(copy.deepcopy(value['registry_refs'][0])),
                       lambda value:value['images']['rbd-mq'].update(image='docker.io/rainbond/rbd-mq:v6.12.0-release@sha256:'+'a'*64)):
            value=copy.deepcopy(proof); mutate(value)
            with self.assertRaises(ValueError):gate.candidate_images(value)

    def test_retained_mq_requires_original_runtime_process_identity_not_just_the_same_image(self):
        proof, original = self.fixture(); candidate=gate.candidate_images(proof)
        mutations=[lambda x:x['namespace'].update(uid='another-namespace'),
            lambda x:x['component'].update(spec_sha256='7'*64),lambda x:x['component'].update(uid='another-cr'),
            lambda x:x['component'].update(generation=3),
            lambda x:x['component'].update(image='registry.example/rbd-mq:another'),
            lambda x:x['deployment'].update(name='rbd-worker'),
            lambda x:x['deployment'].update(uid='another-workload'),
            lambda x:x['deployment'].update(generation=4),
            lambda x:x['deployment'].update(template_sha256='8'*64),
            lambda x:x['pods'][0].update(uid='recreated-pod'),
            lambda x:x['pods'][0]['container'].update(name='rbd-worker'),
            lambda x:x['pods'][0].update(node_name='moved-node'),
            lambda x:x['pods'][0]['container'].update(container_id='containerd://'+'3'*64),
            lambda x:x['pods'][0]['container'].update(image_id='registry.example/rbd-mq@sha256:'+'4'*64),
            lambda x:x['pods'][0]['container'].update(running_started_at='2026-12-09T13:00:00Z'),
            lambda x:x['pods'][0]['container'].update(restart_count=1)]
        for index,mutate in enumerate(mutations):
            with self.subTest(identity=index):
                files=copy.deepcopy(original); mutate(files['result.json']['retained_components']['rbd-mq']['after'])
                with self.assertRaises(ValueError):
                    gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))

    def test_retained_mq_fields_must_be_complete_and_typed_even_when_before_and_after_match(self):
        proof, original = self.fixture(); candidate=gate.candidate_images(proof)
        mutations=[lambda x:x.update(schema_version=True),lambda x:x.update(kind='claim-only'),
            lambda x:x['scope'].update(operation='unrelated-operation'),
            lambda x:x['scope']['updated_components'].append('rbd-mq'),
            lambda x:x['scope']['updated_components'].reverse(),
            lambda x:x['scope'].update(retained_component='rbd-worker'),
            lambda x:x['scope'].update(policy='same-image-only'),
            lambda x:x['namespace'].update(name='other-system'),
            lambda x:x['component'].update(name='rbd-worker'),
            lambda x:x['component'].update(spec_sha256='unknown'),lambda x:x['component'].pop('uid'),lambda x:x['component'].update(uid=''),
            lambda x:x['component'].update(generation=True),lambda x:x['component'].update(generation=0),
            lambda x:x['deployment'].update(name='rbd-worker'),lambda x:x['deployment'].update(generation=True),
            lambda x:x['deployment'].update(template_sha256='not-a-hash'),
            lambda x:x['component'].update(image='invalid@'),
            lambda x:x.update(pods=[]),lambda x:x['pods'].append(copy.deepcopy(x['pods'][0])),
            lambda x:x['pods'][0]['container'].pop('running_started_at'),
            lambda x:x['pods'][0]['container'].update(name='Invalid Container'),
            lambda x:x['pods'][0]['container'].update(container_id='unknown'),
            lambda x:x['pods'][0]['container'].update(image_id='unknown'),
            lambda x:x['pods'][0]['container'].update(running_started_at='2026-02-30T12:00:00Z'),
            lambda x:x['pods'][0]['container'].update(running_started_at='2026-12-09T12:00:00'),
            lambda x:x['pods'][0]['container'].update(ready=False),
            lambda x:x['pods'][0].update(name=''),lambda x:x['pods'][0].update(node_name=''),
            lambda x:x['pods'][0]['container'].update(restart_count=True),
            lambda x:x['pods'][0]['container'].update(restart_count=-1)]
        for index,mutate in enumerate(mutations):
            with self.subTest(field=index):
                files=copy.deepcopy(original); state=files['result.json']['retained_components']['rbd-mq']
                mutate(state['before']);state['after']=copy.deepcopy(state['before'])
                with self.assertRaises(ValueError):
                    gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))

    def test_only_mq_may_be_retained_and_a_four_target_request_cannot_claim_an_extra_updated_role(self):
        proof, original = self.fixture(); candidate=gate.candidate_images(proof)
        for mutate in (lambda x:x['result.json'].pop('retained_components'),
                       lambda x:x['result.json']['retained_components'].clear(),
                       lambda x:x['result.json']['retained_components'].update({'rbd-worker':copy.deepcopy(x['result.json']['retained_components']['rbd-mq'])}),
                       lambda x:x['result.json']['retained_components']['rbd-mq'].pop('after')):
            files=copy.deepcopy(original);mutate(files)
            with self.assertRaises(ValueError):
                gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))
        files=copy.deepcopy(original); bad_candidate=dict(candidate,**{'rbd-mq':proof['images']['rbd-mq']['image']})
        files['result.json']['candidate']=bad_candidate
        files['candidate-pods.json']['rbd-mq']=copy.deepcopy(files['candidate-pods.json']['rbd-worker'])
        native=gate.candidate_native(proof,'amd64');native['rbd-mq']=copy.deepcopy(native['rbd-worker'])
        with self.assertRaises(ValueError):gate.validate_upgrade(files.__getitem__,bad_candidate,'amd64',native)


    def test_actual_named_primary_and_known_runtime_opaque_ids_are_retained_without_changing_role(self):
        proof, original=self.fixture();candidate=gate.candidate_images(proof)
        for runtime in ('containerd','docker','cri-o'):
            with self.subTest(runtime=runtime):
                files=copy.deepcopy(original)
                for state in files['result.json']['retained_components']['rbd-mq'].values():
                    self.assertEqual(state['component']['name'],'rbd-mq')
                    self.assertEqual(state['deployment']['name'],'rbd-mq')
                    state['pods'][0]['container'].update(name='actual-queue-server',
                        container_id=runtime+'://Actual.runtime_id-12:34')
                self.assertTrue(gate.validate_upgrade(files.__getitem__,candidate,'amd64',
                    gate.candidate_native(proof,'amd64'))['complete'])

    def test_primary_name_or_runtime_id_changes_and_invalid_opaque_ids_cannot_claim_retention(self):
        proof, original=self.fixture();candidate=gate.candidate_images(proof)
        for field,value in (('name','actual-queue-server'),('container_id','docker://different-process')):
            files=copy.deepcopy(original)
            files['result.json']['retained_components']['rbd-mq']['after']['pods'][0]['container'][field]=value
            with self.subTest(changed=field),self.assertRaises(ValueError):
                gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))
        for field,value in (('name',''),('name','Bad-Container'),('name','a'*64),
                            ('container_id',''),('container_id','containerd://'),('container_id','runc://process'),
                            ('container_id','containerd://has space'),('container_id','docker://'+'a'*257)):
            files=copy.deepcopy(original)
            for state in files['result.json']['retained_components']['rbd-mq'].values():
                state['pods'][0]['container'][field]=value
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))

    def test_retained_pod_set_is_order_independent_but_cannot_reuse_one_process_for_two_pods(self):
        proof, files = self.fixture();candidate=gate.candidate_images(proof)
        retained=files['result.json']['retained_components']['rbd-mq']
        second=copy.deepcopy(retained['before']['pods'][0]);second['uid']='mq-second-pod';second['name']='rbd-mq-second'
        second['container']['container_id']='containerd://'+'3'*64
        retained['before']['pods'].append(second);retained['after']=copy.deepcopy(retained['before'])
        retained['after']['pods'].reverse()
        self.assertTrue(gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))['complete'])
        for state in retained.values():state['pods'][1]['container']['container_id']=state['pods'][0]['container']['container_id']
        with self.assertRaises(ValueError):gate.validate_upgrade(files.__getitem__,candidate,'amd64',gate.candidate_native(proof,'amd64'))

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

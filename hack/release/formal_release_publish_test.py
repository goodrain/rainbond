import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import formal_release_publish as gate
from dev_build_proof import canonical
from offline_per_run_test import Store


class FormalPublicationTests(unittest.TestCase):
    def fixture(self, root):
        from install_smoke_test import InstallSmokeTests
        from install_smoke import image_identity,installed_pods
        store=Store(root)
        identity={'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
        proof={'tag':'v6.13.0-release','producer':identity,'source_origins':{'rainbond-console':{'commit':'b'*40,'kind':'git'}},'images':{}}
        jobs=[];store.run(500,jobs=[])
        index,pods,_=InstallSmokeTests().fixture()
        self.index_digest='sha256:'+gate.sha(index)
        store.add('standalone-index-1',{'manifest.json':index},run=500)
        self.registry_digests={'registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond:'+proof['tag']+'-k3s':self.index_digest}
        for role in ('rbd-api','rainbond','rbd-mq'):
            is_mq=role=='rbd-mq'
            source_native={arch:'sha256:'+(('6'if arch=='amd64'else'7')if is_mq else'e')*64 for arch in ('amd64','arm64')}
            configs={arch:'sha256:'+(('8'if arch=='amd64'else'9')if is_mq else'3')*64 for arch in ('amd64','arm64')}
            image={'image':'docker.io/rainbond/'+role+':'+proof['tag']+'@sha256:'+('d'if is_mq else'e')*64,
                'children':{arch:'docker.io/rainbond/'+role+'@'+source_native[arch]for arch in ('amd64','arm64')},'configs':configs}
            proof['images'][role]=image
            conversion={'kind':'rainbond-esgz-conversion','version':proof['tag'],'producer':identity,'source_image':image['image'],
                'source_native':source_native,'source_config_digest':configs,
                'test_only':False,'ready':True,'output':{'index_digest':'sha256:'+('c'if is_mq else'4')*64,
                    'native':{arch:{'config_digest':configs[arch],
                        'manifest_digest':'sha256:'+(('a'if arch=='amd64'else'b')if is_mq else'5')*64}for arch in ('amd64','arm64')}}}
            self.registry_digests['registry.cn-hangzhou.aliyuncs.com/goodrain/'+role+':'+proof['tag']+'-esgz']=conversion['output']['index_digest']
            store.add('esgz-'+role+'-1',{'esgz.json':canonical(conversion)},run=500)
        for i,arch in enumerate(('amd64','arm64')):
            jobs.append({'id':10+i,'name':'smoke / install ('+arch+')','run_id':500,'run_attempt':1,'status':'completed','conclusion':'success','head_sha':'a'*40})
            image=image_identity(index,arch,proof['tag'])
            native_pods=copy.deepcopy(pods)
            for pod in native_pods['items']:
                if pod['metadata']['labels']['name']=='rbd-mq':
                    pod['metadata']['uid']='new-mq-'+arch
                    pod['status']['containerStatuses'][0]['imageID']='containerd://'+proof['images']['rbd-mq']['configs'][arch]
            body={'kind':'rainbond-standalone-install-smoke','version':proof['tag'],'architecture':arch,
                'producer':{k:v for k,v in identity.items()if k!='workflow_path'},'actual_install_executed':True,'installer_executed':True,'entrypoints_sha256':gate.sha(b'bound entrypoints'),'platform_deployed':True,
                'test_only':False,'ready':True,'api_reachable':True,'console_reachable':True,'console_sha':'b'*40,
                'standalone_chart_sha':'c'*40,'image':image,'pods':installed_pods(native_pods,proof['tag'])}
            store.add('install-smoke-'+arch+'-1',{'install-smoke.json':canonical(body)},run=500)
            source={'VERSION':proof['tag'],'ARCH':arch,'IMAGE_DIGEST':image['native_digest'],'CONSOLE_SHA':'b'*40,'CHART_SHA':'c'*40,
                'producer':{'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,'GITHUB_REPOSITORY':'goodrain/rainbond'}}
            store.add('standalone-digest-'+arch,{'standalone-source.json':canonical(source)},run=500)
        store.run(500,jobs=jobs)
        return proof,store

    def registry_digest(self,image):
        return self.registry_digests[image]

    # capability_id: rainbond.release.formal-publication
    def test_actual_both_arch_installations_and_anonymous_k3s_digest_are_required(self):
        with tempfile.TemporaryDirectory()as d:
            proof,store=self.fixture(d)
            self.assertEqual(set(gate.verify_installations(proof,store.reader,self.registry_digest)),{'amd64','arm64'})
            with self.assertRaises(ValueError):gate.verify_installations(proof,store.reader,lambda _: 'sha256:'+'f'*64)
            store.job_rows[500,1][0]['conclusion']='skipped'
            with self.assertRaises(ValueError):gate.verify_installations(proof,store.reader,self.registry_digest)

    def test_installation_cannot_use_other_source_or_placeholder(self):
        with tempfile.TemporaryDirectory()as d:
            proof,store=self.fixture(d)
            proof['source_origins']['rainbond-console']['commit']='f'*40
            with self.assertRaises(ValueError):gate.verify_installations(proof,store.reader,self.registry_digest)

    def test_fresh_install_without_mq_or_with_a_retained_old_mq_cannot_authorize_publication(self):
        from install_smoke_test import InstallSmokeTests
        from upgrade_release_gate_test import UpgradeGateTests
        retained=UpgradeGateTests().fixture()[1]['result.json']['retained_components']['rbd-mq']
        for failure in ('missing-mq','old-mq','retained-snapshot'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory()as directory:
                proof,store=self.fixture(directory);original=gate.artifact
                def altered(identity,name,filename,reader,**kwargs):
                    value=original(identity,name,filename,reader,**kwargs)
                    if name=='install-smoke-amd64-1':
                        if failure=='missing-mq':value['pods'].pop('rbd-mq',None)
                        elif failure=='old-mq':
                            mq=InstallSmokeTests().pod('rbd-mq','rbd-mq')
                            mq['spec']['containers'][0]['image']='registry.example/rbd-mq:v6.12.0-release'
                            mq['status']['containerStatuses'][0]['imageID']='containerd://sha256:'+'f'*64
                            value['pods']['rbd-mq']=[mq]
                        else:value['pods']['rbd-mq']=copy.deepcopy(retained)
                    return value
                with patch.object(gate,'artifact',side_effect=altered),self.assertRaises(ValueError):
                    gate.verify_installations(proof,store.reader,self.registry_digest)

    def test_fresh_mq_requires_its_own_original_producer_conversion_and_native_image(self):
        failures=('missing-conversion','producer','source-image','source-native','source-config',
            'output-config','output-native','output-index','old-image-id','missing-pods','extra-role')
        for arch in ('amd64','arm64'):
            for failure in failures:
                with self.subTest(architecture=arch,failure=failure),tempfile.TemporaryDirectory()as directory:
                    proof,store=self.fixture(directory);original=gate.artifact
                    if failure=='missing-conversion':
                        for id,row in list(store.artifacts.items()):
                            if row['name']=='esgz-rbd-mq-1':del store.artifacts[id]
                    def altered(identity,name,filename,reader,**kwargs):
                        value=original(identity,name,filename,reader,**kwargs)
                        if name=='esgz-rbd-mq-1':
                            if failure=='producer':value['producer']['source_sha']='f'*40
                            if failure=='source-image':value['source_image']='docker.io/rainbond/rbd-mq:v6.12.0-release@sha256:'+'f'*64
                            if failure=='source-native':value['source_native'][arch]='sha256:'+'f'*64
                            if failure=='source-config':value['source_config_digest'][arch]='sha256:'+'f'*64
                            if failure=='output-config':value['output']['native'][arch]['config_digest']='sha256:'+'f'*64
                            if failure=='output-native':value['output']['native'][arch]['manifest_digest']='not-a-digest'
                            if failure=='output-index':value['output']['index_digest']='sha256:'+'f'*64
                        if name=='install-smoke-'+arch+'-1':
                            if failure=='old-image-id':value['pods']['rbd-mq'][0]['status']['containerStatuses'][0]['imageID']='containerd://sha256:'+'f'*64
                            if failure=='missing-pods':value['pods']['rbd-mq']=[]
                            if failure=='extra-role':value['pods']['rbd-worker']=copy.deepcopy(value['pods']['rbd-api'])
                        return value
                    with patch.object(gate,'artifact',side_effect=altered),self.assertRaises(ValueError):
                        gate.verify_installations(proof,store.reader,self.registry_digest)

    def test_fresh_mq_image_id_can_match_only_its_accepted_native_config_or_index(self):
        for arch in ('amd64','arm64'):
            for kind in ('native','config','index'):
                with self.subTest(architecture=arch,image_id=kind),tempfile.TemporaryDirectory()as directory:
                    proof,store=self.fixture(directory);original=gate.artifact
                    conversion=original(proof['producer'],'esgz-rbd-mq-1','esgz.json',store.reader)
                    expected={'native':conversion['output']['native'][arch]['manifest_digest'],
                        'config':conversion['output']['native'][arch]['config_digest'],'index':conversion['output']['index_digest']}[kind]
                    def altered(identity,name,filename,reader,**kwargs):
                        value=original(identity,name,filename,reader,**kwargs)
                        if name=='install-smoke-'+arch+'-1':
                            value['pods']['rbd-mq'][0]['status']['containerStatuses'][0]['imageID']='registry.example/rbd-mq@'+expected
                        return value
                    with patch.object(gate,'artifact',side_effect=altered):
                        actual=gate.verify_installations(proof,store.reader,self.registry_digest)
                    self.assertEqual(set(actual[arch]['pods']),{'rbd-api','rbd-app-ui','rbd-mq'})
                    self.assertEqual(actual[arch]['pods']['rbd-mq'][0]['status']['containerStatuses'][0]['imageID'],'registry.example/rbd-mq@'+expected)

    def test_existing_attachments_are_checked_without_overwriting(self):
        with tempfile.TemporaryDirectory()as d:
            path=Path(d)/'receipt.json';path.write_bytes(b'original')
            calls=[]
            def run(argv):
                calls.append(argv)
                if argv[:3]==['gh','release','view']:return json.dumps({'assets':[{'id':1,'name':path.name}]}).encode()
                return b'original'
            gate.attach('v6.13.0-release',[path],run)
            self.assertFalse(any('upload'in c for c in calls))
            path.write_bytes(b'changed')
            with self.assertRaises(ValueError):gate.attach('v6.13.0-release',[path],run)

    def test_publication_is_unreachable_until_acceptance_is_verified(self):
        with patch.object(gate,'verify',side_effect=ValueError('missing real acceptance')),patch.object(gate,'publish_release')as publish:
            with self.assertRaises(ValueError):gate.promote({},Path('/tmp/no-publish'))
            publish.assert_not_called()

    def test_original_standalone_source_or_native_output_cannot_be_replaced(self):
        for kind in ('source','index','conversion','pods'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory()as d:
                proof,store=self.fixture(d)
                original=gate.artifact
                def altered(identity,name,file,reader,**kwargs):
                    value=original(identity,name,file,reader,**kwargs)
                    if kind=='source'and name=='standalone-digest-amd64':value['CHART_SHA']='f'*40
                    if kind=='index'and name=='standalone-index-1':
                        row,digest=value;row['manifests'].pop();return row,digest
                    if kind=='conversion'and name=='esgz-rbd-api-1':value['source_image']='different-candidate'
                    if kind=='pods'and name=='install-smoke-amd64-1':
                        value['pods']['rbd-api'][0]['status']['containerStatuses'][0]['imageID']='sha256:'+'f'*64
                    return value
                with patch.object(gate,'artifact',side_effect=altered):
                    with self.assertRaises(ValueError):gate.verify_installations(proof,store.reader,self.registry_digest)

    def test_new_release_evidence_upload_failure_keeps_the_release_a_draft(self):
        with tempfile.TemporaryDirectory()as d:
            path=Path(d)/'receipt.json';path.write_bytes(b'original')
            proof={'source_origins':{x:{'commit':'a'*40}for x in ('rainbond','rainbond-console','rainbond-ui','rainbond-operator')}}
            for fail in (True,False):
                calls=[]
                def run(argv):
                    calls.append(argv)
                    if argv[:3]==['gh','release','view']:return b'{"assets":[]}'
                    if argv[:3]==['gh','release','upload']and fail:raise ValueError('upload failed')
                    return b''
                if fail:
                    with self.assertRaises(ValueError):gate.publish_release('v6.13.0-release',proof,{},[path],run,lambda *a,**kw:None)
                    self.assertFalse(any('--draft=false'in c for c in calls))
                    self.assertFalse(any('trigger-downstream-releases.yml'in c for c in calls))
                else:
                    gate.publish_release('v6.13.0-release',proof,{},[path],run,lambda *a,**kw:None)
                    upload=next(i for i,c in enumerate(calls)if 'upload'in c)
                    publish=next(i for i,c in enumerate(calls)if '--draft=false'in c)
                    self.assertLess(upload,publish)


    def test_existing_public_release_missing_tag_rejects_before_attachments_or_dispatch(self):
        tag='v6.13.0-release'
        proof={'source_origins':{name:{'commit':'a'*40}for name in
            ('rainbond','rainbond-console','rainbond-ui','rainbond-operator')}}
        calls=[]
        def api(method,path,**kwargs):
            if '/git/ref/tags/'in path:return None
            if '/releases/tags/'in path:
                return {'tag_name':tag,'prerelease':False,'draft':False,'target_commitish':'a'*40}
            raise AssertionError(path)
        def run(argv):calls.append(argv);return b''
        with patch.object(gate,'attach')as attach:
            with self.assertRaises(ValueError):gate.publish_release(tag,proof,{},[],run,api)
        attach.assert_not_called()
        self.assertEqual(calls,[])

    def test_existing_public_release_requires_lightweight_or_annotated_tag_at_accepted_source(self):
        tag='v6.13.0-release'
        proof={'source_origins':{name:{'commit':'a'*40}for name in
            ('rainbond','rainbond-console','rainbond-ui','rainbond-operator')}}
        for annotated in (False,True):
            for correct in (False,True):
                with self.subTest(annotated=annotated,correct=correct):
                    calls=[]
                    def api(method,path,**kwargs):
                        actual={'type':'commit','sha':('a'if correct else'b')*40}
                        if '/git/ref/tags/'in path:
                            return {'object':{'type':'tag','sha':'c'*40}if annotated else actual}
                        if '/git/tags/'in path:return {'object':actual}
                        if '/releases/tags/'in path:
                            return {'tag_name':tag,'prerelease':False,'draft':False,'target_commitish':'main'}
                        raise AssertionError(path)
                    def run(argv):calls.append(argv);return b''
                    with patch.object(gate,'attach')as attach:
                        if correct:
                            gate.publish_release(tag,proof,{},[],run,api)
                            attach.assert_called_once()
                            self.assertTrue(any('trigger-downstream-releases.yml'in call for call in calls))
                            self.assertFalse(any('--draft=false'in call for call in calls))
                        else:
                            with self.assertRaises(ValueError):gate.publish_release(tag,proof,{},[],run,api)
                            attach.assert_not_called();self.assertEqual(calls,[])

    def test_existing_draft_without_tag_attaches_before_publishing_the_accepted_source(self):
        tag='v6.13.0-release'
        proof={'source_origins':{name:{'commit':'a'*40}for name in
            ('rainbond','rainbond-console','rainbond-ui','rainbond-operator')}}
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'receipt.json';path.write_bytes(b'original')
            calls=[]
            def api(method,url,**kwargs):
                if '/git/ref/tags/'in url:return None
                if '/releases/tags/'in url:
                    return {'tag_name':tag,'prerelease':False,'draft':True,'target_commitish':'a'*40}
                raise AssertionError(url)
            def run(argv):
                calls.append(argv)
                return b'{"assets":[]}'if argv[:3]==['gh','release','view']else b''
            gate.publish_release(tag,proof,{},[path],run,api)
            upload=next(i for i,call in enumerate(calls)if 'upload'in call)
            published=next(i for i,call in enumerate(calls)if '--draft=false'in call)
            downstream=next(i for i,call in enumerate(calls)if 'trigger-downstream-releases.yml'in call)
            self.assertLess(upload,published);self.assertLess(published,downstream)
            self.assertFalse(any(call[:3]==['gh','release','create']for call in calls))

    def test_verify_persists_original_receipts_and_both_cnb_inputs_before_promotion(self):
        import os
        from dev_build_proof import sha
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);proof,store=self.fixture(root/'store')
            manifest=b'{"release":"v6.13.0-release"}';lock=b'{"release":"v6.13.0-release","lock":true}'
            proof.update(cnb_manifest_sha256=sha(manifest),lock_sha256=sha(lock))
            proof['source_origins']['rainbond-chart']={'commit':'c'*40,'kind':'git'}
            ref=store.add('original-cnb',{'manifest.json':manifest,'lock.json':lock},run=500)
            reference={'offline_inputs':{'online_manifest':ref['manifest.json'],'lock':ref['lock.json']}}
            receipt={'kind':'actual-test-receipt'}
            env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch','TAG':proof['tag'],'PRODUCER_REF_AP':'encoded-producer',
                 'ACCEPTANCE_REF_AP':'encoded-acceptance','GITHUB_OUTPUT':str(root/'outputs')}
            work=root/'approved';work.mkdir()
            (work/'entrypoints').mkdir()
            (work/'entrypoints/entrypoints.json').write_bytes(b'bound entrypoints')
            with patch.object(gate.producer,'fetch_reference',return_value=proof),patch.object(gate.producer,'decode',return_value=reference),\
                 patch.object(gate.offline_wire,'decode_ref',return_value={'original':'ref'}),\
                 patch('formal_release_gate.validate_acceptance',return_value=receipt)as accept,\
                 patch('release_entrypoints.fetch_from_verified',return_value={'ready':True}),\
                 patch.object(gate.offline_inputs,'Resolver',return_value=store.reader),\
                 patch.object(gate.producer,'command',side_effect=lambda cmd:self.registry_digest(cmd[-1]).encode()),\
                 patch.object(gate,'image_selection',return_value={'platform_version':proof['tag']})as selected:
                self.assertEqual(gate.verify(env,work),proof)
            accept.assert_called_once()
            selected.assert_called_once_with(env,work,required=False,published=False)
            self.assertEqual(accept.call_args.kwargs['entrypoints_sha256'],sha(b'bound entrypoints'))
            self.assertEqual((work/'cnb-release.json').read_bytes(),manifest)
            self.assertEqual((work/'cnb-lock.json').read_bytes(),lock)
            self.assertEqual(json.loads((work/'release-acceptance.json').read_bytes()),receipt)
            self.assertIn('chart_sha='+ 'c'*40,(root/'outputs').read_text())
            for key in ('PRODUCER_REF_AP','ACCEPTANCE_REF_AP'):
                bad=dict(env);bad[key]=''
                with self.assertRaises(ValueError):gate.verify(bad,work)


    def test_approval_requires_original_selection_and_never_recaptures_latest(self):
        with tempfile.TemporaryDirectory() as directory:
            work=Path(directory)
            with patch.object(gate,'verify') as verify,patch.object(gate,'publish_release') as publish:
                with self.assertRaises(ValueError):gate.promote({'TAG':'v6.13.0-release'},work)
                verify.assert_not_called();publish.assert_not_called()

    def test_git_release_conflict_precedes_registry_authentication_and_image_copy(self):
        proof={'tag':'v6.13.0-release','source_origins':{'rainbond':{'kind':'git','commit':'a'*40}}}
        with tempfile.TemporaryDirectory() as directory:
            work=Path(directory);(work/'cnb-image-selection.json').write_text('{}')
            original=work/'original-producer';original.mkdir();gate.producer.write(original/'offline-source-bindings.json',{})
            def api(method,path,**kwargs):
                if '/git/ref/tags/' in path:return {'object':{'type':'commit','sha':'b'*40}}
                raise AssertionError(path)
            with patch.object(gate,'verify',return_value=proof),patch('release_entry.API',return_value=api),                 patch.object(gate,'publish_selected_images',create=True) as images,patch.object(gate,'publish_release') as release:
                with self.assertRaises(ValueError):gate.promote({'TAG':proof['tag']},work)
                images.assert_not_called();release.assert_not_called()

    def test_validation_cannot_see_registry_write_credentials(self):
        import os
        full={'TAG':'v6.13.0-release','GH_TOKEN':'github-fixture','DOCKER_USERNAME':'hub-fixture',
              'DOCKER_PASSWORD':'hub-test-value','DOMESTIC_DOCKER_USERNAME':'domestic-fixture',
              'DOMESTIC_DOCKER_PASSWORD':'domestic-test-value','CNB_REGISTRY_PASSWORD':'cnb-test-value'}
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,full,clear=True):
            work=Path(directory);(work/'cnb-image-selection.json').write_text('{}')
            def verify(environment,location,**kwargs):
                self.assertEqual(environment.get('GH_TOKEN'),'github-fixture')
                for name in ('DOCKER_USERNAME','DOCKER_PASSWORD','DOMESTIC_DOCKER_USERNAME','DOMESTIC_DOCKER_PASSWORD','CNB_REGISTRY_PASSWORD'):
                    self.assertNotIn(name,environment);self.assertNotIn(name,os.environ)
                raise ValueError('fixture stops before publication')
            with patch.object(gate,'verify',side_effect=verify),self.assertRaises(ValueError):gate.promote(full,work)
            self.assertEqual(dict(os.environ),full)


    def test_saved_selection_is_revalidated_without_capturing_latest_again(self):
        from types import SimpleNamespace
        import sys
        with tempfile.TemporaryDirectory() as directory:
            work=Path(directory);selection=work/'cnb-image-selection.json'
            capture=Mock(return_value={'source':'latest-once'})
            verify=Mock(return_value={'source':'pinned'})
            module=SimpleNamespace(capture_selection=capture,verify_selection=verify)
            with patch.dict(sys.modules,{'cnb_image_publish':module}):
                self.assertEqual(gate.image_selection({'TAG':'v6.13.0-release'},work),{'source':'latest-once'})
                capture.assert_called_once();verify.assert_not_called()
                selection.write_text('{}')
                self.assertEqual(gate.image_selection({'TAG':'v6.13.0-release'},work,required=True),{'source':'pinned'})
                self.assertEqual(capture.call_count,1);verify.assert_called_once()
                gate.image_selection({'TAG':'v6.13.0-release'},work,required=True,published=True)
                self.assertEqual(capture.call_count,1)
                self.assertIs(verify.call_args.kwargs['published'],True)


    def test_image_copy_failure_keeps_public_release_unreachable(self):
        proof={'tag':'v6.13.0-release','source_origins':{'rainbond':{'kind':'git','commit':'a'*40}}}
        with tempfile.TemporaryDirectory() as directory:
            work=Path(directory);(work/'cnb-image-selection.json').write_text('{}')
            original=work/'original-producer';original.mkdir();gate.producer.write(original/'offline-source-bindings.json',{})
            def api(method,path,**kwargs):
                if '/git/ref/tags/'in path or '/releases/tags/'in path:return None
                if path.endswith('/commits/main'):return {'sha':'a'*40}
                raise AssertionError(path)
            with patch.object(gate,'verify',return_value=proof),patch('release_entry.API',return_value=api),\
                 patch.object(gate,'publish_selected_images',side_effect=ValueError('copy failed'))as images,\
                 patch.object(gate,'publish_release')as release:
                with self.assertRaises(ValueError):gate.promote({'TAG':proof['tag']},work)
                images.assert_called_once();release.assert_not_called()



if __name__=='__main__':unittest.main()

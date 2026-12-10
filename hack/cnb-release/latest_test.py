"""The daily latest Builders retain one immutable verified Run pairing each."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

import latest
import capabilities
import release
import buildkit_proof
import selectable_smoke
from hosted_test import native_result
import selectable_smoke_test as selectable_fixtures


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def sha(raw):return hashlib.sha256(raw).hexdigest()
def digest(raw):return 'sha256:'+sha(raw)


def fixture(edit=None,online=False,run_extra=False,shared=False):
    lock={'schema_version':1,'release':'v6.13.0-release','registry':'docker.io/rainbond','public_base':'https://cdn.example.com/cnb',
        'sources':{'builder':{'repository':'goodrain/ubuntu-noble-builder','commit':'b'*40}},
        'preparer_sha256':release.preparer_hashes(),'worker_sha256':buildkit_proof.source_hashes(Path(__file__).resolve().parents[2]),
        'base':{'build':'docker.io/upstream/build:1.0@sha256:'+'a'*64},
        'php':{'builder':'docker.io/upstream/php:1.0@sha256:'+'b'*64,'architectures':['amd64']},
        'lifecycle':{'image':'docker.io/upstream/lifecycle:1.0@sha256:'+'c'*64}}
    objects={};tags={};commands=[]
    def image(repo,arches,labels=None,extra=False):
        rows=[]
        for arch in arches:
            config=canonical({'os':'linux','architecture':arch,'config':{'Labels':{}if labels is None else{capabilities.LABEL:canonical(labels(arch)).decode()}}})
            objects[repo+'@'+digest(config)]=config
            child=canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json',
                'config':{'mediaType':'application/vnd.oci.image.config.v1+json','digest':digest(config),'size':len(config)},
                'layers':[{'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip','digest':'sha256:'+'f'*64,'size':1024}]})
            objects[repo+'@'+digest(child)]=child
            rows.append({'mediaType':'application/vnd.oci.image.manifest.v1+json','digest':digest(child),'size':len(child),'platform':{'os':'linux','architecture':arch}})
        if extra:
            for platform in ({'os':'unknown','architecture':'unknown'},{'os':'linux','architecture':'s390x'}):
                rows.append({'mediaType':'application/vnd.oci.image.manifest.v1+json','digest':'sha256:'+('9'if platform['os']=='unknown'else'8')*64,'size':123,'platform':platform})
        root=objects[repo+'@'+rows[0]['digest']]if len(rows)==1 else canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':rows})
        objects[repo+'@'+digest(root)]=root
        return digest(root)
    for role,name in [('run','ubuntu-noble-run'),('php_run','run-jammy-full')]:
        repo='docker.io/rainbond/'+name;checksum=image(repo,['amd64','arm64'],extra=run_extra)
        if role=='run':lock['base']['run']='docker.io/upstream/run:1.0@'+checksum
        else:lock['php']['run']='docker.io/upstream/php-run:1.0@'+checksum
    if shared:lock['php']={'mode':'shared-noble'}
    lock['snapshot']=sha(canonical(lock))[:16];raw_lock=canonical(lock)
    manifest=selectable_fixtures.SelectableSmokeTests().manifest();manifest.update(schema_version=1,release=lock['release'],snapshot=lock['snapshot'],
        lock_sha256=sha(raw_lock),sources=copy.deepcopy(lock['sources']),worker_sha256=copy.deepcopy(lock['worker_sha256']),
        buildpacks=[],nginx_buildpack_version='1.4.0',packages=[],dependency_mirror=lock['public_base']+'/releases/'+lock['snapshot']+'/dependencies')
    for role,name in latest.REPOSITORIES.items():
        if shared and role in ('php_builder','php_run'):continue
        repo=lock['registry']+'/'+name;tag=repo+':6.13.0-cnb.'+lock['snapshot']+'.500.1'
        if role in ('run','php_run'):
            upstream=lock['base']['run']if role=='run'else lock['php']['run'];checksum=upstream.split('@')[1]
        elif role=='buildkit':checksum=image(repo,['amd64','arm64'])
        else:continue
        tags[tag]=checksum;manifest['images'][role]=tag+'@'+checksum
    manifest['image_architectures']['buildkit']=['amd64','arm64']
    for role,name in [('builder','ubuntu-noble-builder'),('php_builder','builder-jammy-full')]:
        if shared and role=='php_builder':continue
        pair=manifest['images']['run'if role=='builder'else'php_run'];repo=lock['registry']+'/'+name
        def label(arch):
            value={'schema_version':2,'release':lock['release'],'snapshot':lock['snapshot'],'architecture':arch,'image_role':role,
                'upstream':capabilities.image_provenance(lock,role),'paired_run':capabilities.paired_run_identity(role,pair),
                'languages':{'php'if role=='php_builder'else'java':[{'version':'8.3'if role=='php_builder'else'17','default':True}]}}
            if shared:value['languages']['php']=[{'version':'8.3','default':True}]
            if edit:edit(role,value)
            return value
        checksum=image(repo,manifest['image_architectures'][role],label)
        tag=repo+':6.13.0-cnb.'+lock['snapshot']+'.500.1';tags[tag]=checksum;manifest['images'][role]=tag+'@'+checksum
    if shared:
        for alias,role in (('php_builder','builder'),('php_run','run')):
            manifest['images'][alias]=manifest['images'][role]
            manifest['image_architectures'][alias]=manifest['image_architectures'][role]
    manifest['buildkit']={'image':manifest['images']['buildkit'],'kind_image':'docker.io/kindest/node:v1.30.4@sha256:'+'d'*64}
    def query(args):
        commands.append(args);action,reference=args[1],args[-1]
        if action=='digest':
            if '@'not in reference and reference not in tags:raise latest.MissingImage('absent fixture image')
            return (reference.split('@')[1]if '@'in reference else tags[reference]).encode()
        if action in('manifest','blob'):
            repo,checksum=reference.split('@');return objects[repo.rsplit(':',1)[0]+'@'+checksum]
        if action=='copy':
            source_repo=args[2].split('@')[0].rsplit(':',1)[0];target_repo=reference.rsplit(':',1)[0]
            for key,value in list(objects.items()):
                if key.startswith(source_repo+'@'):objects[target_repo+key[len(source_repo):]]=value
            tags[reference]=args[2].split('@')[1];return b''
        raise AssertionError(args)
    if online:
        import online as online_module,inventory
        bodies={}
        for item in manifest['artifacts']:
            raw=item['path'].encode();item['sha256']=sha(raw);item['checksum']='sha256:'+sha(raw);bodies[manifest['dependency_mirror']+'/'+item['path']]=raw
        manifest.update(offline_evidence={'current_images_archived':False})
        with patch.object(inventory,'_safe_open',side_effect=lambda req,**kw:io.BytesIO(bodies[req.full_url])):
            manifest=online_module.capture_candidate(manifest,'c'*64,inventory,lambda kind,ref:query(['crane',kind,ref]),lock,sha(raw_lock))
    manifest=json.loads(canonical(manifest))
    manifest['smoke_architectures']=['amd64','arm64']
    manifest['buildkit_smoke']={arch:native_result(manifest,arch)['buildkit_smoke'][arch]for arch in ('amd64','arm64')}
    manifest['all_version_smoke']={}
    for arch in ('amd64','arm64'):
        matrix=selectable_smoke.matrix(manifest,arch)
        manifest['all_version_smoke'][arch]={'complete':True,'cases':len(matrix['cases']),'unsupported':matrix['unsupported'],
            'manifest_identity_sha256':selectable_smoke.manifest_identity(manifest),
            'supported_ui_choices':len({(row['language'],row['requested_version'])for row in matrix['cases']}),
            'plan_sha256':sha(selectable_smoke.canonical(matrix)),'input_manifest_sha256':'a'*64,'result_sha256':'b'*64}
    if online:manifest['online_readiness']['state']='native_verified'
    manifest.update(generated_files={'generated.go':'a'*64},console_generated_files={'console.py':'b'*64})
    return canonical(manifest),raw_lock,query,commands,tags,objects


# capability_id: rainbond.release.cnb-daily-latest
class LatestTests(unittest.TestCase):
    def test_verified_builders_publish_mutable_latest_and_actual_native_tags_with_frozen_pairs(self):
        for online in (False,True):
            with self.subTest(online=online):
                raw,lock,query,commands,tags,_=fixture(online=online);original=(raw,lock);events=[]
                # Old mutable aliases are valid replacement targets.
                tags[capabilities.DAILY_REGISTRY+'/ubuntu-noble-builder:latest']='sha256:'+'0'*64
                value=latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:events.append('login'))
                self.assertEqual(events,['login']);self.assertEqual((raw,lock),original)
                self.assertEqual(set(value['builders']),{'builder','php_builder'})
                for role,row in value['builders'].items():
                    self.assertIn(':latest@sha256:',row['latest']);self.assertIn('-cnb.',row['paired_run']['reference'])
                    self.assertEqual(row['paired_run']['reference'],json.loads(raw)['images']['run'if role=='builder'else'php_run'])
                    self.assertEqual(tags[row['latest'].split('@')[0]],row['latest'].split('@')[1])
                self.assertEqual(set(value['builders']['php_builder']['architectures']),{'amd64'})
                self.assertEqual(sum(cmd[1]=='copy'for cmd in commands),11)
                self.assertEqual(set(value['runs']),{'run','php_run'})
                for row in [*value['builders'].values(),*value['runs'].values()]:
                    self.assertTrue(row['latest'].startswith(capabilities.DAILY_REGISTRY+'/'))
                    self.assertTrue(row['published'].startswith(capabilities.DAILY_REGISTRY+'/'))
                    self.assertEqual(row['source'].split('@')[1],row['published'].split('@')[1])
                self.assertFalse(any(cmd[1]in('export','pull')for cmd in commands))
                self.assertTrue(all(cmd[-1].startswith(capabilities.DAILY_REGISTRY+'/')for cmd in commands if cmd[1]=='copy'))
                self.assertTrue(all(cmd[-1].split(':')[-1]=='latest'or cmd[-1].split(':')[-1].startswith(('latest-','6.13.0-cnb.'))for cmd in commands if cmd[1]=='copy'))

    def test_pristine_run_index_keeps_unselected_architectures_and_attestations(self):
        raw,lock,query,commands,tags,_=fixture(run_extra=True);manifest=json.loads(raw)
        original={role:manifest['images'][role]for role in ('run','php_run')}
        value=latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:None)
        for role,row in value['builders'].items():
            run_role='run'if role=='builder'else'php_run'
            self.assertEqual(row['paired_run']['reference'],original[run_role])
            self.assertEqual(row['paired_run']['digest'],original[run_role].split('@')[1])
            self.assertEqual(tags[original[run_role].split('@')[0]],original[run_role].split('@')[1])
        for row in value['runs'].values():
            self.assertEqual(row['source'].split('@')[1],row['latest'].split('@')[1])

    def test_all_immutable_conflicts_preflight_before_writes_and_runs_publish_before_builders(self):
        raw,lock,query,commands,tags,_=fixture();events=[]
        manifest=json.loads(raw);source=manifest['images']['php_builder'];candidate_tag=source.split('@')[0].rsplit(':',1)[1]
        tags[capabilities.DAILY_REGISTRY+'/builder-jammy-full:'+candidate_tag]='sha256:'+'0'*64
        with self.assertRaises(ValueError):latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:events.append('login'))
        self.assertEqual(events,['login']);self.assertFalse(any(cmd[1]=='copy'for cmd in commands))
        raw,lock,query,commands,tags,_=fixture()
        first=latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:None)
        copies=[cmd for cmd in commands if cmd[1]=='copy']
        run_writes=[i for i,cmd in enumerate(copies)if cmd[-1].split('/')[-1].startswith(('ubuntu-noble-run:','run-jammy-full:'))]
        builder_writes=[i for i,cmd in enumerate(copies)if cmd[-1].split('/')[-1].startswith(('ubuntu-noble-builder:','builder-jammy-full:'))]
        self.assertLess(max(run_writes),min(builder_writes))
        self.assertTrue(all('-cnb.'in copies[i][-1]for i in run_writes[:2]))
        self.assertTrue(all(copies[i][-1].endswith(':latest')for i in run_writes[2:]))
        commands.clear()
        second=latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:None)
        self.assertEqual(second,first);self.assertEqual(sum(cmd[1]=='copy'for cmd in commands),7)

    def test_illegal_config_descriptor_fails_with_validation_error(self):
        raw=canonical({'schemaVersion':2,'config':[],'layers':[]})
        with self.assertRaises(ValueError):
            latest._inspect('registry.example/image:source@'+digest(raw),['amd64'],lambda args:raw)

    def test_missing_illegal_or_unlocked_pairing_is_rejected_before_any_write_or_login(self):
        for mode in ('missing','bad-pin','different-pair','upstream','schema'):
            def edit(role,value):
                if mode=='missing':value.pop('paired_run')
                if mode=='bad-pin':value['paired_run']['digest']='sha256:'+'0'*64
                if mode=='different-pair':
                    value['paired_run']=capabilities.paired_run_identity(role,value['paired_run']['reference'].replace('.500.1@','.501.1@'))
                if mode=='upstream':value['upstream']['run']['reference']='docker.io/other/run@sha256:'+'0'*64
                if mode=='schema':value['schema_version']=1
            raw,lock,query,commands,_,_=fixture(edit);events=[]
            with self.subTest(mode=mode),self.assertRaises(ValueError):latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=query,authenticate=lambda:events.append('login'))
            self.assertEqual(events,[]);self.assertFalse(any(cmd[1]=='copy'for cmd in commands))

    def test_ready_receipts_expected_hash_run_identity_and_pristine_run_all_gate_writes(self):
        for mode in ('sha','build','smoke','buildkit','versions','source-tag','run-tag','run-digest','run-metadata'):
            raw,lock,query,commands,tags,objects=fixture();m=json.loads(raw);events=[];expected=sha(raw);build='500.1'
            if mode=='sha':expected='0'*64
            if mode=='build':build='501.1'
            if mode=='smoke':m['smoke_architectures']=['amd64']
            if mode=='buildkit':m['buildkit_smoke']['arm64']['checks']['push']=False
            if mode=='versions':m['all_version_smoke'].pop('arm64')
            if mode in('source-tag','run-tag'):tags[m['images']['builder'if mode=='source-tag'else'run'].split('@')[0]]='sha256:'+'0'*64
            if mode=='run-digest':m['images']['run']=m['images']['run'].split('@')[0]+'@sha256:'+'0'*64
            if mode=='run-metadata':
                ref=m['images']['run'];repo=ref.split('@')[0].rsplit(':',1)[0];objects[repo+'@'+ref.split('@')[1]]=b'{}'
            altered=canonical(m)
            if mode!='sha':expected=sha(altered)
            with self.subTest(mode=mode),self.assertRaises(ValueError):latest.publish(altered,lock,expected_sha256=expected,build_id=build,query=query,authenticate=lambda:events.append('login'))
            self.assertEqual(events,[]);self.assertFalse(any(cmd[1]=='copy'for cmd in commands))

    def test_copy_or_readback_failure_cannot_emit_success_and_does_not_modify_inputs(self):
        for mode in ('copy','digest','config'):
            raw,lock,query,commands,tags,objects=fixture();copied=False
            def failed(args):
                nonlocal copied
                if args[1]=='copy':
                    copied=True
                    if mode=='copy':raise ValueError('copy failed')
                    output=query(args)
                    if mode=='digest':tags[args[-1]]='sha256:'+'0'*64
                    return output
                if copied and mode=='config'and args[1]=='blob':return b'{}'
                return query(args)
            with self.subTest(mode=mode),self.assertRaises(ValueError):latest.publish(raw,lock,expected_sha256=sha(raw),build_id='500.1',query=failed,authenticate=lambda:None)

    def test_cli_requires_current_finalize_hash_and_safe_manifest_files(self):
        raw,lock,query,_,_,_=fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);(root/'manifest.json').write_bytes(raw);(root/'lock.json').write_bytes(lock)
            ap=sha(raw).translate(str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP'))
            args=['--manifest',str(root/'manifest.json'),'--lock',str(root/'lock.json'),'--expected-sha256-ap',ap,'--build-id','500.1','--output',str(root/'latest.json')]
            with patch.object(latest,'command',side_effect=query),patch.object(latest.registry_auth,'login')as login:latest.main(args)
            self.assertEqual(json.loads((root/'latest.json').read_bytes())['producer']['manifest_sha256'],sha(raw));login.assert_called_once()
            self.assertEqual(login.call_args.args[0],capabilities.DAILY_REGISTRY)
            self.assertNotIn('DOCKER_PASSWORD',login.call_args.args[1])
            self.assertNotIn('DOCKER_USERNAME',login.call_args.args[1])
            with patch.object(latest,'command',side_effect=query),patch.object(latest.registry_auth,'login')as login,self.assertRaises(ValueError):latest.main(args)
            login.assert_not_called()
            (root/'latest.json').unlink();args[5]='A'*64
            with patch.object(latest,'command',side_effect=query),patch.object(latest.registry_auth,'login')as login,self.assertRaises(ValueError):latest.main(args)
            login.assert_not_called();self.assertFalse((root/'latest.json').exists())

    def test_domestic_credentials_are_scoped_and_registry_errors_are_not_absence(self):
        import os
        import subprocess
        from types import SimpleNamespace
        names=latest.CREDENTIAL_NAMES
        with patch.object(latest.registry_auth.subprocess,'run')as run,self.assertRaises(ValueError):
            latest.authenticate({name:''for name in names})
        run.assert_not_called()
        for action,timeout in (('copy',3600),('manifest',900)):
            with patch.dict(os.environ,{name:''for name in names}),patch.object(latest.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=b'original bytes',stderr=b''))as run:
                self.assertEqual(latest.command(['crane',action,'registry.example/image:source']),'original bytes'.encode())
                self.assertEqual(run.call_args.kwargs['timeout'],timeout)
                self.assertTrue(names.isdisjoint(run.call_args.kwargs['env']))
        for stderr,missing in ((b'MANIFEST_UNKNOWN',True),(b'401 Unauthorized',False),(b'500 Server Error',False)):
            with self.subTest(stderr=stderr),patch.object(latest.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout=b'',stderr=stderr)):
                if missing:
                    with self.assertRaises(latest.MissingImage):latest.command(['crane','digest','registry.example/image:target'])
                else:
                    with self.assertRaises(ValueError)as error:latest.command(['crane','digest','registry.example/image:target'])
                    self.assertNotIsInstance(error.exception,latest.MissingImage)
                    self.assertNotIn(stderr.decode(),str(error.exception))
        for failure in (OSError('unavailable'),subprocess.TimeoutExpired(['crane'],3600)):
            with patch.object(latest.subprocess,'run',side_effect=failure),self.assertRaises(ValueError):latest.command(['crane','copy','source','target'])

    def test_latest_inputs_stay_frozen_when_create_pull_request_restores_working_base(self):
        import os
        import subprocess
        workflow=yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/prepare-cnb-release.yml').read_text())
        finalize=workflow['jobs']['finalize'];steps=finalize['steps']
        freeze=next(step for step in steps if step.get('id')=='freeze-latest-inputs')
        verify=next(index for index,step in enumerate(steps)if 'before creating PRs'in step.get('name',''))
        self.assertEqual(steps.index(freeze),verify+1)
        self.assertLess(steps.index(freeze),min(index for index,step in enumerate(steps)if step.get('uses','').startswith('peter-evans/create-pull-request@')))
        self.assertEqual(finalize['outputs']['latest_manifest_sha256_ap'],'${{ steps.freeze-latest-inputs.outputs.sha256_ap }}')
        # The existing readiness reference continues to describe its own flow.
        self.assertEqual(finalize['outputs']['manifest_sha256_ap'],'${{ steps.ready-output.outputs.sha256_ap }}')
        upload=next(step for step in steps if step.get('with',{}).get('name')=='cnb-latest-inputs-${{ github.run_id }}-${{ github.run_attempt }}')
        self.assertEqual(set(upload['with']['path'].splitlines()),{
            '${{ runner.temp }}/cnb-latest-inputs/cnb-release.json','${{ runner.temp }}/cnb-latest-inputs/lock.json'})
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);source=root/'rainbond/hack/cnb-release';source.mkdir(parents=True);temporary=root/'tmp';temporary.mkdir()
            manifest=b'{"candidate":"fully verified current run"}\n';lock=b'{"candidate":"original immutable lock"}\n'
            (source/'cnb-release.json').write_bytes(manifest);(source/'lock.json').write_bytes(lock)
            environment=dict(os.environ,RUNNER_TEMP=str(temporary),GITHUB_OUTPUT=str(root/'outputs'))
            result=subprocess.run(['bash','-e','-c',freeze['run']],cwd=root/'rainbond',env=environment,capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            # create-pull-request v7 restores the working base; later steps must
            # upload and hash the independent verified bytes instead of these.
            (source/'cnb-release.json').write_bytes(b'old main manifest');(source/'lock.json').write_bytes(b'old main lock')
            frozen=temporary/'cnb-latest-inputs'
            self.assertEqual((frozen/'cnb-release.json').read_bytes(),manifest)
            self.assertEqual((frozen/'lock.json').read_bytes(),lock)
            ap=sha(manifest).translate(str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP'))
            self.assertIn('sha256_ap='+ap,(root/'outputs').read_text().splitlines())
            retry=subprocess.run(['bash','-e','-c',freeze['run']],cwd=root/'rainbond',env=environment,capture_output=True,text=True)
            self.assertNotEqual(retry.returncode,0)
            self.assertEqual((frozen/'cnb-release.json').read_bytes(),manifest)

    def test_workflow_uses_current_run_finalized_artifact_and_existing_release_v6_credentials(self):
        workflow=yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/prepare-cnb-release.yml').read_text());jobs=workflow['jobs'];job=jobs['publish-latest']
        self.assertEqual(job['needs'],['lock','finalize']);self.assertEqual(job['environment'],'release-v6')
        self.assertIn("github.repository == 'goodrain/rainbond'",job['if']);self.assertIn("github.ref == 'refs/heads/main'",job['if'])
        self.assertFalse(job['concurrency']['cancel-in-progress']);self.assertIn('cnb-daily-latest',job['concurrency']['group'])
        download=next(s for s in job['steps']if s.get('uses','').startswith('actions/download-artifact@'))
        self.assertEqual(download['with']['name'],'cnb-latest-inputs-${{ github.run_id }}-${{ github.run_attempt }}')
        uploads=[s for s in jobs['finalize']['steps']if s.get('uses','').startswith('actions/upload-artifact@')and s.get('with',{}).get('name')==download['with']['name']]
        self.assertEqual(len(uploads),1);self.assertNotIn('if',uploads[0]);self.assertIn('lock.json',uploads[0]['with']['path']);self.assertIn('cnb-release.json',uploads[0]['with']['path'])
        steps=jobs['finalize']['steps'];self.assertLess(next(i for i,s in enumerate(steps)if 'before creating PRs'in s.get('name','')),steps.index(uploads[0]))
        step=next(s for s in job['steps']if 'latest.py'in s.get('run',''))
        self.assertEqual(step['env']['EXPECTED_MANIFEST_SHA256_AP'],'${{ needs.finalize.outputs.latest_manifest_sha256_ap }}')
        self.assertEqual(step['env']['BUILD_ID'],'${{ github.run_id }}.${{ github.run_attempt }}')
        self.assertIn('trap ',step['run']);self.assertIn('--expected-sha256-ap',step['run']);self.assertIn('--build-id',step['run'])
        self.assertEqual(job['timeout-minutes'],180)
        for name in ('DOMESTIC_DOCKER_USERNAME','DOMESTIC_DOCKER_PASSWORD'):self.assertEqual(step['env'][name],'${{ secrets.'+name+' }}')
        self.assertTrue({'DOCKER_USERNAME','DOCKER_PASSWORD','CNB_REGISTRY_USERNAME','CNB_REGISTRY_PASSWORD'}.isdisjoint(step['env']))
        steps=jobs['images']['steps']
        self.assertFalse(any('php_candidate.py' in s.get('run','') for s in steps))
        build=next(s for s in steps if 'release.py build' in s.get('run',''))
        self.assertEqual(build['env']['BUILD_ID'],'${{ github.run_id }}.${{ github.run_attempt }}')
        self.assertNotIn('--php-builder-result',build['run'])


if __name__=='__main__':unittest.main()

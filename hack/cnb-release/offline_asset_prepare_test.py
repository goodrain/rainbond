"""Actual benign ELF/ZIP outputs; GitHub API and tool compilation are injected."""
import hashlib,io,json,os,shutil,subprocess,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import offline_asset_prepare as assets
import offline_inputs
import offline_pipeline_test as fixtures
import continuation_contract_test as contracts


class PreparationTests(unittest.TestCase):
    def test_private_roi_checkout_authenticates_only_the_exact_fetch_without_persisting_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()/'roi';calls=[]
            credential='fixture-credential'
            def run(argv,**kwargs):
                calls.append((argv,kwargs))
                return SimpleNamespace(returncode=0,stdout=('a'*40+'\n').encode())
            with patch.object(assets.subprocess,'run',side_effect=run):
                assets.checkout_source('goodrain/roi','a'*40,root,{'PATH':os.environ['PATH'],'CROSS_REPO_RELEASE_TOKEN':credential},private=True)
            fetch=[row for row in calls if 'fetch' in row[0]]
            self.assertEqual(len(fetch),1)
            self.assertEqual(fetch[0][1]['env']['GIT_CONFIG_KEY_0'],'http.https://github.com/goodrain/roi.git.extraheader')
            self.assertTrue(fetch[0][1]['env']['GIT_CONFIG_VALUE_0'].startswith('AUTHORIZATION: basic '))
            self.assertEqual(fetch[0][1]['env']['GIT_CONFIG_KEY_1'],'http.https://github.com/goodrain/roi.git.followRedirects')
            self.assertEqual(fetch[0][1]['env']['GIT_CONFIG_VALUE_1'],'false')
            self.assertNotIn('CROSS_REPO_RELEASE_TOKEN',fetch[0][1]['env'])
            self.assertNotIn(credential,repr([row[0] for row in calls]))
            self.assertTrue(all('GIT_CONFIG_VALUE_0' not in (row[1].get('env') or {}) for row in calls if 'fetch' not in row[0]))
            self.assertEqual(list(root.iterdir()),[])
            # Exercise Git's actual URL matching without making a network request.
            env=fetch[0][1]['env']
            header=subprocess.run(['git','config','--get-urlmatch','http.extraHeader','https://github.com/goodrain/roi.git'],env=env,capture_output=True,check=True)
            self.assertTrue(header.stdout.startswith(b'AUTHORIZATION: basic '))
            public=subprocess.run(['git','config','--get-urlmatch','http.extraHeader','https://github.com/facebook/zstd.git'],env=env,capture_output=True)
            self.assertEqual(public.returncode,1);self.assertEqual(public.stdout,b'')
            redirects=subprocess.run(['git','config','--get-urlmatch','http.followRedirects','https://github.com/goodrain/roi.git'],env=env,capture_output=True,check=True)
            self.assertEqual(redirects.stdout,b'false\n')
            with self.assertRaisesRegex(ValueError,'existing cross-repository credential'):
                assets.checkout_source('goodrain/roi','a'*40,root.parent/'missing',{},private=True)

    def test_untrusted_source_repository_cannot_select_cross_token_and_public_builds_receive_no_github_credentials(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();calls=[];environment={'PATH':os.environ['PATH'],'ROI_REPO':'approved/private-roi',
                'CROSS_REPO_RELEASE_TOKEN':'cross-fixture','GH_TOKEN':'current-fixture','GIT_CONFIG_VALUE_0':'inherited-fixture','GIT_TRACE_CURL':'1'}
            def run(argv,**kwargs):calls.append((argv,kwargs));return SimpleNamespace(returncode=0,stdout=('a'*40+'\n').encode())
            with patch.object(assets.subprocess,'run',side_effect=run):
                with self.assertRaisesRegex(ValueError,'configured ROI repository'):
                    assets.checkout_source('unapproved/private','a'*40,root/'blocked',environment,private=True)
                self.assertEqual(calls,[])
                assets.checkout_source('facebook/zstd','a'*40,root/'public',environment)
            for _,kwargs in calls:
                env=kwargs['env'];self.assertFalse({'GH_TOKEN','GITHUB_TOKEN','CROSS_REPO_RELEASE_TOKEN','GIT_CONFIG_VALUE_0','GIT_TRACE_CURL'}&env.keys())

    def test_workflow_exports_only_binary_and_metadata_artifacts_and_uses_trusted_repository_settings(self):
        import yaml
        root=Path(__file__).resolve().parents[2]
        value=yaml.safe_load((root/'.github/workflows/cnb-offline-prepare-inputs.yml').read_text())
        build=value['jobs']['build'];exports=[row['with']['path']for row in build['steps']if str(row.get('uses','')).startswith('actions/upload-artifact@')]
        self.assertEqual(exports,['${{ runner.temp }}/cnb-offline-source-preparation/binaries/*','${{ runner.temp }}/cnb-offline-source-preparation/asset-build.json'])
        self.assertEqual(value['env']['ROI_REPO'],"${{ vars.RELEASE_ROI_REPO || 'goodrain/roi' }}")
        self.assertEqual(value['env']['REVIEWED_ROI_SOURCE_SHA'],assets.ACTIVE_REVIEWED_ROI_SHA)
        self.assertTrue({'cnb_manifest_sha256','cnb_expected_builder','cnb_expected_run'}<=set(value['jobs']['metadata']['outputs']))

    def test_real_two_elf_zip_metadata_refs_assemble_without_placeholder_refs(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,source_reader,env,objects,put=fixtures.PipelineTests().fixture(root)
            go=os.environ.get('GO_TEST_BINARY')or shutil.which('go')
            if not go:self.skipTest('Go required for actual ELF preparation fixture')
            program=root/'main.go';program.write_text('package main\nfunc main() {}\n')
            compiled={}
            for arch in('amd64','arm64'):
                file=root/arch
                subprocess.run([go,'build','-o',str(file),str(program)],env={**os.environ,'GOOS':'linux','GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local'},capture_output=True,check=True,timeout=180)
                compiled[arch]=file
            client=compiled['amd64'].read_bytes()
            source={'schema_version':1,'kind':'rainbond-offline-source-preparation','mode':request['mode'],
                'base_inputs':{k:request[k]for k in('intent','online_manifest','lock','online_gates','platform','cnb_parts')},
                'roi_source':{'repository':'example/fixed-roi','commit':'a'*40,'existing_assets':None},'chart':request['roi_assets']['chart'],
                'cluster_config':request['roi_assets']['cluster_config'],'compressor_source':{'repository':'example/fixed-compressor','commit':'b'*40},
                'tosutil_source':{'url':'https://buildpack.rainbond.com/public-fixture/client','sha256':hashlib.sha256(client).hexdigest()},
                'image_reuse_evidence':None,'limits':{'platform_archive_limit':1024**2,'bootstrap_limit':1024**2}}
            raw=assets.roi_authority.canonical(source);target=root/'prepared'
            def builder(source,lock,bins):
                for arch,file in compiled.items():shutil.copyfile(file,bins/('roi-linux-'+arch))
                shutil.copyfile(compiled['amd64'],bins/'zstd-linux-amd64')
            built=assets.build(raw,hashlib.sha256(raw).hexdigest(),target,Path(__file__).parent,env,resolver=source_reader,
                builder=builder,opener=lambda *args,**kwargs:io.BytesIO(client))
            self.assertFalse(built['ready']);self.assertFalse(built['production_roi_urls_changed'])
            binary_zip=(target/'binaries.zip').read_bytes();index={'repository':env['GITHUB_REPOSITORY'],'run_id':int(env['GITHUB_RUN_ID']),
                'attempt':int(env['GITHUB_RUN_ATTEMPT']),'artifact_id':900,'name':'source-assets-binaries'}
            identity=request['caller'];records=contracts.ContractTests().records(identity,{'source-assets':201})
            records['jobs'][0]['name']='offline-assets-build'
            def api(path):
                if '/artifacts/'in path:
                    if path.endswith('/zip'):return {'redirect':'https://fixture.blob.core.windows.net/immutable'}
                    return {'id':900,'name':index['name'],'expired':False,'workflow_run':{'id':identity['run_id'],'head_sha':identity['source_sha']},
                        'size_in_bytes':len(binary_zip),'digest':'sha256:'+hashlib.sha256(binary_zip).hexdigest()}
                if '/jobs?'in path:return {'jobs':records['jobs']}
                return records['run']
            reader=offline_inputs.Resolver(root/'actual-artifact-cache',{},api=api,public=lambda url,limit:binary_zip)
            metadata=assets.metadata(target,index,env,resolver=reader)
            prepared=assets.references(target,901,'prepared-metadata',env)
            assembled=assets.assemble(prepared,request['caller'])
            self.assertEqual(assembled['roi_assets']['binary_jobs'],{'binary/amd64':201,'binary/arm64':201})
            self.assertGreater(prepared['runtime_kit_ref']['size'],0);self.assertEqual(prepared['tools_ref']['artifact_id'],901)
            self.assertEqual(metadata['roi-assets.json']['architectures']['amd64']['roi']['artifact_id'],900)
            self.assertNotEqual(metadata['roi-assets.json']['architectures']['amd64']['roi']['sha256'],metadata['roi-assets.json']['architectures']['arm64']['roi']['sha256'])
            self.assertEqual(assembled['online_manifest'],request['online_manifest']);self.assertEqual(records['run']['status'],'in_progress')


class MetadataScopeTests(unittest.TestCase):
    def fixture(self,root,mode,reuse=False):
        request,resolver,env,_,_=fixtures.PipelineTests().fixture(root)
        go=os.environ.get('GO_TEST_BINARY')or shutil.which('go')
        self.assertTrue(go,'actual benign ELF compiler required')
        program=root/'fixture.go';program.write_text('package main\nfunc main() {}\n');bodies={}
        for arch in('amd64','arm64'):
            file=root/arch
            subprocess.run([go,'build','-o',str(file),str(program)],env={**os.environ,'GOOS':'linux','GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local'},check=True,capture_output=True,timeout=180)
            bodies['roi-linux-'+arch]=file.read_bytes()
        bodies['zstd-linux-amd64']=bodies['roi-linux-amd64'];identity=request['caller'];index={'repository':identity['repository'],'run_id':identity['run_id'],'attempt':identity['attempt'],'artifact_id':900,'name':'real-fixture-binaries'}
        source={'schema_version':1,'kind':'rainbond-offline-source-preparation','mode':mode,
            'base_inputs':{key:request[key]for key in('intent','online_manifest','lock','online_gates','platform','cnb_parts')},
            'roi_source':{'repository':'example/fixed-roi','commit':'a'*40,'existing_assets':None},'chart':request['roi_assets']['chart'],
            'cluster_config':request['roi_assets']['cluster_config'],'compressor_source':{'repository':'example/fixed-compressor','commit':'b'*40},
            'tosutil_source':{'url':'https://fixture.volces.com/client','sha256':hashlib.sha256(bodies['roi-linux-amd64']).hexdigest()},
            'image_reuse_evidence':None,'limits':{'platform_archive_limit':1024**2,'bootstrap_limit':1024**2}}
        target=root/'prepared'
        def builder(source,lock,bins):
            for name,body in bodies.items():(bins/name).write_bytes(body)
        raw=assets.roi_authority.canonical(source)
        state=assets.build(raw,hashlib.sha256(raw).hexdigest(),target,Path(assets.__file__).parent,env,resolver=resolver,
            builder=builder,opener=lambda *a,**k:io.BytesIO(bodies['roi-linux-amd64']))
        records=contracts.ContractTests().records(identity,{'source-assets':201});records['jobs'][0]['name']='offline-assets-build'
        old_identity={**identity,'run_id':identity['run_id']+10,'attempt':2,'source_sha':'e'*40}
        old_records=contracts.ContractTests().records(old_identity,{'binary':211},'completed','success')
        old_index={**index,'run_id':old_identity['run_id'],'attempt':old_identity['attempt'],'artifact_id':800,'name':'original-binary-assets'}
        old={'schema_version':1,'kind':'rainbond-roi-source-assets','scope':'independent_test','test_only':True,'producer':old_identity,
             'roi_source_commit':'a'*40,'legacy_offline_job_in_scope':False,'architectures':{arch:{'job_id':211,'roi':assets.binary_ref(state,old_index,'roi-linux-'+arch)}for arch in('amd64','arm64')}}
        old_raw=json.dumps(old,indent=3).encode()+b'\n\n'
        if reuse:
            ref={'kind':'https','url':'https://buildpack.rainbond.com/original.json','sha256':hashlib.sha256(old_raw).hexdigest(),'size':len(old_raw)}
            state['source']['roi_source']['existing_assets']={'manifest':ref};(target/'asset-build.json').write_bytes(assets.roi_authority.canonical(state))
        class Reader:
            def api(self,path):return {'jobs':records['jobs']}if'/jobs?'in path else records['run']
            def read_binary(self,ref):
                body=bodies[ref['file']]
                if hashlib.sha256(body).hexdigest()!=ref['sha256']or len(body)!=ref['size']:raise ValueError('real ELF binding differs')
                return body
            def read(self,ref):
                if ref['sha256']!=hashlib.sha256(old_raw).hexdigest():raise ValueError('original asset binding differs')
                return old_raw
            def records(self,producer):return old_records if producer==old_identity else records
        return target,index,env,Reader(),state,old,old_raw

    # capability_id: rainbond.release.source-asset-mode-scope
    def test_fresh_production_binary_scope_describes_mode_without_approving_publication(self):
        with tempfile.TemporaryDirectory()as d:
            target,index,env,reader,state,_,_=self.fixture(Path(d).resolve(),'production')
            result=assets.metadata(target,index,env,resolver=reader);manifest=result['roi-assets.json']
            self.assertEqual(manifest['scope'],'binary_only');self.assertIs(manifest['test_only'],False)
            self.assertFalse(state['ready']);self.assertFalse(state['formal_release']);self.assertEqual(manifest['producer']['run_id'],index['run_id'])

    def test_fresh_test_binary_scope_remains_independent_test(self):
        with tempfile.TemporaryDirectory()as d:
            target,index,env,reader,_,_,_=self.fixture(Path(d).resolve(),'test')
            manifest=assets.metadata(target,index,env,resolver=reader)['roi-assets.json']
            self.assertEqual(manifest['scope'],'independent_test');self.assertIs(manifest['test_only'],True)

    def test_production_reuse_preserves_original_independent_scope_producer_and_raw_bytes(self):
        with tempfile.TemporaryDirectory()as d:
            target,index,env,reader,_,old,raw=self.fixture(Path(d).resolve(),'production',reuse=True)
            manifest=assets.metadata(target,index,env,resolver=reader)['roi-assets.json']
            self.assertEqual(manifest,old);self.assertEqual((target/'metadata/roi-assets.json').read_bytes(),raw)
            self.assertNotEqual(manifest['producer']['run_id'],index['run_id'])

    # capability_id: rainbond.release.roi-exact-dispatch-and-buildinfo
    def test_roi_build_ldflags_and_go_version_m_buildinfo_proof(self):
        go='/Users/zhangqihang/go/pkg/mod/golang.org/toolchain@v0.0.1-go1.27.4.darwin-arm64/bin/go'
        if not Path(go).is_file():
            go=os.environ.get('GO_TEST_BINARY')or shutil.which('go')
        if not go:self.skipTest('Go toolchain required for real go version -m buildinfo test')
        with tempfile.TemporaryDirectory()as d:
            base=Path(d).resolve()
            repo=base/'roi';repo.mkdir()
            (repo/'go.mod').write_text('module github.com/rainbond/rainbond-offline-installer\n\ngo 1.24\n')
            (repo/'pkg/version').mkdir(parents=True)
            (repo/'pkg/version/version.go').write_text('package version\nvar RainbondVersion = "dev"\nvar GitCommit = "dev"\n')
            (repo/'main.go').write_text('package main\nimport ("fmt"\n"github.com/rainbond/rainbond-offline-installer/pkg/version")\nfunc main(){fmt.Println(version.RainbondVersion, version.GitCommit)}\n')
            git_env={**os.environ,'GIT_AUTHOR_NAME':'Test','GIT_AUTHOR_EMAIL':'test@example.com','GIT_COMMITTER_NAME':'Test','GIT_COMMITTER_EMAIL':'test@example.com'}
            subprocess.run(['git','init','--quiet'],cwd=repo,env=git_env,check=True)
            subprocess.run(['git','add','.'],cwd=repo,env=git_env,check=True)
            subprocess.run(['git','commit','--quiet','-m','init'],cwd=repo,env=git_env,check=True)
            commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip()
            ldflags=assets.roi_build_ldflags('v6.13.0-release',commit)
            out_bin=base/'roi-linux-amd64'
            subprocess.run([go,'build','-mod=readonly','-trimpath','-ldflags',ldflags,'-o',str(out_bin),'.'],
                cwd=repo,env={**os.environ,'GOOS':'linux','GOARCH':'amd64','CGO_ENABLED':'0','GOTOOLCHAIN':'local'},check=True,capture_output=True,timeout=180)
            info=assets.verify_roi_buildinfo(out_bin,commit,'amd64',release_version='v6.13.0-release',
                runner=lambda argv:subprocess.run([go,*argv[1:]],capture_output=True,check=True))
            self.assertEqual(info['vcs_revision'],commit);self.assertIs(info['vcs_modified'],False)
            with self.assertRaises(ValueError):
                assets.verify_roi_buildinfo(out_bin,'0'*40,'amd64',release_version='v6.13.0-release',
                    runner=lambda argv:subprocess.run([go,*argv[1:]],capture_output=True,check=True))
            with self.assertRaises(ValueError):
                assets.verify_roi_buildinfo(out_bin,commit,'arm64',release_version='v6.13.0-release',
                    runner=lambda argv:subprocess.run([go,*argv[1:]],capture_output=True,check=True))
            # Verify ldflags check rejects wrong RainbondVersion when -ldflags is present in buildinfo.
            with self.assertRaises(ValueError):
                assets.verify_roi_buildinfo(out_bin,commit,'amd64',release_version='v6.14.0-release',
                    runner=lambda argv:(f'bin: go1.27.4\n\tbuild\t-trimpath=true\n\tbuild\t-ldflags="{ldflags}"\n\tbuild\tCGO_ENABLED=0\n\tbuild\tGOOS=linux\n\tbuild\tGOARCH=amd64\n\tbuild\tvcs=git\n\tbuild\tvcs.revision={commit}\n\tbuild\tvcs.modified=false\n'))
            # Dirty tree sets vcs.modified=true and MUST be rejected.
            (repo/'dirty.txt').write_text('dirty\n')
            dirty_bin=base/'roi-dirty'
            subprocess.run([go,'build','-mod=readonly','-trimpath','-ldflags',ldflags,'-o',str(dirty_bin),'.'],
                cwd=repo,env={**os.environ,'GOOS':'linux','GOARCH':'amd64','CGO_ENABLED':'0','GOTOOLCHAIN':'local'},check=True,capture_output=True,timeout=180)
            with self.assertRaises(ValueError):
                assets.verify_roi_buildinfo(dirty_bin,commit,'amd64',release_version='v6.13.0-release',
                    runner=lambda argv:subprocess.run([go,*argv[1:]],capture_output=True,check=True))
            # Verify extract_cnb_binding enforces all 3 frozen CNB fields and rejects mutable tags.
            bref='registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:0.0.238@sha256:'+'a'*64
            rref='registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run:0.0.167@sha256:'+'b'*64
            self.assertEqual(assets.extract_cnb_binding({'images':{'builder':bref,'run':rref}},'c'*64),
                {'cnb_manifest_sha256':'c'*64,'cnb_expected_builder':bref,'cnb_expected_run':rref})
            with self.assertRaises(ValueError):
                assets.extract_cnb_binding({'images':{'builder':bref.replace(':0.0.238@',':latest@'),'run':rref}},'c'*64)
            with self.assertRaises(ValueError):
                assets.extract_cnb_binding({'images':{'builder':bref}},'c'*64)

if __name__=='__main__':unittest.main()

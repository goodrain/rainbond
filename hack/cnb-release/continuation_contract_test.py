"""Contract regressions: original producers and binary assets cannot wait on C."""
import copy
import unittest

import continuation_contract as c


class ContractTests(unittest.TestCase):
    def identity(self, run=10, path='.github/workflows/release.yml'):
        return dict(repository='goodrain/rainbond', run_id=run, attempt=2,
                    source_sha='a'*40, workflow_path=path)

    def records(self, identity, jobs, status='in_progress', conclusion=None):
        return {'run': dict(id=identity['run_id'], run_attempt=identity['attempt'],
                repository={'full_name': identity['repository']},
                head_sha=identity['source_sha'], path=identity['workflow_path'],
                status=status, conclusion=conclusion),
                'jobs': [dict(id=j, run_id=identity['run_id'],
                    run_attempt=identity['attempt'], status='completed', conclusion='success')
                    for j in jobs.values()]}

    def ref(self):
        return dict(kind='https', url='https://buildpack.rainbond.com/input.json',
                    sha256='b'*64, size=100)

    def request(self):
        platform_jobs={role+'/'+arch:i+20 for i,(role,arch) in enumerate(
            (r,a) for r in sorted(c.ROLES) for a in c.ARCHES)}
        roi=self.identity(11, '.github/workflows/release-from-rainbond.yml')
        return dict(schema_version=2, kind='rainbond-offline-continuation-request',
            mode='test', execution='plan',
            intent=dict(release='v0.0.1-release', snapshot='1'*16,
                        platform_tag='dev-cnb-'+'1'*16+'-10.2'),
            caller=self.identity(12, '.github/workflows/release-publish.yml'),
            online_manifest=self.ref(), lock=self.ref(), online_gates=self.ref(),
            platform=dict(kind='rainbond-normal-release-platform-producer/v2',
                producer=self.identity(), native_jobs=platform_jobs,
                provenance=self.ref(), producer_records=self.ref()),
            roi_assets=dict(kind='rainbond-roi-source-assets/v1', scope='binary_only',
                producer=roi, binary_jobs={'binary/amd64':50,'binary/arm64':51},
                producer_records=self.ref(), manifest=self.ref(),
                roi_source_commit='c'*40, chart=self.ref(), cluster_config=self.ref(),
                legacy_offline_job_in_scope=False),
            cnb_parts={}, runtime_kit=self.ref(), tools=self.ref())

    def test_native_success_can_prepare_with_parent_in_progress_and_preserves_bytes(self):
        r=self.request();p=r['platform'];records=self.records(p['producer'],p['native_jobs'])
        before=copy.deepcopy(records)
        self.assertTrue(c.validate_jobs(records,p['producer'],p['native_jobs']))
        self.assertEqual(records,before)
        with self.assertRaises(ValueError):c.validate_jobs(records,p['producer'],p['native_jobs'],final_parent=True)

    def test_final_parent_is_original_platform_producer_not_caller_or_roi(self):
        r=self.request();self.assertTrue(c.validate_request(r))
        for bad in (r['caller'],r['roi_assets']['producer']):
            changed=copy.deepcopy(r);changed['platform']['producer']=bad
            with self.assertRaises(ValueError):c.validate_request(changed)
        p=r['platform'];records=self.records(p['producer'],p['native_jobs'],'completed','success')
        self.assertTrue(c.validate_final_parent(r,records))
        records['run']['id']=r['caller']['run_id']
        with self.assertRaises(ValueError):c.validate_final_parent(r,records)

    def test_roi_success_is_binary_jobs_not_legacy_whole_workflow(self):
        r=self.request();a=r['roi_assets'];records=self.records(a['producer'],a['binary_jobs'],'completed','failure')
        records['jobs'].append(dict(id=99,run_id=11,run_attempt=2,status='completed',conclusion='failure'))
        self.assertTrue(c.validate_roi_assets(r,records))
        self.assertEqual(records['run']['conclusion'],'failure')
        r['roi_assets']['legacy_offline_job_in_scope']=True
        with self.assertRaises(ValueError):c.validate_request(r)

    def test_independent_test_binary_jobs_may_be_upstream_jobs_in_same_c_run(self):
        r=self.request();r['roi_assets']['scope']='independent_test';r['roi_assets']['producer']=r['caller']
        records=self.records(r['caller'],r['roi_assets']['binary_jobs'])
        self.assertTrue(c.validate_roi_assets(r,records))
        self.assertEqual(records['run']['status'],'in_progress')

    def test_request_assembled_from_typed_outputs_without_mutating_inputs(self):
        r=self.request();inputs={k:v for k,v in r.items()if k not in('schema_version','kind','mode','execution','caller')}
        before=copy.deepcopy(inputs)
        self.assertEqual(c.assemble(inputs,r['caller'],mode='test'),r)
        self.assertEqual(inputs,before)

    def test_roi_manifest_binds_native_binary_jobs_and_actual_source_commit(self):
        r=self.request();roi=r['roi_assets']
        manifest=dict(schema_version=1,kind='rainbond-roi-source-assets',scope=roi['scope'],test_only=False,
            producer=roi['producer'],roi_source_commit=roi['roi_source_commit'],legacy_offline_job_in_scope=False,
            architectures={a:dict(job_id=roi['binary_jobs']['binary/'+a],roi=dict(url='https://pkg.rainbond.com/roi/'+a,sha256=('e'if a=='amd64'else'f')*64,size=100))for a in c.ARCHES})
        self.assertTrue(c.validate_roi_asset_manifest(r,manifest))
        for key,value in (('roi_source_commit','f'*40),('legacy_offline_job_in_scope',True)):
            bad=copy.deepcopy(manifest);bad[key]=value
            with self.assertRaises(ValueError):c.validate_roi_asset_manifest(r,bad)
        manifest['architectures']['arm64']['job_id']=manifest['architectures']['amd64']['job_id']
        with self.assertRaises(ValueError):c.validate_roi_asset_manifest(r,manifest)

    def test_same_successful_roi_job_may_produce_two_real_native_elf_files(self):
        import tempfile
        from pathlib import Path
        import hashlib
        import os,shutil,subprocess
        import platform_test_bundle
        request=self.request();request['roi_assets']['binary_jobs']={'binary/amd64':50,'binary/arm64':50}
        self.assertTrue(c.validate_request(request));identity=request['roi_assets']['producer']
        records=self.records(identity,{'release':50},'completed','success')
        self.assertTrue(c.validate_roi_assets(request,records))
        manifest=dict(schema_version=1,kind='rainbond-roi-source-assets',scope='binary_only',test_only=False,producer=identity,
            roi_source_commit=request['roi_assets']['roi_source_commit'],legacy_offline_job_in_scope=False,architectures={})
        with tempfile.TemporaryDirectory()as d:
            go=os.environ.get('GO_TEST_BINARY')or shutil.which('go')
            if not go:self.skipTest('Go compiler required for two actual native-format ELF fixtures')
            source=Path(d)/'main.go';source.write_text('package main\nfunc main() {}\n')
            for arch in('amd64','arm64'):
                path=Path(d)/arch
                subprocess.run([go,'build','-o',str(path),str(source)],env={**os.environ,'GOOS':'linux','GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local'},capture_output=True,check=True,timeout=180)
                body=path.read_bytes();platform_test_bundle.verify_elf(path,arch)
                manifest['architectures'][arch]={'job_id':50,'roi':{'url':'https://pkg.rainbond.com/roi/'+arch,'sha256':hashlib.sha256(body).hexdigest(),'size':len(body)}}
            self.assertTrue(c.validate_roi_asset_manifest(request,manifest))
            with self.assertRaises(ValueError):platform_test_bundle.verify_elf(Path(d)/'amd64','arm64')
        manifest['architectures']['arm64']['roi']=manifest['architectures']['amd64']['roi']
        with self.assertRaises(ValueError):c.validate_roi_asset_manifest(request,manifest)
        records['jobs'][0]['conclusion']='failure'
        with self.assertRaises(ValueError):c.validate_roi_assets(request,records)
        request=self.request();request['platform']['native_jobs']['rainbond/arm64']=request['platform']['native_jobs']['rainbond/amd64']
        with self.assertRaises(ValueError):c.validate_request(request)

    def test_bad_binary_attempt_job_failure_and_unknown_parent_state_rejected(self):
        r=self.request();a=r['roi_assets']
        for field,value in (('run_attempt',1),('conclusion','failure'),('status','in_progress')):
            records=self.records(a['producer'],a['binary_jobs']);records['jobs'][0][field]=value
            with self.assertRaises(ValueError):c.validate_roi_assets(r,records)
        records=self.records(a['producer'],a['binary_jobs']);records['run']['status']='invented'
        with self.assertRaises(ValueError):c.validate_roi_assets(r,records)

    def test_archive_origin_remains_gitee_without_invented_git_commit(self):
        origin=dict(kind='archive',provider='gitee',url='https://gitee.com/example/sdk/repository/archive/main.zip',
                    archive_sha256='d'*64,size=1234,origin_commit=None,capture=self.ref())
        self.assertTrue(c.validate_origin(origin))
        changed=dict(origin,origin_commit='invented-github-equivalence')
        with self.assertRaises(ValueError):c.validate_origin(changed)
        changed=dict(origin,provider='github')
        with self.assertRaises(ValueError):c.validate_origin(changed)

    def test_bounded_typed_refs_and_explicit_production_contract(self):
        r=self.request();r['mode']='production';r['intent']['release']='v6.10.1-release';r['intent']['platform_tag']='v6.10.1-release'
        self.assertTrue(c.validate_request(r))
        for key,value in (('size',c.MAX_META+1),('url','https://user:password@example.com/a')):
            ref=self.ref();ref[key]=value
            with self.assertRaises(ValueError):c.validate_ref(ref)
        r['execute_formal_release']=True
        with self.assertRaises(ValueError):c.validate_request(r)


if __name__=='__main__':unittest.main()

# capability_id: rainbond.cnb-release.schema2-offline-consumers
"""Schema2 candidate consumers bind the original lock bytes without reserializing."""
import hashlib,importlib.util,json,runpy,subprocess,sys,tempfile,types,unittest
from pathlib import Path
from unittest.mock import Mock,patch
import buildkit_proof,inventory,online
import offline_continuation as continuation
import offline_inputs as inputs
import offline_workflow as workflow


class Schema2ConsumerTests(unittest.TestCase):
    def fixture(self):
        raw=b'{ "release": "v6.13.0-release", "original": true }\n'
        manifest={'schema_version':1,'release':'v6.13.0-release','snapshot':'1'*16,
            'lock_sha256':hashlib.sha256(raw).hexdigest(),'packages':[],
            'online_readiness':{'schema_version':2,'purpose':'release_candidate','test_only':False}}
        return raw,manifest

    def test_bound_candidate_validator_uses_exact_raw_lock_hash_and_candidate_api(self):
        raw,manifest=self.fixture();legacy=Mock(return_value=False)
        with patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
            self.assertIs(inputs.bind_online_validator(raw,legacy)(manifest),True)
        candidate.assert_called_once_with(manifest,inventory,buildkit_proof,json.loads(raw),hashlib.sha256(raw).hexdigest())
        legacy.assert_not_called()
        self.assertNotEqual(hashlib.sha256(raw).hexdigest(),hashlib.sha256(json.dumps(json.loads(raw)).encode()).hexdigest())

    def test_corrupt_missing_or_reformatted_lock_cannot_reach_candidate_validator(self):
        raw,manifest=self.fixture()
        for changed in(None,b'not-json',raw+b' ',b'{}'):
            with self.subTest(lock=changed),patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
                with self.assertRaises(ValueError):inputs.bind_online_validator(changed,lambda _:True)(manifest)
                candidate.assert_not_called()

    def test_legacy_schema_uses_existing_callback_unchanged(self):
        _,manifest=self.fixture();manifest['online_readiness']={'schema_version':1,'test_only':True}
        legacy=Mock(return_value=True)
        with patch.object(online,'verify_candidate',create=True)as candidate:
            self.assertIs(inputs.bind_online_validator(None,legacy)(manifest),True)
        legacy.assert_called_once_with(manifest);candidate.assert_not_called()

    def test_workflow_validator_accepts_schema2_only_with_bound_raw_lock(self):
        raw,manifest=self.fixture()
        with patch.object(online,'verify_candidate',create=True,return_value=True)as candidate,patch.object(online,'verify')as legacy:
            self.assertIs(workflow.online_validator(manifest,raw_lock=raw),True)
            candidate.assert_called_once_with(manifest,inventory,buildkit_proof,json.loads(raw),hashlib.sha256(raw).hexdigest())
            legacy.assert_not_called()

    def test_continuation_cli_binds_original_fixed_lock_before_its_validator(self):
        raw,manifest=self.fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();(root/'lock.json').write_bytes(raw)
            request={'lock':{'path':'lock.json','sha256':hashlib.sha256(raw).hexdigest()}}
            request_raw=json.dumps(request).encode();(root/'request.json').write_bytes(request_raw)
            def plan(value,directory,*,online_validator):
                self.assertIs(online_validator(manifest),True);return {'validated':True}
            argv=['offline_continuation','plan','--request',str(root/'request.json'),'--request-sha256',hashlib.sha256(request_raw).hexdigest(),'--root',str(root),'--output',str(root/'result.json')]
            with patch('sys.argv',argv),patch.object(continuation,'plan',side_effect=plan),patch.object(online,'verify_candidate',create=True,return_value=True)as candidate,patch.object(online,'verify',return_value=False)as legacy:
                continuation.main()
                candidate.assert_called_once_with(manifest,inventory,buildkit_proof,json.loads(raw),hashlib.sha256(raw).hexdigest());legacy.assert_not_called()


    def test_input_gate_binds_its_resolver_lock_and_rejects_byte_drift(self):
        import offline_pipeline_test as fixtures
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();request,resolver,_,objects,put=fixtures.PipelineTests().fixture(root)
            raw=objects[request['lock']['sha256']];manifest=json.loads(objects[request['online_manifest']['sha256']])
            manifest['online_readiness']={'schema_version':2,'purpose':'release_candidate','test_only':False}
            request['online_manifest']=put(manifest)
            gates=json.loads(objects[request['online_gates']['sha256']]);gates['online_manifest_sha256']=request['online_manifest']['sha256'];request['online_gates']=put(gates)
            legacy=Mock(return_value=False)
            with patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
                self.assertEqual(inputs.verify_online_gates(request,resolver,legacy)[1],raw)
                candidate.assert_called_once_with(manifest,inventory,buildkit_proof,json.loads(raw),hashlib.sha256(raw).hexdigest());legacy.assert_not_called()
            objects[request['lock']['sha256']]=raw+b' '
            with patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
                with self.assertRaises(ValueError):inputs.verify_online_gates(request,resolver,legacy)
                candidate.assert_not_called()

    def test_final_acceptance_requires_bound_raw_lock_for_schema2(self):
        raw,manifest=self.fixture();online_raw=json.dumps(manifest).encode()
        descriptor=json.dumps({'kind':'rainbond-offline-continuation','online_mutated':False,
            'original_platform_producer':{},'original_online_manifest_sha256':hashlib.sha256(online_raw).hexdigest(),
            'original_lock_sha256':hashlib.sha256(raw).hexdigest()}).encode()
        for lock in(None,raw+b' '):
            with self.subTest(lock=lock),patch.object(continuation,'validate_producer',return_value=True),patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
                with self.assertRaises(ValueError):continuation.finalize_acceptance(descriptor,{}, {}, {},
                    original_platform_records={},original_online_bytes=online_raw,original_lock_bytes=lock,online_validator=lambda _:True)
                candidate.assert_not_called()
        with patch.object(continuation,'validate_producer',return_value=True),patch.object(online,'verify_candidate',create=True,return_value=True)as candidate:
            # Native receipts are deliberately absent: this only verifies the lock boundary.
            with self.assertRaises(ValueError):continuation.finalize_acceptance(descriptor,{}, {}, {},
                original_platform_records={},original_online_bytes=online_raw,original_lock_bytes=raw,online_validator=lambda _:False)
            candidate.assert_called_once_with(manifest,inventory,buildkit_proof,json.loads(raw),hashlib.sha256(raw).hexdigest())


class RuntimeKitDependencyTests(unittest.TestCase):
    def test_real_schema2_candidate_never_rebinds_public_release_on_success_or_rejection(self):
        root=Path(__file__).resolve().parent
        spec=importlib.util.spec_from_file_location('public_release_fixture',root.parent/'release'/'release.py')
        public=importlib.util.module_from_spec(spec);spec.loader.exec_module(public)
        preparer=types.SimpleNamespace(**runpy.run_path(str(root/'release.py')))
        with patch.dict(sys.modules,{'release':public}):
            import online_candidate_test as fixtures
            # The fixture uses real source hashes; only its preparer reference is
            # supplied explicitly, without changing the process module registry.
            with patch.object(fixtures,'release',preparer):
                manifest,lock,_=fixtures.OnlineCandidateTests().accepted()
            raw=fixtures.canonical(lock);legacy=Mock(return_value=False)
            class ModuleRegistry(dict):
                def __setitem__(self,name,value):
                    if name=='release':raise AssertionError('consumer rebound the global publisher module')
                    super().__setitem__(name,value)
            for previous in(public,None):
                with self.subTest(previous=previous is public),patch.dict(sys.modules):
                    if previous is None:sys.modules.pop('release',None)
                    for accepted in(True,False):
                        value=json.loads(json.dumps(manifest))
                        if not accepted:value['online_readiness']['state']='unverified'
                        validator=inputs.bind_online_validator(raw,legacy)
                        with patch.object(sys,'modules',ModuleRegistry(sys.modules)):
                            if accepted:self.assertIs(validator(value),True)
                            else:
                                with self.assertRaises(ValueError):validator(value)
                        self.assertIs(sys.modules.get('release'),previous)
            legacy.assert_not_called()
            self.assertEqual(public.parse_tag('v6.13.0-release'),(6,13,0))

    def test_real_platform_and_cnb_import_orders_preserve_both_consumers(self):
        root=Path(__file__).resolve().parent
        script='''import json,runpy,sys,types
from pathlib import Path
from unittest.mock import Mock,patch
root=Path(sys.argv[1]);public_first=sys.argv[2]=='platform-first'
sys.path.insert(0,str(root))
if public_first:
    sys.path.insert(0,str(root.parent/'release'))
    import release
import offline_inputs
original=sys.modules.get('release');files=offline_inputs.online_verifier_files()
assert sys.modules.get('release') is original
if not public_first:
    assert original is None
    sys.path.insert(0,str(root.parent/'release'))
    import release
public=release
assert Path(public.__file__).resolve()==root.parent/'release'/'release.py'
import offline_workflow
import online_candidate_test as fixtures
preparer=types.SimpleNamespace(**runpy.run_path(str(root/'release.py')))
with patch.object(fixtures,'release',preparer):
    manifest,lock,_=fixtures.OnlineCandidateTests().accepted()
assert set(preparer.PREPARER_FILES)<=files
kit=offline_workflow.manifest(root)
assert set(preparer.PREPARER_FILES)<=set(kit['modules'])
validator=offline_inputs.bind_online_validator(fixtures.canonical(lock),Mock(side_effect=AssertionError('legacy fallback')))
assert validator(manifest) is True
manifest['online_readiness']['state']='unverified'
try:validator(manifest)
except ValueError:pass
else:raise AssertionError('invalid candidate accepted')
assert sys.modules['release'] is public
assert public.parse_tag('v6.13.0-release')==(6,13,0)
'''
        for order in('platform-first','cnb-first'):
            with self.subTest(order=order):
                result=subprocess.run([sys.executable,'-I','-B','-c',script,str(root),order],capture_output=True,text=True,timeout=60)
                self.assertEqual(result.returncode,0,result.stderr)

    def test_preparer_inventory_ignores_foreign_release_module_without_replacing_it(self):
        root=Path(__file__).resolve().parent
        expected=set(runpy.run_path(str(root/'release.py'))['PREPARER_FILES'])
        spec=importlib.util.spec_from_file_location('public_release_fixture',root.parent/'release'/'release.py')
        public=importlib.util.module_from_spec(spec);spec.loader.exec_module(public)
        for foreign in(public,types.SimpleNamespace(PREPARER_FILES=('foreign-preparer.py',))):
            with self.subTest(module=type(foreign).__name__),patch.dict(sys.modules,{'release':foreign}):
                before=list(sys.path)
                files=inputs.online_verifier_files();kit=workflow.manifest(root)
                self.assertTrue(expected<=files)
                self.assertNotIn('foreign-preparer.py',files)
                for name in expected:self.assertEqual(kit['modules'][name],hashlib.sha256((root/name).read_bytes()).hexdigest())
                self.assertIs(sys.modules['release'],foreign)
                self.assertEqual(sys.path,before)
        self.assertEqual(public.parse_tag('v6.13.0-release'),(6,13,0))

    def test_local_verifier_code_and_preparer_assets_are_all_committed(self):
        root=Path(__file__).resolve().parent;kit=workflow.manifest(root)
        required={'online.py','release.py','selectable_smoke.py','upstream_acceptance.py','buildkit_repair.py','php_repair.py',
            'noble_repair.py','noble_selection.py','runtime_vendor.py','runtime_roles.py','console_os_metadata.py'}|set(runpy.run_path(str(root/'release.py'))['PREPARER_FILES'])
        self.assertTrue(required<=set(kit['modules']),sorted(required-set(kit['modules'])))
        for name in required:self.assertEqual(kit['modules'][name],hashlib.sha256((root/name).read_bytes()).hexdigest())

    def test_copied_kit_imports_real_verifier_modules_and_keeps_worker_checks_in_checkout(self):
        import buildkit_proof,offline_pipeline,shutil,subprocess,sys
        source=Path(__file__).resolve().parent;kit=workflow.manifest(source)
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory).resolve();target=root/'hack'/'cnb-release';target.mkdir(parents=True)
            for name in set(kit['modules'])|set(kit['b_modules']):
                destination=target/name;destination.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source/name,destination)
            worker=buildkit_proof.source_hashes(source.parents[1]);self.assertTrue(buildkit_proof.verify_sources(worker,source.parents[1]))
            script='''import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import online,release,selectable_smoke,upstream_acceptance,buildkit_proof,buildkit_repair,php_repair,noble_repair,runtime_vendor,console_os_metadata
root=Path(sys.argv[1]);expected=json.loads(sys.argv[2])
assert Path(online.__file__).parent==root
assert release.verify_preparers(release.preparer_hashes(root),root)
assert buildkit_repair.load_recipe() and php_repair.load_recipe() and noble_repair.load_recipe()
assert upstream_acceptance.load_policy() and runtime_vendor.load_contract()
try:buildkit_proof.verify_sources(expected,root.parents[1])
except ValueError as error:
    assert 'missing' in str(error),str(error)
else:raise AssertionError('a copied runtime kit pretended to be a complete source checkout')
print('actual verifier imports and assets available; worker source checkout still required')
'''
            result=subprocess.run([sys.executable,'-I','-c',script,str(target),json.dumps(worker)],cwd=root,capture_output=True,text=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('worker source checkout still required',result.stdout)
            with self.assertRaises(ValueError):offline_pipeline.check_runtime(kit,target)


if __name__=='__main__':unittest.main()

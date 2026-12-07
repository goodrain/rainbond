"""Future normal entry points; external tool I/O injected, frozen profiles preserved."""
import copy,hashlib,json,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import inventory,noble_repair,noble_selection,release,smoke,upstream_acceptance as up
import check_upstream_python as probe
from inventory_test import base_root,dep,write_pack,write_order
HERE=Path(__file__).resolve().parent
TEMP_ROOT=str(Path(tempfile.gettempdir()).resolve())
SCANNER='docker.io/aquasec/trivy:fixed@sha256:'+'a'*64
CONFIG='sha256:'+'b'*64
IMAGE='cnb-smoke-python:amd64'
NEW='docker.io/example/noble:future@sha256:'+'e'*64

def packs(old=False):
 result={r['role'][10:]:{'image':r['image']}for r in noble_repair.load_recipe()['roles']}
 if not old:
  for name in result:result[name]['image']='docker.io/example/'+name+':future@sha256:'+hashlib.sha256(name.encode()).hexdigest()
 return result

def functional():
 tools={'pip':'26.4','msgpack':'1.2.5','urllib3':'2.9.0','msgpack_roundtrip':True}
 return {'schema_version':1,'python':'3.14.11','installed':copy.deepcopy(tools),'venv':copy.deepcopy(tools),'ensurepip':'26.4','venv_created':True,'offline_wheel_install':True}

def raw(config=CONFIG,artifact=CONFIG,repo=None,high=False):
 return {'SchemaVersion':2,'ArtifactType':'container_image','ArtifactName':artifact,'Metadata':{'ImageID':config,'ImageConfig':{'os':'linux','architecture':'amd64'},'OS':{'Family':'ubuntu','Name':'24.04'},'RepoDigests':[repo]if repo else[]},'Results':[{'Target':'image (ubuntu 24.04)','Class':'os-pkgs','Type':'ubuntu','Packages':[{'Name':'linux-libc-dev','Version':'6.8.0-152.152','Arch':'amd64'}],'Vulnerabilities':[{'VulnerabilityID':'CVE-NEW','Severity':'HIGH','PkgName':'unknown'}]if high else[]}]}

def inputs(root,old=False):
 normal=json.loads((HERE/'python-runtime/normal-contract.json').read_bytes());sdk=copy.deepcopy(normal['sdks']['amd64'])
 if not old:sdk.update(version='3.14.11',path='python/cpython-3.14.11-amd64.tgz',uri='https://downloads.example.com/python/cpython-3.14.11-amd64.tgz',sha256='f'*64,checksum='sha256:'+'f'*64)
 lock={'release':'v1.2.3-release','sources':{'rainbond':'a'*40},'scanner':SCANNER,'preparer_sha256':release.preparer_hashes(),'buildpacks':packs(old)}
 sdk['buildpack']='paketo-buildpacks/cpython@1.20.0'
 repair=release.resolve_noble_repair(lock['buildpacks'])
 if repair:lock['noble_repair']=repair
 lock['snapshot']=release.snapshot_id(lock);path=root/'lock.json';path.write_bytes(up.canonical(lock)+b'\n')
 manifest={'schema_version':1,'buildpacks':[],'artifacts':[sdk],'nginx_buildpack_version':'','release':lock['release'],'sources':lock['sources'],'snapshot':lock['snapshot'],'lock_sha256':up.sha(path.read_bytes()),'images':{'builder':'docker.io/example/builder:future@sha256:'+'c'*64,'run':'docker.io/example/run:future@sha256:'+'d'*64},'languages':{'python':[{'version':'3.14','default':True}]}}
 return lock,manifest,path

class NobleSelectionTests(unittest.TestCase):
 def test_full_old_descriptor_and_native_build_are_unchanged(self):
  old=packs(True);recipe=noble_repair.load_recipe();expected={'recipe_version':noble_repair.RECIPE_VERSION,'recipe_sha256':release.sha256(HERE/'noble-remediation.json'),'compiler_image':recipe['compiler_image'],'upstream_images':{n:r['image']for n,r in old.items()}}
  self.assertEqual(noble_selection.inputs(old),expected);lock={'buildpacks':old,'noble_repair':expected}
  with patch.object(noble_repair,'build',return_value='legacy')as build:
   self.assertEqual(noble_selection.build(lock,'amd64','/unused','127.0.0.1:1234/test'),'legacy');build.assert_called_once_with(lock,'amd64','/unused','127.0.0.1:1234/test')
 def test_partial_update_selects_only_original_matched_targets_and_reaches_compilation(self):
  selected=packs(True);selected['cpython']=packs()['cpython'];plan=release.resolve_noble_repair(selected)
  self.assertEqual(plan['selection_kind'],'audited-subset');self.assertEqual(set(plan['upstream_images']),set(selected)-{'cpython'})
  for arch in ['amd64','arm64']:
   rows=[r for r in noble_repair.load_recipe()['targets']if r['architecture']==arch and noble_selection.role_name(r['role'])in plan['upstream_images']]
   self.assertTrue(rows);self.assertTrue(all(r['role']!='buildpack-cpython'for r in rows));self.assertEqual(hashlib.sha256(noble_selection.canonical(rows)).hexdigest(),plan['selected_targets_sha256'][arch])
  lock={'buildpacks':selected,'noble_repair':plan};lock['snapshot']=release.snapshot_id(lock);observed=[]
  def compile_only(members,*args):observed.extend(members);raise RuntimeError('stop before external compilation')
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t,patch.object(noble_selection,'native'),patch.object(noble_selection,'compile_source',side_effect=compile_only):
   with self.assertRaisesRegex(RuntimeError,'stop before external'):noble_selection.build(lock,'amd64',Path(t)/'work','127.0.0.1:1234/test')
  self.assertTrue(observed);self.assertTrue(all(r['role']!='buildpack-cpython'for r in observed));self.assertIn('full_recipe_applied=False',(HERE/'noble_selection.py').read_text())
 def test_all_new_use_upstream_and_malformed_selection_fails(self):
  self.assertIsNone(release.resolve_noble_repair(packs()));value=packs(True);value['cpython']['image']='mutable:latest'
  with self.assertRaises(ValueError):release.resolve_noble_repair(value)

class PythonStrictTests(unittest.TestCase):
 def execute(self,root,*,high=False,change=None,versions=None,default=b'cnb-smoke\n'):
  lock,manifest,path=inputs(root);report=raw(high=high)
  if change:change(lock,manifest,path,report)
  events=[];output=root/'result'
  def command(argv,environment=None):
   if argv[1:3]==['image','inspect']:events.append('inspect');return json.dumps([{'Id':CONFIG,'Os':'linux','Architecture':'amd64'}]).encode()
   self.assertEqual(argv[argv.index('--network')+1],'none');self.assertNotIn('/var/run/docker.sock',' '.join(argv));self.assertNotIn('/root/.docker',' '.join(argv))
   if '--entrypoint'in argv:events.append('probe');return json.dumps(versions or functional()).encode()
   events.append('default');return default
  def scan(argv,**kwargs):
   events.append('scan')
   for flag,expected in [('--exit-code','1'),('--severity','HIGH,CRITICAL'),('--ignorefile','/dev/null'),('--scanners','vuln,secret')]:self.assertEqual(argv[argv.index(flag)+1],expected)
   self.assertNotIn('--ignore-unfixed',argv);return subprocess.CompletedProcess(argv,1 if high else 0,stdout=json.dumps(report).encode(),stderr=b'')
  with patch.object(up.platform,'system',return_value='Linux'),patch.object(up.platform,'machine',return_value='x86_64'),patch.object(up,'checked',side_effect=command),patch.object(up.subprocess,'run',side_effect=scan),patch.object(up.python_smoke_scan,'scan_application',side_effect=AssertionError('new SDK cannot inherit old profile')):
   try:result=up.scan_python(SCANNER,IMAGE,'amd64',manifest,path,output);error=None
   except ValueError as caught:result=None;error=caught
  return result,error,events,output
 def test_new_sdk_reaches_fresh_strict_scan_and_real_runtime_entrypoint_without_old_profile(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   result,error,events,output=self.execute(Path(t));self.assertIsNone(error);self.assertTrue(result['strict_clean']);self.assertEqual(result['dispositions'],[]);self.assertLess(events.index('scan'),events.index('probe'));self.assertEqual(events[-1],'default');self.assertEqual(result['runtime']['actual_versions']['installed']['pip'],'26.4');self.assertTrue((output/'trivy-raw.json').is_file())
 def test_high_raw_malformed_binding_or_prior_disposition_never_reaches_runtime(self):
  for case in ['high','config','arch','malformed-results','bad-finding','modified','secret','package','lock-bytes']:
   with self.subTest(case=case),tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
    def change(lock,manifest,path,report):
     if case=='config':report['Metadata']['ImageID']='sha256:'+'f'*64
     elif case=='arch':report['Metadata']['ImageConfig']['architecture']='arm64'
     elif case=='malformed-results':report['Results']=[{}]
     elif case=='bad-finding':report['Results'][0]['Vulnerabilities']=[{'VulnerabilityID':'CVE-X'}]
     elif case=='modified':report['Results'][0]['ExperimentalModifiedFindings']=[{'ignored':True}]
     elif case=='secret':report['Results'].append({'Target':'/fixture','Class':'secret','Secrets':[{'RuleID':'synthetic-test','Severity':'HIGH'}]})
     elif case=='package':report['Results'][0]['Packages']=[{}]
     elif case=='lock-bytes':path.write_bytes(path.read_bytes()+b'\n')
    result,error,events,output=self.execute(Path(t),high=case=='high',change=change);self.assertIsNone(result);self.assertIsInstance(error,ValueError);self.assertNotIn('probe',events);self.assertFalse((output/'python-runtime-acceptance.json').exists())
    if case!='lock-bytes':self.assertTrue((output/'trivy-raw.json').exists())
    if case in ('high','secret'):self.assertFalse(json.loads((output/'classification.json').read_bytes())['strict_clean'])
 def test_low_implementation_or_failed_functionality_remains_blocking(self):
  for part in ['pip','msgpack','urllib3','ensurepip','python','venv','wheel','roundtrip','missing']:
   with self.subTest(part=part),tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
    value=functional()
    if part in ['pip','msgpack','urllib3']:value['installed'][part]='1.0'
    elif part=='ensurepip':value['ensurepip']='1.0'
    elif part=='python':value['python']='3.13.12'
    elif part=='venv':value['venv_created']=False
    elif part=='wheel':value['offline_wheel_install']=False
    elif part=='roundtrip':value['venv']['msgpack_roundtrip']=False
    else:del value['installed']['urllib3']
    result,error,events,output=self.execute(Path(t),versions=value);self.assertIsNone(result);self.assertIsInstance(error,ValueError);self.assertNotIn('default',events)
 def test_matching_legacy_input_and_errors_stay_on_original_gate(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   root=Path(t);lock,manifest,path=inputs(root,True)
   with patch.object(up.python_smoke_scan,'scan_application',return_value={'legacy':True})as legacy,patch.object(up,'verify_source',side_effect=AssertionError('wrong route')):
    self.assertEqual(up.scan_python(SCANNER,IMAGE,'amd64',manifest,path,root/'out'),{'legacy':True});legacy.assert_called_once_with(SCANNER,IMAGE,'amd64',manifest,path,root/'out')
   with patch.object(up.python_smoke_scan,'scan_application',side_effect=ValueError('old physical mismatch')),patch.object(up,'scan_raw')as scan:
    with self.assertRaisesRegex(ValueError,'old physical mismatch'):up.scan_python(SCANNER,IMAGE,'amd64',manifest,path,root/'out')
    scan.assert_not_called()

 def test_unrelated_helper_upgrade_keeps_matched_primary_python_on_legacy_control(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   root=Path(t);lock,manifest,path=inputs(root,True);lock['buildpacks']['cpython']=packs()['cpython'];lock['noble_repair']=release.resolve_noble_repair(lock['buildpacks']);lock.pop('snapshot');lock['snapshot']=release.snapshot_id(lock);path.write_bytes(up.canonical(lock)+b'\n');manifest.update(snapshot=lock['snapshot'],lock_sha256=up.sha(path.read_bytes()))
   with patch.object(up.python_smoke_scan,'scan_application',return_value={'legacy':True})as legacy:
    self.assertEqual(up.scan_python(SCANNER,IMAGE,'amd64',manifest,path,root/'out'),{'legacy':True});legacy.assert_called_once()

class NobleStrictTests(unittest.TestCase):
 def execute(self,root,high=False,change=None,legacy_error=None):
  cfg=json.dumps({'architecture':'amd64','os':'linux'}).encode();config='sha256:'+up.sha(cfg);man=json.dumps({'schemaVersion':2,'config':{'digest':config,'size':len(cfg)}}).encode();digest='sha256:'+up.sha(man);child=up.noble_header_vex.canonical_reference(NEW).split('@')[0]+'@'+digest;report=raw(config,child,child,high)
  if change:change(report)
  def command(argv,environment=None):
   if argv[1]=='digest':return digest.encode()
   if argv[1]=='manifest':return man
   if argv[1]=='blob':return cfg
   raise AssertionError(argv)
  def scan(argv,**kw):self.assertEqual(argv[-1],child);return subprocess.CompletedProcess(argv,1 if high else 0,stdout=json.dumps(report).encode(),stderr=b'')
  with patch.object(up,'checked',side_effect=command),patch.object(up.subprocess,'run',side_effect=scan),patch.object(up.noble_header_vex,'scan_image',side_effect=legacy_error or AssertionError('new clean bytes cannot inherit old assessment'))as legacy:
   try:result=up.scan_noble(SCANNER,NEW,'amd64',root/'out');error=None
   except ValueError as caught:result=None;error=caught
  return result,error,legacy.call_count
 def test_new_version_or_same_version_changed_header_zero_high_reaches_strict(self):
  for version in ['6.8.0-152.152','6.8.0-151.151']:
   with self.subTest(version=version),tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
    result,error,calls=self.execute(Path(t),change=lambda report:report['Results'][0]['Packages'][0].update(Version=version));self.assertIsNone(error);self.assertTrue(result['strict_clean']);self.assertEqual(calls,0);self.assertEqual(result['dispositions'],[])
 def test_unknown_high_raw_binding_malformed_and_modified_reports_fail(self):
  for case in ['high','config','repo','findings','modified']:
   with self.subTest(case=case),tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
    def change(report):
     if case=='config':report['Metadata']['ImageID']=CONFIG
     elif case=='repo':report['Metadata']['RepoDigests']=['docker.io/wrong@sha256:'+'f'*64]
     elif case=='findings':report['Results'][0]['Vulnerabilities']=None
     elif case=='modified':report['Results'][0]['ExperimentalModifiedFindings']=[{'ignored':True}]
    result,error,calls=self.execute(Path(t),high=case=='high',change=change);self.assertIsNone(result);self.assertIsInstance(error,ValueError);self.assertEqual(calls,0)
 def test_derived_old_finding_requires_original_physical_proof_and_never_falls_back(self):
  subject=up.noble_header_vex.load_assessment()['subjects'][0];cve=up.noble_header_vex.load_assessment()['cves'][0]
  def matching(report):
   report['Results'][0]['Packages'][0].update(Version=subject['version'],Identifier={'PURL':subject['package_purl']})
   report['Results'][0]['Vulnerabilities']=[{'VulnerabilityID':cve,'Severity':'HIGH','PkgName':subject['package'],'InstalledVersion':subject['version'],'PkgIdentifier':{'PURL':subject['package_purl']}}]
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   result,error,calls=self.execute(Path(t),high=True,change=matching,legacy_error=ValueError('physical evidence mismatch'))
   self.assertIsNone(result);self.assertEqual(str(error),'physical evidence mismatch');self.assertEqual(calls,1)

 def test_exact_old_subject_retains_original_attestation_failure(self):
  subject=up.noble_header_vex.load_assessment()['subjects'][0]
  with patch.object(up.noble_header_vex,'scan_image',side_effect=ValueError('physical mismatch'))as old,patch.object(up,'scan_raw')as strict:
   with self.assertRaisesRegex(ValueError,'physical mismatch'):up.scan_noble(SCANNER,subject['image'],subject['architecture'],'/unused')
   old.assert_called_once();strict.assert_not_called()

class ArchitectureIntersectionTests(unittest.TestCase):
 def inspect(self,root,disjoint=False):
  roots={}
  for arch in ['amd64','arm64']:
   target=root/arch;base_root(target,arch);versions=['26.14.0']if disjoint and arch=='amd64'else['24.23.0']
   if not disjoint and arch=='amd64':versions.append('26.14.0')
   write_pack(target,'paketo-buildpacks/node-engine','8.0.2',[dep('node',v,arch=arch)for v in versions]);roots[arch]=target
  php=root/'php';write_pack(php,'paketo-buildpacks/php-dist','1.0',[dep('php','8.3.11',stack='io.buildpacks.stacks.jammy')]);write_pack(php,'paketo-buildpacks/php','1.0',children=[('paketo-buildpacks/php-dist','1.0')]);write_order(php,[('paketo-buildpacks/php','1.0')]);roots['amd64-php']=php
  return inventory.inspect_roots(roots)
 def test_real_two_root_intersection_hides_amd_only_patch_keeps_artifact_and_php_scope(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   value=self.inspect(Path(t));self.assertEqual([r['version']for r in value['languages']['nodejs']],['24.23.0']);self.assertEqual(value['language_architectures']['nodejs'],['amd64','arm64']);self.assertTrue(any(r['version']=='26.14.0'and r['architectures']==['amd64']for r in value['artifacts']));self.assertEqual(value['language_architectures']['php'],['amd64'])
 def test_no_common_patch_fails_existing_normal_default_selection(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   value=self.inspect(Path(t),True);self.assertEqual(value['languages']['nodejs'],[])
   with self.assertRaises(ValueError):release.apply_defaults(value['languages'],{'nodejs':'24'},architectures=value['language_architectures'])

class NobleWorkflowTests(unittest.TestCase):
 def execute(self, root, fail=False):
  import yaml,os,buildkit_proof
  document=yaml.safe_load((HERE.parents[1]/'.github/workflows/cnb-noble-buildpacks.yml').read_text())
  step=next(step for step in document['jobs']['image']['steps'] if step.get('name','').startswith('Rebuild and strictly scan'))
  script=step['run'].split("python3 - <<'PY'\n",1)[1].rsplit('\nPY',1)[0]
  selected=packs();selected['go']=packs(True)['go'];plan=release.resolve_noble_repair(selected)
  lock={'buildpacks':selected,'noble_repair':plan,'scanner':SCANNER,'preparer_sha256':release.preparer_hashes(),'worker_sha256':{}}
  (root/'lock.json').write_text(json.dumps(lock));calls=[]
  repaired='127.0.0.1:1234/test/go@sha256:'+'c'*64
  def scan(scanner,image,arch):
   calls.append(image)
   if fail and image!=repaired:raise ValueError('unknown upstream HIGH')
  with patch.dict(os.environ,{'RUNNER_TEMP':str(root),'ARCHITECTURE':'amd64','CNB_NOBLE_REGISTRY':'127.0.0.1:1234'}),patch.object(buildkit_proof,'verify_sources'),patch.object(noble_selection,'build',return_value={'complete':True,'images':{'go':repaired},'selection_kind':'audited-subset','full_recipe_applied':False}),patch.object(smoke,'scan_image',side_effect=scan):
   try:exec(compile(script,'actual_noble_workflow','exec'),{});error=None
   except ValueError as caught:error=caught
  return calls,error,lock,repaired
 def test_actual_workflow_scans_repaired_and_each_unmatched_real_upstream_before_success_receipt(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   root=Path(t);calls,error,lock,repaired=self.execute(root);self.assertIsNone(error)
   self.assertEqual(calls,[repaired]+[lock['buildpacks'][name]['image']for name in sorted(set(lock['buildpacks'])-{'go'})])
   evidence=json.loads((root/'cnb-noble-evidence.json').read_bytes());self.assertFalse(evidence['full_recipe_applied']);self.assertEqual(set(evidence['strictly_scanned_upstream_roles']),set(lock['buildpacks'])-{'go'})
 def test_actual_workflow_unmatched_high_prevents_local_success_receipt(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   root=Path(t);calls,error,lock,repaired=self.execute(root,True);self.assertIsInstance(error,ValueError);self.assertFalse((root/'cnb-noble-local.json').exists());self.assertFalse((root/'cnb-noble-evidence.json').exists())

class OfflineProbeTests(unittest.TestCase):
 def test_present_vendor_with_missing_version_cannot_claim_optional_absence(self):
  from types import ModuleType,SimpleNamespace
  pip=ModuleType('pip');pip.__version__='26.4'
  def imported(name):
   if name=='pip._vendor.msgpack':raise ModuleNotFoundError('optional component absent',name=name)
   return SimpleNamespace(__version__=None)
  with patch.dict(sys.modules,{'pip':pip}),patch.object(probe.importlib,'import_module',side_effect=imported):
   with self.assertRaisesRegex(ValueError,'actual version'):exec(probe.INSPECT,{})
 def test_real_local_offline_venv_wheel_install_and_import(self):
  with tempfile.TemporaryDirectory(dir=TEMP_ROOT)as t:
   policy=up.load_policy();policy['minimum_versions']={key:'0.0'for key in policy['minimum_versions']};p=Path(t)/'test-only-policy.json';p.write_text(json.dumps(policy))
   result=subprocess.run([sys.executable,'-B',str(HERE/'check_upstream_python.py'),'--python-default',str(sys.version_info.major)+'.'+str(sys.version_info.minor),'--policy',str(p)],capture_output=True,text=True,timeout=120)
   self.assertEqual(result.returncode,0,result.stderr);value=json.loads(result.stdout);self.assertTrue(value['venv_created']);self.assertTrue(value['offline_wheel_install'])

if __name__=='__main__':unittest.main()

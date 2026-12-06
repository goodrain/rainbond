import base64,contextlib,hashlib,io,json,os,shutil,stat,subprocess,sys,tempfile,types,unittest
from pathlib import Path
from unittest.mock import patch
import offline_set,offline_delivery,offline_storage,server_controller as module
from offline_set_test import fixture
import offline_delivery_test as delivery_fixture

class Memory:
 def __init__(self,data):pass
 def __enter__(self):return '/public-fixture-memfd'
 def __exit__(self,*args):pass

class PermissionAndLeaseTests(unittest.TestCase):
 def test_actual_umask002_bootstrap_and_document_are_strict_publisher_sources(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   root=Path(temp);old=os.umask(0o002)
   try:
    values=fixture(root);proof=offline_set.prepare(*values[:4],'d'*40,root/'work',source_proofs=values[4],original_sdk_plan=json.loads(Path(values[4][0]['path']).read_bytes())['sdk_plan'])
    archive=root/'work'/proof['bootstrap']['name'];self.assertEqual(stat.S_IMODE(archive.stat().st_mode),0o400)
    folder=root/'document';folder.mkdir(mode=0o700);raw=b'{"public":"document fixture"}\n'
    target=module.write_document(folder,'dev-cnb-6d76cd1fd77dcac7-123.1',raw)
    self.assertEqual(stat.S_IMODE(target.stat().st_mode),0o400);self.assertEqual(target.read_bytes(),raw)
    self.assertEqual(os.umask(0o002),0o002)
   finally:os.umask(old)

 def test_real_frozen_upload_readback_inherits_private_wrapper_umask_and_restores002(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   root=Path(temp);home=root/'home';home.mkdir(mode=0o700);(home/'cnb-transfer').mkdir(mode=0o700)
   previous=os.umask(0o002)
   try:
    values=delivery_fixture.DeliveryTests().fixture(root);raw=offline_delivery.document(*values);doc=json.loads(raw)
    work=module.owned_root(doc['platform_tag'],home,create=True);source=module.write_document(work,doc['platform_tag'],raw)
    tool=work/'client';header=bytearray(64);header[:6]=b'\x7fELF\x02\x01';header[18:20]=(62).to_bytes(2,'little');tool.write_bytes(header);tool.chmod(0o500)
    checksum=hashlib.sha256(header).hexdigest();config=b'public opaque config fixture'
    binding={'document_sha256':hashlib.sha256(raw).hexdigest(),'cnb_manifest_sha256':values[1]['sha256'],'platform_provenance_sha256':values[0]['sha256'],'snapshot':doc['snapshot'],'platform_tag':doc['platform_tag']}
    envelope={'schema_version':1,'binding':binding,'subject':{'kind':'offline_set'},'client_path':str(tool),'client_sha256':checksum,
       'tos_config_b64':base64.b64encode(config).decode(),'tos_config_sha256':hashlib.sha256(config).hexdigest(),
       'source_path':str(source),'source_sha256':binding['document_sha256'],'source_size':len(raw),'disk_budget_bytes':2*len(raw)+1024**3}
    copied={};modes=[]
    def runner(argv,**kwargs):
     if argv[1]=='stat':return module.primitives.Completed(6,b'HTTP status: 404\nCode: NoSuchKey\n',b'')
     if argv[2].startswith('tos://'):
      p=Path(argv[3]);p.write_bytes(copied[argv[2]]);modes.append(stat.S_IMODE(p.stat().st_mode))
     else:copied[argv[3]]=Path(argv[2]).read_bytes()
     return module.primitives.Completed(0,b'',b'')
    with patch.object(offline_storage,'require_linux',return_value=None),patch.object(offline_storage.shutil,'disk_usage',return_value=types.SimpleNamespace(free=32*1024**3)):
     result=module.publish(envelope,raw,Path(values[1]['path']).read_bytes(),Path(values[0]['path']).read_bytes(),work,
         verified_memfd_client_sha256=checksum,home=home,runner=runner,memory_factory=Memory,public_open=lambda request,timeout:io.BytesIO(raw))
    self.assertTrue(result['public_whole_object_verified']);self.assertEqual(modes,[0o600]);self.assertEqual(os.umask(0o002),0o002)
    with self.assertRaises(ValueError):
     with module.private_creation_umask():raise ValueError('public fixture failure')
    self.assertEqual(os.umask(0o002),0o002)
   finally:os.umask(previous)

 def test_one_transaction_retains_real_flock_across_all_four_phases_and_nested_helpers(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   home=Path(temp);namespace=home/'cnb-transfer';namespace.mkdir(mode=0o700);seen=[]
   code="import fcntl,sys;f=open(sys.argv[1],'a+b');fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)"
   def locked(stage):
    def callback():
     with module.pack_lease(home):
      result=subprocess.run([sys.executable,'-c',code,str(namespace/'.cnb-pack.lock')],capture_output=True)
      self.assertNotEqual(result.returncode,0);seen.append(stage)
     return stage
    return callback
   module.transaction({stage:locked(stage)for stage in('incoming','pack','publish','cleanup')},home=home)
   self.assertEqual(seen,['incoming','pack','publish','cleanup'])
   self.assertEqual(subprocess.run([sys.executable,'-c',code,str(namespace/'.cnb-pack.lock')],capture_output=True).returncode,0)

 def test_real_frozen_normal_held_lock_is_reused_without_different_module_registry(self):
  source=Path(__file__).with_name('server_archive.py')
  self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),module.NORMAL_ARCHIVE_SHA)
  normal=types.ModuleType('server_archive');normal.__file__=str(source)
  # Lease-only code uses no inventory methods. This local stub avoids importing
  # the unrelated parser dependency on server Python3.10, without changing code.
  with patch.dict(sys.modules,{'inventory':types.ModuleType('inventory'),'server_archive':normal}):
   exec(compile(source.read_bytes(),str(source),'exec'),normal.__dict__)
   with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
    home=Path(temp);namespace=home/'cnb-transfer';namespace.mkdir(mode=0o700)
    with patch.object(normal.shutil,'disk_usage',return_value=types.SimpleNamespace(free=32*1024**3)),normal.pack_lock(namespace,timeout_seconds=0):
     expected=dict(normal._LOCKS)
     with module.pack_lease(home):
      self.assertEqual(normal._LOCKS,expected);self.assertNotIn(str(namespace),module._HELD)
     normal._held_lock(namespace)
    self.assertEqual(normal._LOCKS,{})

if __name__=='__main__':unittest.main()

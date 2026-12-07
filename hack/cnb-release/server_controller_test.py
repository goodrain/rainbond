import copy,hashlib,json,os,stat,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import server_controller as module
import offline_set
import offline_delivery
import offline_delivery_test as delivery_fixtures
from offline_set_test import fixture


class ControllerTests(unittest.TestCase):
 def home(self,root):
  home=root/'home';home.mkdir(mode=0o700);(home/'cnb-transfer').mkdir(mode=0o700);return home

 def test_common_lease_rejects_contention_and_does_not_touch_other_files(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);home=self.home(root);canary=home/'keep';canary.write_bytes(b'public own fixture')
   with module.pack_lease(home):
    with module.pack_lease(home):self.assertIn(str(home/'cnb-transfer'),module._HELD)
   with module.pack_lease(home):pass
   self.assertEqual(canary.read_bytes(),b'public own fixture')
   self.assertEqual(stat.S_IMODE((home/'cnb-transfer/.cnb-pack.lock').stat().st_mode),0o600)

 def test_sdk_authority_runs_only_fixed_binary_api_with_empty_secret_environment(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);tool=root/'checker';body=bytearray(64);body[:6]=b'\x7fELF\x02\x01';body[18:20]=(62).to_bytes(2,'little');tool.write_bytes(body);tool.chmod(0o500)
   expected=[{'Name':'install.sh','URLs':['https://example.org/install.sh'],'Required':True}];seen=[]
   def runner(argv,**kwargs):
    seen.append(argv);self.assertEqual(argv,[str(tool),'--sdk-plan','arm64']);self.assertEqual(kwargs['timeout'],30)
    return module.primitives.Completed(0,json.dumps(expected).encode(),b'')
   with patch.object(module.platform,'system',return_value='Linux'),patch.object(module.platform,'machine',return_value='x86_64'):
    result=module.original_sdk_plan({'path':str(tool),'sha256':hashlib.sha256(body).hexdigest()},'arm64',root,runner=runner)
   self.assertEqual(result,expected);self.assertEqual(len(seen),1)
   with self.assertRaises(ValueError):module.original_sdk_plan({'path':str(tool),'sha256':'0'*64},'arm64',root,runner=runner)
   self.assertEqual(len(seen),1)

 def test_publication_is_exact_own_subject_and_keeps_common_lease_through_readback(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);home=self.home(root);values=delivery_fixtures.DeliveryTests().fixture(root)
   doc=offline_delivery.document(*values);value=json.loads(doc);cnb=Path(values[1]['path']).read_bytes();pub=Path(values[0]['path']).read_bytes()
   work=module.owned_root(value['platform_tag'],home,create=True);source=work/(value['platform_tag']+'-offline-set.json');source.write_bytes(doc)
   binding={'document_sha256':hashlib.sha256(doc).hexdigest(),'cnb_manifest_sha256':values[1]['sha256'],'platform_provenance_sha256':values[0]['sha256'],'snapshot':value['snapshot'],'platform_tag':value['platform_tag']}
   envelope={'binding':binding,'subject':{'kind':'offline_set'},'source_path':str(source),'source_sha256':binding['document_sha256'],'source_size':len(doc)}
   calls=[]
   def uploader(*args,**kwargs):
    with module.pack_lease(home):self.assertIn(str(home/'cnb-transfer'),module._HELD)
    calls.append(1);return {'ok':True,'sha256':envelope['source_sha256'],'size':len(doc),'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
   with patch.object(module.offline_storage,'upload',side_effect=uploader):result=module.publish(envelope,doc,cnb,pub,work,verified_memfd_client_sha256='1'*64,home=home)
   self.assertTrue(result['ok']);self.assertEqual(calls,[1])
   wrong={**envelope,'source_path':str(root/'outside')}
   with patch.object(module.offline_storage,'upload')as access,self.assertRaises(ValueError):module.publish(wrong,doc,cnb,pub,work,verified_memfd_client_sha256='1'*64,home=home)
   access.assert_not_called()

 def test_false_cleanup_never_unlinks_even_a_matching_own_asset(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temporary:
   root=Path(temporary);home=self.home(root);own=module.owned_root('dev-cnb-6d76cd1fd77dcac7-123.1',home,create=True);file=own/'own.tar.zst';file.write_bytes(b'public verified own artifact');sha=offline_set.sha(file)
   result={'sha256':sha,'size':file.stat().st_size,'authenticated_whole_object_verified':True,'public_whole_object_verified':False}
   with self.assertRaises(ValueError):module.cleanup_uploaded(file,own,sha,file.stat().st_size,result,home=home)
   self.assertTrue(file.exists());result['public_whole_object_verified']=True
   module.cleanup_uploaded(file,own,sha,file.stat().st_size,result,home=home);self.assertFalse(file.exists())
   outside=root.parent/(root.name+'-outside');outside.write_bytes(b'public fixture')
   try:
    with self.assertRaises(ValueError):module.cleanup_uploaded(outside,own,offline_set.sha(outside),outside.stat().st_size,result,home=home)
    self.assertTrue(outside.exists())
   finally:outside.unlink()

if __name__=='__main__':unittest.main()

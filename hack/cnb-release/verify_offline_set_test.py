import base64,contextlib,gzip,hashlib,io,json,os,subprocess,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import verify_offline_set as module
import offline_set,offline_delivery
import offline_delivery_test as delivery_fixtures


class Response(io.BytesIO):
 status=200
 def __init__(self,data,url):super().__init__(data);self.url=url
 def geturl(self):return self.url


class NativeConsumerTests(unittest.TestCase):
 def test_bounded_public_download_rejects_bad_hash_oversize_and_error_without_complete_file(self):
  for mode in('hash','size','error'):
   with self.subTest(mode=mode),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
    root=Path(temp);body=b'public metadata fixture';url='https://buildpack.rainbond.com/fixed.json'
    def opener(request,timeout):
     if mode=='error':raise OSError('public failure canary')
     return Response(body,url)
    with self.assertRaises(ValueError):module.download(url,'0'*64,root/'file',1 if mode=='size' else 1024,opener=opener)
    self.assertFalse((root/'file').exists())

 def test_pending_inputs_never_download_or_run(self):
  seen=[]
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   with self.assertRaises(ValueError):module.run(dict.fromkeys(('document_url','document_sha256','cnb_manifest_url','cnb_manifest_sha256','published_payload','published_sha256')),'amd64',Path(temp)/'work',opener=lambda *a,**k:seen.append(1))
   self.assertEqual(seen,[])

 def test_public_transport_and_native_command_order_use_no_credentials(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   root=Path(temp);values=delivery_fixtures.DeliveryTests().fixture(root)
   raw=offline_delivery.document(*values);doc=json.loads(raw);urls={}
   doc_url=offline_delivery.PUBLIC+'/'+hashlib.sha256(raw).hexdigest()+'/'+doc['platform_tag']+'-offline-set.json'
   cnb_raw=Path(values[1]['path']).read_bytes();cnb_url='https://buildpack.rainbond.com/cnb/releases/6d76cd1fd77dcac7/manifests/'+values[1]['sha256']+'/cnb-release.json'
   urls[doc_url]=raw;urls[cnb_url]=cnb_raw
   record=doc['artifacts']['bootstraps']['amd64'];proof=json.loads(Path(values[3]['amd64']['path']).read_bytes())
   urls[offline_delivery.asset_url(record)]=(root/'amd64/work'/proof['bootstrap']['name']).read_bytes()
   pub_raw=Path(values[0]['path']).read_bytes()
   inputs={'document_url':doc_url,'document_sha256':hashlib.sha256(raw).hexdigest(),'cnb_manifest_url':cnb_url,'cnb_manifest_sha256':values[1]['sha256'],
           'published_payload':base64.b64encode(gzip.compress(pub_raw,mtime=0)).decode(),'published_sha256':values[0]['sha256']}
   calls=[]
   def opener(request,timeout):return Response(urls[request.full_url],request.full_url)
   def runner(argv,**kwargs):
    calls.append(argv);self.assertEqual(set(kwargs['env']),{'PATH','LANG','LC_ALL','HOME'})
    return subprocess.CompletedProcess(argv,0,b'unit command fixture',b'')
   # The fake runner checks wiring only; it makes no native integration claim.
   with patch.object(module.platform,'system',return_value='Linux'),patch.object(module.platform,'machine',return_value='x86_64'),patch.object(module.shutil,'disk_usage',return_value=__import__('types').SimpleNamespace(free=32*1024**3)):
    receipt=module.run(inputs,'amd64',root/'consumer',opener=opener,runner=runner)
   self.assertEqual(calls[0][0],'sh');self.assertTrue(calls[1][0].endswith('/render-check'))
   self.assertTrue(receipt['actual_helm_render']);self.assertFalse(receipt['platform_deployed'])

 def test_real_main_never_prints_raw_exception_or_canary(self):
  with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as temp:
   root=Path(temp);file=root/'inputs.json';file.write_text('{}');out=io.StringIO();error=io.StringIO()
   with patch.object(module,'run',side_effect=ValueError('SENSITIVE_CANARY')),patch('sys.argv',['verify','--inputs',str(file),'--architecture','amd64','--work-dir',str(root/'work')]),contextlib.redirect_stdout(out),contextlib.redirect_stderr(error):code=module.main()
   self.assertEqual(code,2);self.assertNotIn('SENSITIVE_CANARY',out.getvalue()+error.getvalue());self.assertEqual(error.getvalue(),'')

if __name__=='__main__':unittest.main()

import hashlib,io,json,tempfile,unittest
from pathlib import Path
from urllib.error import HTTPError
import sdk_sources as module

class Response(io.BytesIO):
 status=200
 def __init__(self,body,url):super().__init__(body);self.url=url;self.headers={'Content-Length':str(len(body))}
 def geturl(self):return self.url

class SDKSourceTests(unittest.TestCase):
 def test_existing_explicit_cloud_objects_are_hashed_in_ram_without_upload_or_sdk_archive(self):
  body=b'public existing cloud SDK fixture';sha=hashlib.sha256(body).hexdigest();url='https://pkg.rainbond.com/rke2/fixture.tar.gz'
  plan=[{'Name':'fixture.tar.gz','URLs':[url],'Required':True,'SHA256':sha}];calls=[]
  def opener(request,timeout):calls.append(request.full_url);return Response(body,request.full_url)
  result=module.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=opener)
  self.assertTrue(result['complete']);self.assertEqual(result['proof']['assets'][0]['sha256'],sha)
  self.assertEqual(result['proof']['assets'][0]['url'],url);self.assertEqual(calls,[url]);self.assertFalse(result['sdk_archives_rebuilt'])
 def test_only_explicit_404_becomes_missing_other_errors_or_bad_hash_fail_closed(self):
  url='https://pkg.rainbond.com/rke2/fixture.tar.gz';plan=[{'Name':'fixture.tar.gz','URLs':[url],'Required':True,'SHA256':'1'*64}]
  for code in(404,403,500):
   with self.subTest(code=code):
    def opener(request,timeout):raise HTTPError(request.full_url,code,'public fixture',{},None)
    if code==404:
     result=module.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=opener);self.assertFalse(result['complete']);self.assertEqual(len(result['missing']),1);self.assertNotIn('proof',result)
    else:
     with self.assertRaises(ValueError):module.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=opener)
  with self.assertRaises(ValueError):module.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=lambda request,timeout:Response(b'bad bytes',url))
 def test_external_source_is_left_for_official_gha_without_server_request_or_path_guess(self):
  plan=[{'Name':'fixture.tar.gz','URLs':['https://github.com/vendor/repo/releases/download/v1/fixture.tar.gz'],'Required':True,'SHA256':'1'*64}];calls=[]
  result=module.resolve(plan,'arm64','1'*40,'2'*64,'3'*64,'4'*64,opener=lambda *a,**kw:calls.append(a))
  self.assertEqual(calls,[]);self.assertFalse(result['complete']);self.assertEqual(result['missing'][0]['URLs'],plan[0]['URLs'])

if __name__=='__main__':unittest.main()

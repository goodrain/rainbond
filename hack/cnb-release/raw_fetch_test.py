import hashlib,io,json,tempfile,unittest
from pathlib import Path
from urllib.error import HTTPError

import raw_fetch
import server_resources
from inventory_test import artifact,manifest


class Response(io.BytesIO):
    status=200
    def __init__(self,body):super().__init__(body);self.headers={'Content-Length':str(len(body))}


class MissingOnlyFetchTests(unittest.TestCase):
    def setup_plan(self,root,exists):
        body=b'public SDK data';value=manifest(artifact('sdk/v1.tgz',body));value.update(release='v0.0.1-release',snapshot='1'*16,dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        raw=json.dumps(value).encode();path=root/'manifest';path.write_bytes(raw)
        def current(request,timeout):
            if not exists:raise HTTPError(request.full_url,404,'missing',{},None)
            return Response(body)
        plan=server_resources.plan(raw,'amd64',opener=current);plan_path=root/'plan';plan_path.write_bytes(json.dumps(plan).encode())
        return body,value,path,plan_path,plan
    def test_verified_reuse_triggers_zero_external_downloads(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();body,value,path,plan_path,plan=self.setup_plan(root,True)
            def never(*args,**kwargs):raise AssertionError('reused SDK must never be fetched from upstream')
            result=raw_fetch.fetch_server_missing(path,hashlib.sha256(path.read_bytes()).hexdigest(),plan_path,hashlib.sha256(plan_path.read_bytes()).hexdigest(),'amd64',[],root/'work',downloader=never)
            self.assertEqual(result['resources'],[]);self.assertEqual(result['transfer_manifest']['files'],[])
    def test_only_missing_uses_origin_and_checksum_failure_never_produces_complete_handoff(self):
        for corrupt in(False,True):
            with self.subTest(corrupt=corrupt),tempfile.TemporaryDirectory()as temporary:
                root=Path(temporary).resolve();body,value,path,plan_path,plan=self.setup_plan(root,False);calls=[]
                def origin(request,timeout):calls.append(request.full_url);return Response(b'wrong'if corrupt else body)
                args=(path,hashlib.sha256(path.read_bytes()).hexdigest(),plan_path,hashlib.sha256(plan_path.read_bytes()).hexdigest(),'amd64',[],root/'work')
                if corrupt:
                    with self.assertRaises(ValueError):raw_fetch.fetch_server_missing(*args,opener=origin,reserve_bytes=0)
                    self.assertFalse((root/'work/transfer-manifest.json').exists())
                else:
                    result=raw_fetch.fetch_server_missing(*args,opener=origin,reserve_bytes=0);self.assertTrue(result['complete']);self.assertEqual(len(result['transfer_manifest']['files']),1)
                self.assertEqual(calls,[value['artifacts'][0]['uri']])
    def test_extra_resource_or_wrong_manifest_cannot_enter_fetch_plan(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();body,value,path,plan_path,plan=self.setup_plan(root,False);plan['manifest_sha256']='0'*64;plan_path.write_bytes(json.dumps(plan).encode())
            with self.assertRaises(ValueError):raw_fetch.fetch_server_missing(path,hashlib.sha256(path.read_bytes()).hexdigest(),plan_path,hashlib.sha256(plan_path.read_bytes()).hexdigest(),'amd64',[],root/'work',reserve_bytes=0)
            self.assertFalse((root/'work').exists())

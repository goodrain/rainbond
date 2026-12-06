import hashlib,io,json,tempfile,threading,unittest,zipfile
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError,URLError
from urllib.request import urlopen
import offline_inputs as m


class InputTests(unittest.TestCase):
    def test_transport_errors_do_not_echo_private_responses_or_signed_url_diagnostics(self):
        for failure in (URLError('private-diagnostic-fixture'),HTTPError('https://api.github.com/private',403,'private-diagnostic-fixture',{},io.BytesIO(b'private-diagnostic-fixture'))):
            with self.subTest(error=type(failure).__name__),tempfile.TemporaryDirectory()as d,patch.object(m,'build_opener',return_value=SimpleNamespace(open=lambda *a,**k:(_ for _ in ()).throw(failure))):
                reader=m.Resolver(d,self.trusted_environment())
                for operation in (lambda:reader.api('/repos/approved/private-roi/commits/main'),lambda:reader.public('https://fixture.blob.core.windows.net/object',100)):
                    with self.assertRaises(ValueError)as rejected:operation()
                    self.assertNotIn('private-diagnostic-fixture',str(rejected.exception))
    def trusted_environment(self):
        return {'GITHUB_REPOSITORY':'goodrain/rainbond','ROI_REPO':'approved/private-roi','E2E_REPO':'approved/private-e2e',
                'GH_TOKEN':'dispatch-fixture','GITHUB_TOKEN':'current-fixture','CROSS_REPO_RELEASE_TOKEN':'cross-fixture'}

    def test_api_uses_current_token_for_current_and_public_repos_cross_only_for_configured_private_repos(self):
        seen=[]
        def open_request(request,**kwargs):
            seen.append(request.get_header('Authorization'));return io.BytesIO(b'{}')
        with tempfile.TemporaryDirectory()as d,patch.object(m,'build_opener',return_value=SimpleNamespace(open=open_request)):
            resolver=m.Resolver(d,self.trusted_environment())
            for repo in ('goodrain/rainbond','approved/private-roi','approved/private-e2e','facebook/zstd'):
                resolver.api('/repos/'+repo+'/commits/main')
        self.assertEqual(seen,['Bearer current-fixture','Bearer cross-fixture','Bearer cross-fixture','Bearer current-fixture'])

    def test_unapproved_repository_and_missing_cross_token_block_before_network_without_echoing_credentials(self):
        with tempfile.TemporaryDirectory()as d,patch.object(m,'build_opener')as network:
            env=self.trusted_environment();resolver=m.Resolver(d,env)
            for path in ('/repos/unapproved/private/actions/artifacts/1','/repos/approved/private-roi%2Fevil/commits/main'):
                with self.assertRaisesRegex(ValueError,'repository is not approved'):resolver.api(path)
            env.pop('CROSS_REPO_RELEASE_TOKEN')
            with self.assertRaisesRegex(ValueError,'cross-repository credential unavailable'):resolver.api('/repos/approved/private-roi/commits/main')
            network.assert_not_called()

    def test_private_artifact_redirect_is_read_without_authorization_on_storage_request(self):
        with tempfile.TemporaryDirectory()as d:
            raw,body,ref,_,api=self.fixture(d);ref['repository']='approved/private-roi';seen=[]
            def open_request(request,**kwargs):
                seen.append((request.full_url,request.get_header('Authorization')))
                if request.full_url.startswith('https://api.github.com'):
                    path=request.full_url.removeprefix('https://api.github.com');value=api(path)
                    if path.endswith('/zip'):raise HTTPError(request.full_url,302,'redirect',{'Location':value['redirect']},io.BytesIO())
                    return io.BytesIO(json.dumps(value).encode())
                response=io.BytesIO(body);response.status=200;response.headers={};return response
            with patch.object(m,'build_opener',return_value=SimpleNamespace(open=open_request))as factory:
                self.assertEqual(m.Resolver(d,self.trusted_environment()).read(ref),raw)
            self.assertEqual([value for _,value in seen],['Bearer cross-fixture']*3+[None])
            self.assertTrue(all(any(isinstance(arg,m.NoRedirect)for arg in call.args)for call in factory.call_args_list))

    def test_api_rejects_unexpected_redirect_instead_of_forwarding_credentials(self):
        with tempfile.TemporaryDirectory()as d:
            def redirect(request,**kwargs):raise HTTPError(request.full_url,302,'redirect',{'Location':'https://unapproved.invalid/target'},io.BytesIO())
            with patch.object(m,'build_opener',return_value=SimpleNamespace(open=redirect)):
                resolver=m.Resolver(d,self.trusted_environment())
                for path in ('/repos/approved/private-roi/commits/main','/repos/approved/private-roi/actions/artifacts/1/zip'):
                    with self.assertRaises(ValueError):resolver.api(path)

    def fixture(self,root):
        raw=b'{"unchanged":"metadata bytes"}\n';b=io.BytesIO()
        with zipfile.ZipFile(b,'w')as z:z.writestr('inputs/producer.json',raw)
        body=b.getvalue();calls=[]
        ref={'kind':'github_artifact','repository':'goodrain/rainbond','run_id':10,'attempt':2,'artifact_id':20,
             'name':'original-producer','file':'inputs/producer.json','sha256':hashlib.sha256(raw).hexdigest(),'size':len(raw)}
        def api(path):
            calls.append(path)
            if path.endswith('/zip'):return {'redirect':'https://fixture.blob.core.windows.net/signed?opaque=test'}
            if '/attempts/'in path:return {'id':10,'run_attempt':2,'head_sha':'a'*40}
            return {'id':20,'name':'original-producer','expired':False,'workflow_run':{'id':10,'head_sha':'a'*40},'size_in_bytes':len(body),'digest':'sha256:'+hashlib.sha256(body).hexdigest()}
        return raw,body,ref,calls,api
    def test_actual_artifact_id_attempt_zip_digest_and_original_file_bytes(self):
        with tempfile.TemporaryDirectory()as d:
            raw,body,ref,calls,api=self.fixture(d);r=m.Resolver(d,{},api=api,public=lambda url,limit:body)
            self.assertEqual(r.read(ref),raw);self.assertEqual(r.read(ref),raw)
            self.assertEqual(len(calls),3)
            changed=dict(ref,attempt=1)
            with self.assertRaises(ValueError):r.read(changed)
    def test_wrong_artifact_or_raw_digest_fails_closed(self):
        for field,value in(('artifact_id',21),('run_id',11),('sha256','0'*64)):
            with self.subTest(field=field),tempfile.TemporaryDirectory()as d:
                raw,body,ref,calls,api=self.fixture(d);ref[field]=value
                with self.assertRaises(ValueError):m.Resolver(d,{},api=api,public=lambda url,limit:body).read(ref)
    def test_real_http_injected_transport_reads_only_bounded_bytes_without_authorization(self):
        seen=[];raw=b'{"small":"fixture"}'
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers));self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            def public(url,limit):
                with urlopen('http://127.0.0.1:'+str(server.server_port)+'/fixture',timeout=5)as response:return response.read(limit+1)
            with tempfile.TemporaryDirectory()as d:
                ref={'kind':'https','url':'https://buildpack.rainbond.com/metadata.json','size':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
                self.assertEqual(m.Resolver(d,{},public=public).read(ref),raw)
                changed=dict(ref,size=2,sha256='1'*64)
                with self.assertRaises(ValueError):m.Resolver(d,{},public=public).read(changed)
            self.assertTrue(seen);self.assertTrue(all('Authorization'not in h for h in seen))
        finally:server.shutdown();server.server_close();thread.join(timeout=5)


if __name__=='__main__':unittest.main()

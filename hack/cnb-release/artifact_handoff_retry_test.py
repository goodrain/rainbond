"""ZIP readiness retries use injected HTTP responses, never external credentials."""
import contextlib
import copy
import io
import json
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

import artifact_handoff as h
import artifact_receive as r


class ArtifactZipRetryTests(unittest.TestCase):
    def setUp(self):
        context={'release':'v0.0.1-release','snapshot':'a'*16,'run_id':'12345','attempt':1,'source':'b'*40}
        self.batch={'schema_version':1,'context':context,'manifest_sha256':'c'*64,'transfer_plan_sha256':'d'*64,
                    'provenance_sha256':'e'*64,'index':0,'files':[{'path':'original.bin','sha256':'f'*64,'size':16}]}
        self.batch['batch_sha256']=r.sha(self.batch)
        self.env={'GH_TOKEN':'$EXISTING_GITHUB_TOKEN','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'12345',
                  'GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'b'*40}
        self.uploaded={'id':7,'digest':'a'*64}
        self.meta={'id':7,'name':h.artifact_name(self.batch),'expired':False,'digest':'sha256:'+'a'*64,
                   'workflow_run':{'id':12345,'head_sha':'b'*40},'size_in_bytes':256}
        self.url='https://fixture.blob.core.windows.net/payload?sig=$SIGNED_URL_SIGNATURE'
        self.metadata_requests=[];self.zip_requests=[];self.errors=[]

    def error(self,request,status,headers=None):
        response=urllib.error.HTTPError(request.full_url,status,'fixture',headers or {},io.BytesIO())
        self.errors.append(response)
        return response

    def invoke(self,statuses,metadata=None,after_zip=None,url=None):
        sequence=iter(statuses)
        def read(request,**kwargs):
            self.metadata_requests.append(request)
            value=metadata(len(self.metadata_requests))if metadata else self.meta
            if isinstance(value,int):raise self.error(request,value)
            return io.BytesIO(json.dumps(value).encode())
        def redirect(request,**kwargs):
            self.zip_requests.append(request)
            if after_zip:after_zip(len(self.zip_requests))
            status=next(sequence)
            raise self.error(request,status,{'Location':url or self.url})
        return h.artifact(self.batch,self.uploaded,self.env,'e'*64,opener=read,redirect=redirect)

    def test_intermittent_zip404_rereads_metadata_and_issues_fresh_timestamp(self):
        output=io.StringIO()
        with patch.object(h.time,'sleep')as pause,patch.object(h.time,'time',side_effect=[1000,1001,1003])as clock, \
             contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):
            value=self.invoke([404,404,302])
        self.assertEqual(len(self.metadata_requests),3);self.assertEqual(len(self.zip_requests),3)
        self.assertEqual([call.args[0]for call in pause.call_args_list],[1,2])
        self.assertEqual(clock.call_count,3);self.assertEqual(value['url_issued_at_epoch_ms'],1003000)
        self.assertEqual(value['url'],self.url);self.assertEqual(output.getvalue(),'')
        self.assertNotIn(self.env['GH_TOKEN'],json.dumps(value))
        self.assertTrue(all(error.fp.closed for error in self.errors))

    def test_four_zip404_attempts_stop_after_backoff_one_two_four(self):
        with patch.object(h.time,'sleep')as pause,patch.object(h.time,'time',side_effect=[1000,1001,1003,1007])as clock:
            with self.assertRaises(r.Failure)as caught:self.invoke([404]*4)
        self.assertEqual(caught.exception.phase,'artifact_identity')
        self.assertEqual((len(self.metadata_requests),len(self.zip_requests),clock.call_count),(4,4,4))
        self.assertEqual([call.args[0]for call in pause.call_args_list],[1,2,4])
        self.assertNotIn(self.url,str(caught.exception));self.assertTrue(all(error.fp.closed for error in self.errors))

    def test_metadata_http_failures_and_non404_zip_failures_never_retry(self):
        for location in ['metadata','zip']:
            for status in [401,403,500]:
                with self.subTest(location=location,status=status):
                    self.setUp()
                    with patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):
                        self.invoke([status],metadata=(lambda attempt:status)if location=='metadata'else None)
                    pause.assert_not_called();self.assertEqual(len(self.metadata_requests),1)
                    self.assertEqual(len(self.zip_requests),0 if location=='metadata'else 1)

    def test_metadata404_rechecks_until_valid_metadata_before_zip(self):
        with patch.object(h.time,'sleep')as pause,patch.object(h.time,'time',return_value=1003)as clock:
            value=self.invoke([302],metadata=lambda attempt:404 if attempt<3 else self.meta)
        self.assertEqual((len(self.metadata_requests),len(self.zip_requests)),(3,1))
        self.assertEqual([call.args[0]for call in pause.call_args_list],[1,2])
        self.assertEqual(clock.call_count,1);self.assertEqual(value['url_issued_at_epoch_ms'],1003000)
        self.assertTrue(all(error.fp.closed for error in self.errors))

    def test_permanent_metadata404_stops_after_four_attempts_without_zip(self):
        with patch.object(h.time,'sleep')as pause,patch.object(h.time,'time')as clock,self.assertRaises(r.Failure)as caught:
            self.invoke([302],metadata=lambda attempt:404)
        self.assertEqual(caught.exception.phase,'artifact_identity')
        self.assertEqual((len(self.metadata_requests),len(self.zip_requests)),(4,0))
        self.assertEqual([call.args[0]for call in pause.call_args_list],[1,2,4]);clock.assert_not_called()
        self.assertTrue(all(error.fp.closed for error in self.errors))

    def test_metadata_and_zip404_share_one_four_attempt_budget(self):
        for last in [302,404]:
            with self.subTest(last=last):
                self.setUp()
                with patch.object(h.time,'sleep')as pause,patch.object(h.time,'time',side_effect=[1001,1007])as clock:
                    if last==302:value=self.invoke([404,last],metadata=lambda attempt:404 if attempt in[1,3]else self.meta)
                    else:
                        with self.assertRaises(r.Failure):self.invoke([404,last],metadata=lambda attempt:404 if attempt in[1,3]else self.meta)
                self.assertEqual((len(self.metadata_requests),len(self.zip_requests),clock.call_count),(4,2,2))
                self.assertEqual([call.args[0]for call in pause.call_args_list],[1,2,4])
                if last==302:self.assertEqual(value['url_issued_at_epoch_ms'],1007000)

    def test_every_metadata_binding_is_rechecked_after_a_zip404(self):
        for field in ['id','name','digest','run','source','size','oversize','expired']:
            with self.subTest(field=field):
                self.setUp();bad=copy.deepcopy(self.meta)
                if field=='id':bad['id']=8
                elif field=='name':bad['name']='other-artifact'
                elif field=='digest':bad['digest']='sha256:'+'b'*64
                elif field=='run':bad['workflow_run']['id']=12346
                elif field=='source':bad['workflow_run']['head_sha']='c'*40
                elif field=='size':bad['size_in_bytes']=0
                elif field=='oversize':bad['size_in_bytes']=r.MAX_ZIP+1
                else:bad['expired']=True
                for prefix in ['none','zip404','metadata404']:
                    self.metadata_requests=[];self.zip_requests=[]
                    def metadata(attempt):
                        if prefix!='none'and attempt==1:return 404 if prefix=='metadata404'else self.meta
                        return bad
                    with self.subTest(prefix=prefix),patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):
                        self.invoke([404,302],metadata=metadata)
                    self.assertEqual(len(self.metadata_requests),1 if prefix=='none'else 2)
                    self.assertEqual(len(self.zip_requests),1 if prefix=='zip404'else 0)
                    self.assertEqual([call.args[0]for call in pause.call_args_list],[]if prefix=='none'else[1])

    def test_context_recheck_after_metadata404_precedes_next_api_request(self):
        def metadata(attempt):self.env['GITHUB_SHA']='c'*40;return 404
        with patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):self.invoke([302],metadata=metadata)
        self.assertEqual((len(self.metadata_requests),len(self.zip_requests)),(1,0));pause.assert_called_once_with(1)

    def test_local_context_is_rechecked_before_next_authenticated_request(self):
        for key in ['GITHUB_REPOSITORY','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','GITHUB_SHA']:
            with self.subTest(key=key):
                self.setUp()
                with patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):
                    self.invoke([404,302],after_zip=lambda attempt:self.env.update({key:'mismatched'}))
                self.assertEqual((len(self.metadata_requests),len(self.zip_requests)),(1,1))
                pause.assert_called_once_with(1)

    def test_expired_or_wrong_source_metadata_rejected_before_zip_request(self):
        for field in ['expired','source']:
            with self.subTest(field=field):
                self.setUp();bad=copy.deepcopy(self.meta)
                if field=='expired':bad['expired']=True
                else:bad['workflow_run']['head_sha']='c'*40
                with patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):
                    self.invoke([404],metadata=lambda attempt:bad)
                pause.assert_not_called();self.assertEqual(len(self.zip_requests),0)

    def test_noncompliant_redirect_url_is_not_retried_or_disclosed(self):
        for url in ['http://fixture.blob.core.windows.net/x?sig=$SIGNED_URL_SIGNATURE',
                    'https://wrong.example/x?sig=$SIGNED_URL_SIGNATURE',
                    'https://fixture.blob.core.windows.net/x',
                    'https://fixture.blob.core.windows.net/x?sig=$SIGNED_URL_SIGNATURE#fragment']:
            with self.subTest(url=url):
                self.setUp();output=io.StringIO()
                with patch.object(h.time,'sleep')as pause,contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):
                    with self.assertRaises(r.Failure)as caught:self.invoke([302],url=url)
                pause.assert_not_called();self.assertEqual(len(self.zip_requests),1)
                self.assertNotIn(url,str(caught.exception));self.assertEqual(output.getvalue(),'')

    def test_direct_nonredirect_response_is_closed_without_retry(self):
        response=io.BytesIO(b'unexpected direct body')
        def read(request,**kwargs):return io.BytesIO(json.dumps(self.meta).encode())
        with patch.object(h.time,'sleep')as pause,self.assertRaises(r.Failure):
            h.artifact(self.batch,self.uploaded,self.env,'e'*64,opener=read,redirect=lambda *args,**kwargs:response)
        pause.assert_not_called();self.assertTrue(response.closed)

    def test_default_openers_keep_noredirect_and_storage_proxy_isolation(self):
        def read(request,**kwargs):
            self.metadata_requests.append(request);return io.BytesIO(json.dumps(self.meta).encode())
        statuses=iter([404,302])
        def redirect(request,**kwargs):
            self.zip_requests.append(request);raise self.error(request,next(statuses),{'Location':self.url})
        with patch.object(h.urllib.request,'build_opener',side_effect=[SimpleNamespace(open=read),SimpleNamespace(open=redirect)])as build, \
             patch.object(h.time,'sleep'):
            h.artifact(self.batch,self.uploaded,self.env,'e'*64)
        self.assertEqual(build.call_count,2)
        self.assertIsInstance(build.call_args_list[0].args[0],r.NoRedirect)
        self.assertEqual(build.call_args_list[1].args[0].proxies,{})
        self.assertIsInstance(build.call_args_list[1].args[1],r.NoRedirect)
        for request in self.metadata_requests+self.zip_requests:
            self.assertTrue(request.full_url.startswith('https://api.github.com/repos/goodrain/rainbond/actions/artifacts/7'))
            self.assertEqual(request.get_header('Authorization'),'Bearer '+self.env['GH_TOKEN'])


if __name__=='__main__':unittest.main()

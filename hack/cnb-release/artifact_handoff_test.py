"""Local socket integration and adversarial contracts; no external credentials."""
import contextlib
import copy
import fcntl
import gzip
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest.mock import patch

import artifact_handoff as h
import artifact_receive as r
import namespace
import server_archive

HERE = Path(__file__).resolve().parent

class ArtifactHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.context = dict(release='v0.0.1-release', snapshot='a'*16, run_id='12345', attempt=1, source='b'*40)
        self.home = self.root/'home'; self.home.mkdir(mode=0o700)
        self.shared, self.cache, _ = namespace.paths(self.context, self.home)
        self.data = self.root/'data'; self.data.mkdir()
        self.bodies = [bytes([i])*100000 for i in range(7)]
        rows = []
        for i, body in enumerate(self.bodies):
            name = 'original-%s.bin'%i; (self.data/name).write_bytes(body)
            rows.append(dict(path=name, sha256=hashlib.sha256(body).hexdigest(), size=len(body)))
        self.rows = rows
        self.plan = self.root/'plan.json'; self.plan.write_bytes(namespace.canonical(dict(schema_version=1, files=rows))+b'\n')
        self.plan_sha = namespace.sha(self.plan)
        self.batches = h.plan_batches(self.plan, self.plan_sha, self.data, self.context, 'c'*64, 'd'*64)
        self.batch = self.batches[0]
        self.url = 'https://fixture.blob.core.windows.net/payload?sig=PUBLIC-URL-CANARY'
        self.reservation = 'e'*64

    @contextlib.contextmanager
    def lease(self):
        with server_archive.pack_lock(self.shared, timeout_seconds=0):
            marker = dict(schema_version=1, reservation_id=self.reservation, owner_pid=os.getpid(), context=self.context,
                          manifest_sha256='c'*64, files={x['sha256']:x['size'] for x in self.rows},
                          incoming_bytes=sum(map(len,self.bodies)), reserve_bytes=1024**3)
            namespace.reserve_marker(self.shared, marker)
            yield marker

    def archive(self, mutation=None):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED) as z:
            for i,row in enumerate(self.rows):
                body = b'x'*row['size'] if mutation=='blob' and i==0 else self.bodies[i]
                name = '../escape' if mutation=='path' and i==0 else row['sha256']
                if mutation=='extra' and i==0: z.writestr('extra', b'x')
                z.writestr(name, body)
        return stream.getvalue()

    def value(self, raw):
        return dict(schema_version=2, batch=self.batch, reservation_id=self.reservation,url_issued_at_epoch_ms=round(time.time()*1000),
                    url=self.url, zip_bytes=len(raw), zip_sha256=hashlib.sha256(raw).hexdigest())

    @contextlib.contextmanager
    def server(self, raw, mode='ok'):
        state = dict(requests=0, active=0, peak=0, ranges=[]); lock=threading.Lock()
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(inner):
                with lock:
                    state['requests']+=1; number=state['requests'];state['active']+=1
                    state['peak']=max(state['peak'],state['active'])
                    state['ranges'].append(inner.headers.get('Range'))
                try:
                    first,last=map(int,inner.headers['Range'][6:].split('-'))
                    if mode=='retry' and number==1:
                        inner.send_response(503);inner.end_headers();return
                    body=raw[first:last+1]
                    if mode=='oversend':body+=b'x'
                    if mode=='short':body=body[:-1]
                    time.sleep(.015)
                    inner.send_response(200 if mode=='ignored' else 206)
                    inner.send_header('Content-Range','bytes %s-%s/%s'%(first+(mode=='range'),last,len(raw)))
                    inner.send_header('Content-Length',last-first+1+(mode=='length'))
                    inner.send_header('Content-Encoding','gzip' if mode=='encoding' else 'identity')
                    inner.end_headers();inner.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass
                finally:
                    with lock: state['active']-=1
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def opener(request,**kwargs):
            # Only the injected local test adapter rewrites HTTPS. Production has no HTTP bypass.
            local=urllib.request.Request('http://127.0.0.1:%s/blob'%server.server_port,headers=dict(request.header_items()))
            return urllib.request.urlopen(local,**kwargs)
        try:yield opener,state
        finally:server.shutdown();server.server_close();thread.join()

    def test_real_socket_ranges_concurrent_retry_zip_and_every_original(self):
        raw=self.archive()
        with self.lease(),self.server(raw,'retry') as (opener,state):
            result=r.receive(self.value(raw),self.cache,opener=opener,width=65536,workers=3)
        self.assertTrue(result['verified']);self.assertTrue(result['zip_verified'])
        self.assertEqual(len(result['files']),7);self.assertGreater(state['peak'],1);self.assertLessEqual(state['peak'],3)
        self.assertGreater(result['range_attempts'],result['parallel_ranges'])
        for row,body in zip(self.rows,self.bodies):self.assertEqual((self.cache/'blobs/sha256'/row['sha256']).read_bytes(),body)
        self.assertNotIn('PUBLIC-URL-CANARY',json.dumps(result))

    def test_bad_responses_never_install(self):
        raw=self.archive()
        for mode in ('ignored','range','short','encoding','length'):
            with self.subTest(mode=mode),self.lease(),self.server(raw,mode) as (opener,_),self.assertRaises(ValueError):
                r.receive(self.value(raw),self.cache,opener=opener,width=65536,workers=2)
        self.assertFalse(list((self.cache/'blobs/sha256').iterdir()))

    def test_corrupt_zip_hash_rejected_before_install(self):
        raw=self.archive();value=self.value(raw);value['zip_sha256']='0'*64
        with self.lease(),self.server(raw) as (opener,_),self.assertRaises(ValueError):r.receive(value,self.cache,opener=opener)
        self.assertFalse(list((self.cache/'blobs/sha256').iterdir()))

    def test_blob_corruption_traversal_and_extra_members(self):
        for mutation in ('blob','path','extra'):
            raw=self.archive(mutation)
            with self.subTest(mutation=mutation),self.lease(),self.server(raw) as (opener,_),self.assertRaises(ValueError):r.receive(self.value(raw),self.cache,opener=opener)
        self.assertFalse((self.root/'escape').exists())

    def test_partial_prefix_and_complete_cache_reused(self):
        raw=self.archive()
        with self.lease():
            store=r.ssh_receiver.Store(self.cache,reservation=self.reservation)
            row=self.rows[0];store.begin(row['sha256'],row['size']);prefix=self.bodies[0][:65536]
            store.put(0,prefix,hashlib.sha256(prefix).hexdigest());store.close()
            with self.server(raw) as (opener,_):result=r.receive(self.value(raw),self.cache,opener=opener)
            self.assertEqual(result['files'][0]['resume_bytes'],len(prefix))
            with self.server(raw) as (opener,_):again=r.receive(self.value(raw),self.cache,opener=opener)
        self.assertEqual(sum(x['resume_bytes'] for x in again['files']),700000)
        self.assertFalse(list(self.cache.glob('artifact-pull-*')))

    def test_missing_or_wrong_context_or_expired_lease_fails_before_network(self):
        value=self.value(self.archive())
        with self.assertRaises(ValueError):r.receive(value,self.cache,opener=lambda *a,**k:self.fail('network'))
        with self.lease() as marker:
            marker['context']={**self.context,'attempt':2};namespace.reserve_marker(self.shared,marker)
            with self.assertRaises(ValueError):r.receive(value,self.cache,opener=lambda *a,**k:self.fail('network'))
        with self.assertRaises(ValueError):r.receive(value,self.cache,opener=lambda *a,**k:self.fail('network'))

    def test_disk_and_time_are_bounded(self):
        value=self.value(self.archive())
        with self.lease(),patch.object(r.shutil,'disk_usage',return_value=type('Disk',(),dict(free=0))()),self.assertRaises(ValueError):r.receive(value,self.cache)
        clock=iter([0,901,901,901,901])
        with self.lease(),self.assertRaises(ValueError):r.receive(value,self.cache,clock=lambda:next(clock,901),opener=lambda *a,**k:self.fail('deadline'))

    def test_plan_preserves_provenance_and_only_stages_exact_sources(self):
        (self.data/'unrelated').write_bytes(b'not included')
        with h.stage_batch(self.batch,self.data,self.root) as stage:
            self.assertEqual({p.name for p in stage.iterdir()},{x['sha256'] for x in self.rows})
        self.assertEqual(self.batch['transfer_plan_sha256'],self.plan_sha)
        self.assertEqual(self.batch['provenance_sha256'],'d'*64)
        self.assertEqual(self.batch['files'],self.rows)
        with self.assertRaises(ValueError):h.plan_batches(self.plan,'0'*64,self.data,self.context,'c'*64,'d'*64)

    def test_batches_and_empty_missing_set_and_bounds(self):
        batches=h.plan_batches(self.plan,self.plan_sha,self.data,self.context,'c'*64,'d'*64,max_batch_bytes=200000)
        self.assertEqual([len(x['files']) for x in batches],[2,2,2,1])
        empty=self.root/'empty';empty.write_bytes(namespace.canonical(dict(schema_version=1,files=[])))
        self.assertEqual(h.plan_batches(empty,namespace.sha(empty),self.data,self.context,'c'*64,'d'*64),[])
        with self.assertRaises(ValueError):h.plan_batches(self.plan,self.plan_sha,self.data,self.context,'c'*64,'d'*64,max_batch_bytes=99999)

    def test_untrusted_urls_and_tampered_batch_fail(self):
        value=self.value(self.archive())
        for url in ('http://fixture.blob.core.windows.net/x?q=x','https://evil.test/x?q=x','https://fixture.blob.core.windows.net.evil.test/x?q=x','https://u:p@fixture.blob.core.windows.net/x?q=x'):
            with self.subTest(url=url),self.assertRaises(ValueError):r.validate({**value,'url':url})
        changed=copy.deepcopy(value);changed['batch']['files'][0]['size']+=1
        with self.assertRaises(ValueError):r.validate(changed)

    def test_artifact_api_identity_and_token_stays_on_runner(self):
        raw=self.archive();env=dict(GH_TOKEN='PUBLIC-TOKEN-CANARY',GITHUB_REPOSITORY='goodrain/rainbond',GITHUB_RUN_ID=self.context['run_id'],GITHUB_RUN_ATTEMPT='1',GITHUB_SHA=self.context['source'])
        uploaded=dict(id=7,digest=hashlib.sha256(raw).hexdigest())
        meta=dict(id=7,name=h.artifact_name(self.batch),digest='sha256:'+uploaded['digest'],expired=False,size_in_bytes=len(raw),workflow_run=dict(id=int(self.context['run_id']),head_sha=self.context['source']))
        class Response(io.BytesIO):pass
        def redirect(request,**k):raise urllib.error.HTTPError(request.full_url,302,'Found',{'Location':self.url},None)
        value=h.artifact(self.batch,uploaded,env,self.reservation,opener=lambda *a,**k:Response(json.dumps(meta).encode()),redirect=redirect)
        self.assertNotIn('PUBLIC-TOKEN-CANARY',json.dumps(value))
        meta['workflow_run']['id']+=1
        with self.assertRaises(ValueError):h.artifact(self.batch,uploaded,env,self.reservation,opener=lambda *a,**k:Response(json.dumps(meta).encode()),redirect=redirect)

    def test_short_secret_proof_is_exact_and_file_has_original_bytes(self):
        result=dict(bytes=122115266,sha256='ab22'*16,verified=True)
        summary=self.root/'summary';receipt=self.root/'receipt.json'
        h.emit_receipt(receipt,result,summary)
        encoded=summary.read_text().split('```text\n')[1].split('\n```')[0]
        self.assertRegex(encoded,'^[A-P]+$');self.assertNotIn('22',encoded)
        decoded=gzip.decompress(bytes.fromhex(encoded.translate(str.maketrans('ABCDEFGHIJKLMNOP','0123456789abcdef'))))
        self.assertEqual(json.loads(decoded),result);self.assertEqual(receipt.read_bytes(),decoded)

    def test_443mb_and_max_zip_use_at_most_one_wave_and_sufficient_budget(self):
        for size in (122115266,443342067+128*1024,r.MAX_ZIP):
            width,ranges=r.range_layout(size)
            self.assertLessEqual(len(ranges),32)
            self.assertEqual(ranges[0][0],0);self.assertEqual(ranges[-1][1],size-1)
            self.assertEqual(sum(last-first+1 for first,last in ranges),size)
            self.assertTrue(all(a[1]+1==b[0] for a,b in zip(ranges,ranges[1:])))
        self.assertEqual(r.range_layout(122115266)[0],4*1024**2)
        measured_rate=122115266/402.094
        projection=443342067/measured_rate
        budget=r.download_timeout(443342067+128*1024)
        self.assertGreater(projection,900);self.assertGreater(budget,projection);self.assertLessEqual(budget,2400)

    def test_443342067_byte_sparse_public_fixture_is_a_legal_original(self):
        source=self.data/'large-original'
        with source.open('wb') as stream:stream.truncate(443342067)
        row=dict(path=source.name,sha256=namespace.sha(source),size=source.stat().st_size)
        plan=self.root/'large-plan';plan.write_bytes(namespace.canonical(dict(schema_version=1,files=[row])))
        batches=h.plan_batches(plan,namespace.sha(plan),self.data,self.context,'c'*64,'d'*64)
        self.assertEqual(batches[0]['files'],[row]);self.assertEqual(len(batches),1)

    def test_all_requests_start_before_expiry_while_streams_may_finish_later(self):
        raw=self.archive();value=self.value(raw);issued=value['url_issued_at_epoch_ms']/1000
        clock={'wall':issued+.1};barrier=threading.Barrier(3)
        with self.lease(),self.server(raw) as (opener,state):
            def accept(request,**kwargs):
                self.assertLess(clock['wall']-issued,45)
                response=opener(request,**kwargs)
                barrier.wait(timeout=5)
                clock['wall']=issued+61
                return response
            result=r.receive(value,self.cache,opener=accept,width=65536,workers=3,wall_clock=lambda:clock['wall'])
        self.assertTrue(result['verified']);self.assertEqual(state['requests'],3)
        self.assertLess(result['last_request_started_after_issue_ms'],45000)

    def test_expired_urls_never_launch_or_retry(self):
        raw=self.archive();value=self.value(raw);issued=value['url_issued_at_epoch_ms']/1000
        with self.lease(),self.assertRaises(r.Failure) as caught:
            r.receive(value,self.cache,workers=1,wall_clock=lambda:issued+46,opener=lambda *a,**k:self.fail('expired network'))
        self.assertEqual(caught.exception.phase,'url_window')
        now={'value':issued};calls=[]
        def unavailable(request,**kwargs):
            calls.append(request);now['value']=issued+61
            raise urllib.error.HTTPError(request.full_url,503,'test-only unavailable',{},None)
        with self.lease(),self.assertRaises(r.Failure) as caught:
            r.receive(value,self.cache,workers=1,wall_clock=lambda:now['value'],opener=unavailable)
        self.assertEqual(caught.exception.phase,'url_window');self.assertEqual(len(calls),1)

    def test_more_than_eight_batches_are_legal_and_capacity_failure_is_explicit(self):
        rows=[]
        for i in range(9):
            source=self.data/('small-'+str(i));source.write_bytes(bytes([i]))
            rows.append(dict(path=source.name,sha256=namespace.sha(source),size=1))
        plan=self.root/'nine-plan';plan.write_bytes(namespace.canonical(dict(schema_version=1,files=rows)))
        batches=h.plan_batches(plan,namespace.sha(plan),self.data,self.context,'c'*64,'d'*64,max_batch_bytes=1)
        self.assertEqual(len(batches),9);self.assertEqual(batches[-1]['index'],8)
        with patch.object(h,'plan_batches',return_value=batches),self.assertRaises(h.ArtifactCapacity) as caught:
            h.transfer(plan,namespace.sha(plan),self.data,{},context=self.context,manifest_sha256='c'*64,provenance_sha256='d'*64,
                reservation=self.reservation,budget={},source_root=HERE,pins={},upload=lambda *a:None,work_root=self.root,max_artifacts=8)
        self.assertEqual(caught.exception.record(),dict(stage='artifact_handoff_failed',phase='artifact_capacity',exit_code=2,required_batches=9,available_artifacts=8))

if __name__=='__main__':unittest.main()

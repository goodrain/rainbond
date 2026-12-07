"""Real loopback HTTP framing exercises production range planning/materialization."""
import contextlib,hashlib,http.server,io,json,tempfile,threading,time,unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request,build_opener,ProxyHandler,HTTPRedirectHandler
from unittest.mock import patch
import remote_storage,remote_storage_ranges as ranges,server_resources,server_driver
from inventory_test import artifact,manifest

DATA=bytes(range(251))*9000

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a,**k):return None

class HTTPFixture:
    def __init__(self,mode='valid'):
        self.mode=mode;self.requests=[];self.active=0;self.peak=0;self.lock=threading.Lock()
    def __enter__(self):
        fixture=self
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*a):pass
            def do_GET(self):
                with fixture.lock:fixture.active+=1;fixture.peak=max(fixture.peak,fixture.active);fixture.requests.append((self.path,self.headers.get('Range'),self.headers.get('If-Match')))
                try:
                    mode=fixture.mode;head=self.headers.get('Range');start,end=map(int,head.split('=')[1].split('-'))if head else(0,len(DATA)-1);end=min(end,len(DATA)-1)
                    status=404 if mode=='missing'or(mode=='mid404'and start>0)else 403 if mode=='forbidden'else 412 if mode=='changed'and start>0 else 302 if mode=='redirect'else 200 if mode=='ignored'else 206
                    if status not in(200,206):
                        self.send_response(status);self.send_header('Content-Length','0');self.send_header('Connection','close')
                        if status==302:self.send_header('Location','http://127.0.0.1/forbidden')
                        self.end_headers();return
                    body=DATA if status==200 else DATA[start:end+1];etag='W/"weak"'if mode=='weak'else'"other"'if mode=='etag'and start>0 else'"fixed"'
                    self.send_response(status);self.send_header('Content-Length',str(len(body)+(1 if mode=='length'else 0)));self.send_header('ETag',etag);self.send_header('Connection','close')
                    self.send_header('Content-Range','bytes %d-%d/%d'%(start+1 if mode=='boundary'else start,end,len(DATA)))
                    if mode=='encoded':self.send_header('Content-Encoding','gzip')
                    self.end_headers();time.sleep(.005)
                    try:self.wfile.write(body[:-1]if mode=='short'else body)
                    except(BrokenPipeError,ConnectionResetError):pass
                finally:
                    with fixture.lock:fixture.active-=1
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();return self
    def __exit__(self,*a):self.server.shutdown();self.server.server_close();self.thread.join()
    def opener(self,req,timeout):
        # Only tests map a validated public URL to loopback. Production transport
        # still rejects HTTP/private destinations and never follows redirects.
        local='http://127.0.0.1:%d%s'%(self.server.server_port,req.selector)
        return build_opener(ProxyHandler({}),NoRedirect()).open(Request(local,headers=dict(req.header_items()),method=req.get_method()),timeout=timeout)

class PublicRangeTests(unittest.TestCase):
    def test_real_http_unknown_size_reads_every_byte_once_and_pins_etag(self):
        with HTTPFixture()as h:
            with ranges.open_public(Request('https://public.example/data'),timeout=5,max_bytes=len(DATA),opener=h.opener,chunk_bytes=65536,parallel=4)as stream:
                body=b''.join(iter(lambda:stream.read(33333),b''))
            self.assertEqual(body,DATA);self.assertLessEqual(h.peak,4)
            intervals=[tuple(map(int,r[1].split('=')[1].split('-')))for r in h.requests]
            self.assertEqual(sum(min(b,len(DATA)-1)-a+1 for a,b in intervals),len(DATA))
            self.assertTrue(all(r[2]=='"fixed"'for r in h.requests[1:]))
    def test_http_malformed_range_encoding_truncation_etag_and_redirect_fail_closed(self):
        for mode in('boundary','length','weak','short','encoded','etag','changed','redirect','ignored'):
            with self.subTest(mode=mode),HTTPFixture(mode)as h,self.assertRaises((ValueError,HTTPError)):
                with ranges.open_public(Request('https://public.example/data'),timeout=5,max_bytes=len(DATA),opener=h.opener,chunk_bytes=65536,parallel=3)as stream:
                    b''.join(iter(lambda:stream.read(65536),b''))
    def test_plan_only_initial404_is_missing_midstream404_never_is(self):
        checks={'sha256':hashlib.sha256(DATA).hexdigest(),'sha512':hashlib.sha512(DATA).hexdigest()}
        for mode in('missing','mid404','forbidden'):
            with self.subTest(mode=mode),HTTPFixture(mode)as h:
                if mode=='missing':self.assertIsNone(server_resources.inspect_object('https://public.example/data',checks,opener=h.opener))
                else:
                    with self.assertRaises(ValueError):server_resources.inspect_object('https://public.example/data',checks,opener=h.opener)
    def test_real_plan_and_materialize_default_paths_preserve_sha256_sha512(self):
        row=artifact('sdk/data.bin',DATA);row['checksum']='sha512:'+hashlib.sha512(DATA).hexdigest();m=manifest(row);m.update(snapshot='1'*16,release='v0.0.1-release',dependency_mirror='https://public.example/cnb/releases/'+'1'*16+'/dependencies')
        with HTTPFixture()as h,patch.object(remote_storage,'_public_open',side_effect=h.opener):
            plan=server_resources.plan(json.dumps(m).encode(),'amd64');self.assertEqual(plan['missing_count'],0);self.assertTrue(all(r[1]for r in h.requests))
            h.requests=[]
            with tempfile.TemporaryDirectory()as d:
                output=Path(d).resolve()/'data';server_driver.materialize('https://public.example/sdk/data.bin',row,output,reserve_bytes=0)
                self.assertEqual(output.read_bytes(),DATA);self.assertTrue(all(r[1]for r in h.requests))
                bad=dict(row,checksum='sha512:'+'0'*128)
                with self.assertRaises(ValueError):server_driver.materialize('https://public.example/sdk/data.bin',bad,output.with_name('bad'),reserve_bytes=0)
                self.assertFalse(output.with_name('bad').exists())
    def test_two_parallel_object_callers_are_serialized_and_connection_cap_is_shared(self):
        from concurrent.futures import ThreadPoolExecutor
        with HTTPFixture()as h:
            def consume(name):
                with ranges.open_public(Request('https://public.example/'+name),timeout=5,max_bytes=len(DATA),opener=h.opener,chunk_bytes=65536,parallel=16)as stream:
                    return hashlib.sha256(b''.join(iter(lambda:stream.read(131072),b''))).hexdigest()
            with ThreadPoolExecutor(max_workers=2)as pool:values=list(pool.map(consume,('one','two')))
            self.assertEqual(values,[hashlib.sha256(DATA).hexdigest()]*2);self.assertLessEqual(h.peak,8)
            groups=[]
            for path,_,_ in h.requests:
                if not groups or path!=groups[-1]:groups.append(path)
            self.assertEqual(len(groups),2,'object request groups must not interleave')
    def test_small_nonrange_body_is_fully_read_and_size_hints_are_not_proofs(self):
        class Small(io.BytesIO):
            status=200
            headers={}
        def opener(req,timeout):return Small(b'full bytes')
        with ranges.open_public(Request('https://public.example/small'),opener=opener,max_bytes=100)as response:self.assertEqual(response.read(100),b'full bytes')
        with self.assertRaises(ValueError):
            with ranges.open_public(Request('https://public.example/small'),opener=opener,max_bytes=100,expected_size=3):pass
        for url in('http://public.example/x','https://127.0.0.1/x'):
            with self.subTest(url=url),self.assertRaises(remote_storage.Failure):ranges.open_public(Request(url),opener=opener)

    def test_storage_default_public_opener_uses_complete_bounded_ranges(self):
        with HTTPFixture()as h,patch.object(remote_storage,'_public_open',side_effect=h.opener):
            with remote_storage._default_public_open(Request('https://public.example/data'),timeout=5,size=len(DATA))as stream:
                remote_storage._stream_verify(stream,hashlib.sha256(DATA).hexdigest(),len(DATA))
            self.assertTrue(all(r[1]for r in h.requests));self.assertLessEqual(h.peak,8)

if __name__=='__main__':unittest.main()

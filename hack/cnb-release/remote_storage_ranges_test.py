import io
import unittest
from urllib.request import Request
import remote_storage_ranges as ranges
import remote_storage

class Response(io.BytesIO):
    def __init__(self,body,start,end,total,status=206,etag='"fixed"'):
        super().__init__(body);self.status=status;self.headers={'Content-Range':'bytes %d-%d/%d'%(start,end,total),'Content-Length':str(len(body)),'ETag':etag}
class RangeTests(unittest.TestCase):
    def test_ordered_bounded_stream_covers_all_public_bytes(self):
        data=bytes(range(251))*1000;calls=[]
        def opener(req,timeout):
            start,end=map(int,req.get_header('Range').split('=')[1].split('-'));calls.append((start,end))
            return Response(data[start:end+1],start,end,len(data))
        with ranges.Reader('https://public.example/object',len(data),opener=opener,chunk_bytes=8192,parallel=3)as stream:
            self.assertEqual(b''.join(iter(lambda:stream.read(113),b'')),data)
        self.assertEqual(sorted(calls),[(s,min(s+8191,len(data)-1))for s in range(0,len(data),8192)])
    def test_bad_range_length_status_and_changed_etag_fail_closed(self):
        for case in ('status','range','length','etag'):
            def opener(req,timeout):
                start,end=map(int,req.get_header('Range').split('=')[1].split('-'))
                r=Response(b'x'*(end-start+1),start,end,20,status=200 if case=='status'else 206,etag='"bad"'if case=='etag'and start else'"fixed"')
                if case=='range':r.headers['Content-Range']='bytes 1-2/3'
                if case=='length':r.headers['Content-Length']='999'
                return r
            with self.subTest(case=case),self.assertRaises(ValueError):
                with ranges.Reader('https://public.example/object',20,opener=opener,chunk_bytes=8,parallel=2)as r:r.read(20)
    def test_full_hash_still_rejects_same_size_wrong_body(self):
        def opener(req,timeout):return Response(b'wrong',0,4,5)
        with ranges.Reader('https://public.example/object',5,opener=opener,chunk_bytes=8,parallel=1)as r,self.assertRaises(remote_storage.Failure):remote_storage._stream_verify(r,'0'*64,5)
if __name__=='__main__':unittest.main()

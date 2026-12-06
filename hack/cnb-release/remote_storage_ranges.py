"""Bounded anonymous whole-object readback with at most one active object.

Eight request slots and one object slot are shared by this process. A small
initial ranged GET discovers size and pins an ETag; it never grants reuse. Every
byte is still delivered to the caller's mandatory whole-object checksum loop.
"""
import contextlib
import io
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request
import remote_storage

MAX_CONNECTIONS=8
PROBE_BYTES=65536
SMALL_DIRECT_BYTES=1024**2
_OBJECT=threading.BoundedSemaphore(1)
_CONNECTIONS=threading.BoundedSemaphore(MAX_CONNECTIONS)
ETAG=re.compile(r'"[!#-~\x80-\xff]*"\Z')


def require(ok,reason='public range readback rejected'):
    if not ok:raise ValueError(reason)


def _close_error(error):
    try:error.close()
    except Exception:pass  # Preserve the original HTTP status during cleanup.


@contextlib.contextmanager
def _response(opener,request,timeout):
    require(_CONNECTIONS.acquire(timeout=timeout));response=None
    try:
        response=opener(request,timeout=timeout)
        yield response
    except HTTPError as error:
        _close_error(error);raise
    finally:
        try:
            if response is not None:response.close()
        finally:_CONNECTIONS.release()


class Reader:
    def __init__(self,url,size,*,opener=None,chunk_bytes=8*1024**2,parallel=8,timeout=60,
                 prefix=b'',expected_etag=None,_object_lease=False):
        remote_storage._https(url)
        require(type(size)is int and size>0 and type(chunk_bytes)is int and 0<chunk_bytes<=16*1024**2
                and type(parallel)is int and 1<=parallel<=16 and 0<timeout<=120
                and isinstance(prefix,bytes)and len(prefix)<=min(PROBE_BYTES,size)
                and(expected_etag is None or isinstance(expected_etag,str)and ETAG.fullmatch(expected_etag)))
        self.url=url;self.size=size;self.chunk=chunk_bytes;self.parallel=min(parallel,MAX_CONNECTIONS);self.timeout=timeout
        self.opener=opener or remote_storage._public_open;self.pool=None;self.pending={};self.submitted=len(prefix);self.offset=len(prefix)
        self.buffer=prefix;self.etag=expected_etag;self.lease=_object_lease;self.entered=False;self.closed=False
        self.status=200;self.headers={'Content-Length':str(size),'Content-Encoding':'identity'}
    def _fetch(self,start):
        end=min(start+self.chunk,self.size)-1;headers={'Range':'bytes=%d-%d'%(start,end),'Accept-Encoding':'identity'}
        if self.etag is not None:headers['If-Match']=self.etag
        request=Request(self.url,headers=headers)
        try:
            with _response(self.opener,request,self.timeout)as response:
                require(response.status==206 and response.headers.get('Content-Range')=='bytes %d-%d/%d'%(start,end,self.size)
                        and response.headers.get('Content-Length')==str(end-start+1)
                        and response.headers.get('Content-Encoding','identity')=='identity')
                etag=response.headers.get('ETag');require(isinstance(etag,str)and ETAG.fullmatch(etag))
                require(self.etag is None or self.etag==etag)
                body=response.read(end-start+2);require(len(body)==end-start+1)
                return body,etag
        except HTTPError:
            # A later 404/412 is a read failure, never an initial missing object.
            raise ValueError('object unavailable or changed during ranged readback')from None
    def _submit(self):
        while len(self.pending)<self.parallel and self.submitted<self.size:
            start=self.submitted;self.pending[start]=self.pool.submit(self._fetch,start);self.submitted+=self.chunk
    def __enter__(self):
        require(not self.entered and not self.closed)
        if not self.lease:require(_OBJECT.acquire(timeout=self.timeout));self.lease=True
        try:
            self.pool=ThreadPoolExecutor(max_workers=self.parallel);self.entered=True;self._submit();return self
        except BaseException:
            self.close();raise
    def close(self):
        if self.closed:return
        self.closed=True
        try:
            for value in self.pending.values():value.cancel()
            if self.pool is not None:self.pool.shutdown(wait=True)
        finally:
            self.pending.clear();self.buffer=b''
            if self.lease:self.lease=False;_OBJECT.release()
    def __exit__(self,*args):self.close()
    def read(self,size):
        require(type(size)is int and 0<size<=16*1024**2 and self.entered and not self.closed)
        result=[];remaining=size
        while remaining and(self.buffer or self.offset<self.size):
            if not self.buffer:
                future=self.pending.pop(self.offset);body,etag=future.result()
                require(self.etag is None or self.etag==etag);self.etag=etag
                self.offset+=len(body);self.buffer=body;self._submit()
            count=min(remaining,len(self.buffer));result.append(self.buffer[:count]);self.buffer=self.buffer[count:];remaining-=count
        return b''.join(result)


class _SmallBody(io.BytesIO):
    def __init__(self,data):
        super().__init__(data);self.status=200;self.headers={'Content-Length':str(len(data)),'Content-Encoding':'identity'};self.lease=False
    def close(self):
        try:super().close()
        finally:
            if self.lease:self.lease=False;_OBJECT.release()


def open_public(request,*,timeout=60,max_bytes=8*1024**3,expected_size=None,opener=None,chunk_bytes=8*1024**2,parallel=8):
    """Open a complete bounded body. Only the initial real 404 stays HTTPError.

    Expected size is a hint that is checked against every real Content-Range;
    without a size hint the first 64KiB ranged GET discovers size. A server that
    ignores ranges is accepted only for a fully read body of at most 1MiB.
    Larger sequential fallback is deliberately rejected before reading it.
    """
    require(type(max_bytes)is int and 0<max_bytes<=1024**4 and 0<timeout<=120)
    url=request.full_url if isinstance(request,Request)else request
    remote_storage._https(url)
    if isinstance(request,Request):require(request.get_method()=='GET')
    source=opener or remote_storage._public_open
    if expected_size is not None:
        require(type(expected_size)is int and 0<expected_size<=max_bytes)
        if expected_size>SMALL_DIRECT_BYTES:
            return Reader(url,expected_size,opener=source,chunk_bytes=chunk_bytes,parallel=parallel,timeout=timeout)
    require(_OBJECT.acquire(timeout=timeout));transferred=False
    try:
        maximum=min(PROBE_BYTES,max_bytes);probe=Request(url,headers={'Range':'bytes=0-%d'%(maximum-1),'Accept-Encoding':'identity'})
        with _response(source,probe,timeout)as response:
            require(response.headers.get('Content-Encoding','identity')=='identity')
            status=getattr(response,'status',getattr(response,'code',200))
            if status==206:
                match=re.fullmatch(r'bytes 0-([0-9]+)/([1-9][0-9]{0,12})',str(response.headers.get('Content-Range','')));require(match is not None)
                end,total=map(int,match.groups());require(total<=max_bytes and end==min(maximum,total)-1 and(expected_size is None or total==expected_size))
                require(response.headers.get('Content-Length')==str(end+1))
                etag=response.headers.get('ETag');require(isinstance(etag,str)and ETAG.fullmatch(etag))
                prefix=response.read(end+2);require(len(prefix)==end+1)
                body=Reader(url,total,opener=source,chunk_bytes=chunk_bytes,parallel=parallel,timeout=timeout,
                            prefix=prefix,expected_etag=etag,_object_lease=False)
            else:
                require(status==200)
                length=response.headers.get('Content-Length')
                if length is not None:
                    require(isinstance(length,str)and length.isdigit()and int(length)>0)
                    require(int(length)<=min(max_bytes,SMALL_DIRECT_BYTES),'large public object requires byte-range support; sequential fallback refused')
                data=response.read(min(max_bytes,SMALL_DIRECT_BYTES)+1)
                require(0<len(data)<=min(max_bytes,SMALL_DIRECT_BYTES)and(length is None or len(data)==int(length))and(expected_size is None or len(data)==expected_size))
                body=_SmallBody(data)
        body.lease=True;transferred=True;return body
    finally:
        if not transferred:_OBJECT.release()

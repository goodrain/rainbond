"""Pinned-code SSH stdio session; one server process retains the common lease."""
import hashlib,json,os,subprocess,threading
from pathlib import Path

import ssh_chunks
import phase_log
import ssh_transfer

MODULES=('namespace','inventory','buildkit_proof','oci_archive','server_oci','registry_metadata',
         'remote_storage','remote_storage_ranges','server_archive','server_fixed_archive','server_staged',
         'server_resources','previous_ready','phase_log','server_driver','server_images','server_metadata',
         'client_config','relay_server')
SOURCE_FILES=tuple(name+'.py'for name in MODULES)
LIMIT=4*1024**2
LOADER=r'''
import hashlib,json,os,stat,sys,types
from pathlib import Path
root=Path.home()/'cnb-transfer/cache/blobs/sha256'
try:
    for name in ORDER:
        digest=CODES[name];path=root/digest
        if not isinstance(digest,str)or len(digest)!=64 or any(p.is_symlink()for p in(path,*path.parents)):raise ValueError('fixed code rejected')
        info=path.stat()
        if not stat.S_ISREG(info.st_mode)or info.st_uid!=os.geteuid()or info.st_nlink!=1 or info.st_size>4194304:raise ValueError('fixed code rejected')
        raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('fixed code rejected')
        module=types.ModuleType(name);module.__file__=str(path);sys.modules[name]=module;exec(compile(raw,str(path),'exec'),module.__dict__)
    raw=sys.stdin.buffer.readline(4194305)
    if not raw.endswith(b'\n')or len(raw)>4194304:raise ValueError('fixed request rejected')
    initial=json.loads(raw)
except BaseException:
    sys.stdout.buffer.write(b'{"type":"error","phase":"source"}\n');sys.stdout.buffer.flush();raise SystemExit(2)
raise SystemExit(sys.modules['relay_server'].serve(initial,sys.stdin.buffer,sys.stdout.buffer))
'''


class RelayFailure(ValueError):
    def __init__(self,phase,stage=None,code=None):
        self.phase=phase if phase in('source','input','lease','client-info','crane-info','reserve-client','reserve-crane','client-gate','plan','reserve','complete','quit','transport')else'input'
        self.stage,self.code=stage,code;super().__init__('server_relay_failed:'+self.phase)
    def record(self):
        value={'stage':'server_relay_failed','phase':self.phase,'exit_code':2}
        if self.stage is not None:value.update(remote_stage=self.stage,remote_code=self.code)
        return value


def require(ok):
    if not ok:raise RelayFailure('transport')


class Session:
    def __init__(self,code_root,codes,environment,initial,events=None):
        require(set(codes)==set(MODULES));self.codes=codes;self.root=Path(code_root);self.env=environment;self.initial=initial;self.failed=False;self.events=events;self.timing_events=[]
        for name in MODULES:require(hashlib.sha256(ssh_transfer.read(self.root/(name+'.py'),LIMIT)).hexdigest()==codes[name])
    def __enter__(self):
        try:
            self.connection=ssh_transfer.connection(self.env);value,endpoint,known,child=self.connection.__enter__()
            source='CODES='+repr(self.codes)+'\nORDER='+repr(MODULES)+'\n'+LOADER
            self.process=subprocess.Popen(ssh_transfer.command(value,endpoint,known,source),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                env=child,start_new_session=True,bufsize=0)
            self.reader=threading.Thread(target=self._read_events,daemon=True);self.reader.start()
            self.channel=ssh_chunks.Channel(self.process,max_frame=LIMIT)
            ready=self.channel.request(self.initial,timeout=3700)
            self._error(ready);require(ready=={'type':'ready','context':self.initial['context'],'kind':self.initial['kind'],'architecture':self.initial['architecture']})
            return self
        except BaseException:
            self.failed=True;self.__exit__(None,None,None);raise RelayFailure('transport')from None
    def _read_events(self):
        while True:
            line=self.process.stderr.readline(4097)
            if not line:break
            if len(line)>4096 or not line.endswith(b'\n'):continue
            try:value=json.loads(line)
            except (ValueError,UnicodeDecodeError):continue
            if phase_log.valid_event(value,self.initial['architecture'],self.initial['context']['attempt']):
                self.timing_events.append(value)
                if self.events:self.events(value)

    def _error(self,value):
        if value.get('type')=='error':
            require(set(value)in({'type','phase'},{'type','phase','stage','code'}))
            phase=value['phase'];require(phase in('source','input','lease','client-info','crane-info','reserve-client','reserve-crane','client-gate','plan','reserve','complete','quit'))
            if 'stage'in value:require(type(value['stage'])is int and value['stage']in (10,15,20,30,40,50,60,70,80,90,100,110)and type(value['code'])is int and 1<=value['code']<=8)
            raise RelayFailure(phase,value.get('stage'),value.get('code'))
    def request(self,operation,**values):
        try:
            result=self.channel.request({'operation':operation,**values},timeout=15000)
            self._error(result);require(set(result)=={'type','operation','value'}and result['type']=='result'and result['operation']==operation and isinstance(result['value'],dict))
            return result['value']
        except RelayFailure:self.failed=True;raise
        except BaseException:self.failed=True;raise RelayFailure('transport')from None
    def __exit__(self,kind,error,tb):
        try:
            if hasattr(self,'process'):
                if kind is None and not self.failed and self.process.poll()is None:
                    self.request('quit');self.process.stdin.close();require(self.process.wait(timeout=15)==0)
                    require(self.process.stdout.read(LIMIT+1)==b'')
                if self.process.poll()is None:ssh_transfer.stop(self.process)
                if not self.process.stdin.closed:self.process.stdin.close()
                if not self.process.stdout.closed:self.process.stdout.close()
                if hasattr(self,'reader'):self.reader.join(timeout=5)
                if not self.process.stderr.closed:self.process.stderr.close()
        finally:
            if hasattr(self,'connection'):self.connection.__exit__(kind,error,tb)

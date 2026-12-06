"""Continuation-owned session using B's exact trusted SSH and artifact primitives."""
import hashlib,json,subprocess,threading
from pathlib import Path
import namespace,ssh_transfer,ssh_chunks,relay_transport

MODULES=('namespace','inventory','buildkit_proof','oci_archive','server_oci','registry_metadata','remote_storage','remote_storage_ranges','server_archive','server_fixed_archive','server_staged','server_resources','previous_ready','phase_log','server_driver','server_images','server_metadata','client_config',
         'continuation_contract','normal_release_adapter','roi_authority','offline_sdk','offline_platform_view','offline_continuation','platform_test_bundle','offline_set','storage_primitives','offline_storage','platform_oci_cache','sdk_sources','calico_repair','offline_delivery','server_controller','server_offline_continuation','offline_server_session')
LOADER='''import hashlib,json,os,stat,sys,types\nfrom pathlib import Path\nroot=Path.home()/'cnb-transfer/cache/blobs/sha256'\nfor name in ORDER:\n path=root/CODES[name]\n if any(p.is_symlink()for p in(path,*path.parents)):raise ValueError('linked offline code')\n info=path.stat();raw=path.read_bytes()\n if not stat.S_ISREG(info.st_mode)or info.st_uid!=os.geteuid()or info.st_nlink!=1 or len(raw)>4194304 or hashlib.sha256(raw).hexdigest()!=CODES[name]:raise ValueError('offline source differs')\n module=types.ModuleType(name);module.__file__=str(path);sys.modules[name]=module;exec(compile(raw,str(path),'exec'),module.__dict__)\ninitial=json.loads(sys.stdin.buffer.readline(4194305))\nif initial.get('runtime_modules_sha256')!=CODES:raise ValueError('runtime commitment differs')\nraise SystemExit(sys.modules['offline_server_session'].serve(initial))\n'''

class Session(relay_transport.Session):
    def __init__(self,code_root,codes,environment,initial):
        if set(codes)!=set(MODULES):raise ValueError('complete offline source dependency set required')
        self.root=Path(code_root);self.codes=codes;self.env=environment;self.initial=dict(initial,architecture='all');self.failed=False;self.events=None;self.timing_events=[]
        for n,h in codes.items():
            if namespace.sha(namespace.regular(self.root/(n+'.py'),4*1024**2))!=h:raise ValueError('offline runtime source hash differs')
    def __enter__(self):
        try:
            self.connection=ssh_transfer.connection(self.env);credentials,endpoint,known,child=self.connection.__enter__()
            source='CODES='+repr(self.codes)+'\nORDER='+repr(MODULES)+'\n'+LOADER
            self.process=subprocess.Popen(ssh_transfer.command(credentials,endpoint,known,source),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=child,start_new_session=True,bufsize=0)
            self.reader=threading.Thread(target=self._read_events,daemon=True);self.reader.start();self.channel=ssh_chunks.Channel(self.process,max_frame=4*1024**2)
            ready=self.channel.request(self.initial,timeout=3700)
            if ready!={'type':'ready','context':self.initial['context'],'kind':'offline-set'}:raise ValueError('offline session did not acquire the expected COMMON lease')
            return self
        except BaseException:
            self.failed=True;self.__exit__(None,None,None);raise

import copy,hashlib,json,os,shlex,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch

import namespace
import relay_transport
import ssh_transfer
from inventory_test import artifact,manifest

HERE=Path(__file__).parent


class RelaySessionTests(unittest.TestCase):
    def test_actual_isolated_bootstrap_retains_common_lease_until_clean_quit(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();home=root/'home';home.mkdir(mode=0o700)
            context={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
            shared,cache,task=namespace.paths(context,home)
            value=manifest(artifact('tool/v1.tgz',b'public fixture'));value.update(release=context['release'],snapshot=context['snapshot'],dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
            raw=json.dumps(value).encode();digest=hashlib.sha256(raw).hexdigest();(cache/'blobs/sha256'/digest).write_bytes(raw)
            codes={}
            for name in relay_transport.MODULES:
                body=(HERE/(name+'.py')).read_bytes();sha=hashlib.sha256(body).hexdigest();(cache/'blobs/sha256'/sha).write_bytes(body);codes[name]=sha
            initial={'context':context,'manifest_sha256':digest,'kind':'dependencies','architecture':'amd64','mirrors':[],
                     'tos_prefix':'tos://public-test/cnb','client_sha256':'2'*64,'verified_memfd_client_sha256':'2'*64,'previous_manifest_sha256':None,'previous_lock_sha256':None,'image_metadata':[],'crane_sha256':None,'blob_sources':{}}
            actual_popen=subprocess.Popen
            def spawn(command,**kwargs):
                args=shlex.split(command[-1]);self.assertEqual(args[:4],['python3','-I','-B','-c']);kwargs['env']['HOME']=str(home)
                return actual_popen([sys.executable,'-I','-B','-c',args[4]],**kwargs)
            settings=dict(HOST='fixture.invalid',PORT='1',USER='fixture',PASSWORD='test-only-placeholder');lookup=subprocess.CompletedProcess([],0,stdout=b'public key matched\n')
            with patch.object(ssh_transfer.auth,'credentials',return_value=(settings,'[fixture.invalid]:1','public-test-key')),patch.object(subprocess,'run',return_value=lookup),patch.object(subprocess,'Popen',side_effect=spawn):
                with relay_transport.Session(HERE,codes,{'PATH':os.defpath},initial)as session:
                    status=session.request('client-info');self.assertEqual(status['state'],'pinned_client_missing')
                    import fcntl
                    descriptor=os.open(shared/'.cnb-pack.lock',os.O_RDWR)
                    try:
                        with self.assertRaises(BlockingIOError):fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    finally:os.close(descriptor)
            descriptor=os.open(shared/'.cnb-pack.lock',os.O_RDWR)
            try:
                import fcntl;fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB);fcntl.flock(descriptor,fcntl.LOCK_UN)
            finally:os.close(descriptor)

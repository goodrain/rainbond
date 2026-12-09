"""One owned SDK archive is released only after Put, restored by full auth readback."""
import contextlib,copy,hashlib,io,json,os,struct,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import namespace,server_archive,remote_storage as storage
import remote_storage_test as fixtures

class SingleArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.home=Path(self.tmp.name).resolve();self.home.chmod(0o700)
        self.manifest,self.raw,self.binding=fixtures.fixture();self.data=fixtures.PAYLOAD
        ctx={'release':self.manifest['release'],'snapshot':self.manifest['snapshot'],'run_id':'12345','attempt':1,'source':'a'*40}
        self.root,self.cache,task=namespace.paths(ctx,self.home);self.scope=namespace.directory(task/'dependencies-amd64',self.root)
        self.source=self.scope/'cnb-packages-amd64.tar.gz';self.source.write_bytes(self.data);self.source.chmod(0o400)
        self.client=self.home/'tosutil';header=bytearray(64);header[:6]=b'\x7fELF\x02\x01';struct.pack_into('<H',header,18,62);self.client.write_bytes(header);self.client.chmod(0o500)
        self.e={'schema_version':1,'tos_config_b64':fixtures.base64.b64encode(fixtures.PUBLIC_CONFIG).decode(),'tos_config_sha256':fixtures.sha(fixtures.PUBLIC_CONFIG),
            'client_path':str(self.client),'client_sha256':fixtures.sha(header),'source_path':str(self.source),'source_sha256':fixtures.sha(self.data),'source_size':len(self.data),
            'disk_budget_bytes':len(self.data)+storage.GIB,'binding':self.binding,'subject':{'kind':'dependencies','architecture':'amd64'}}
        self.calls=[];self.status=storage.Completed(6,b'',b'StatusCode=404 Code=NoSuchKey');self.download=self.data;self.public=self.data;self.put_code=0;self.peak=0;self.source_fds=[]
    def used(self):return sum(p.stat().st_size for p in self.scope.rglob('*')if p.is_file()and p.name in('cnb-packages-amd64.tar.gz','readback'))
    def disk(self,path):
        used=self.used();self.peak=max(self.peak,used);return SimpleNamespace(free=storage.GIB+len(self.data)+64-used)
    def runner(self,argv,**kwargs):
        self.calls.append(argv[1:4])
        if argv[1]=='stat':return self.status
        if argv[2].startswith('tos://'):
            self.assertFalse(self.source.exists(),'source must be unlinked before downloading any bytes')
            for fd in self.source_fds:
                with self.assertRaises(OSError):os.fstat(fd)
            if kwargs.get('guard'):kwargs['guard']()
            Path(argv[3]).write_bytes(self.download);self.disk(self.scope)
            if kwargs.get('guard'):kwargs['guard']()
        else:
            self.assertEqual(self.source.read_bytes(),self.data)
            return storage.Completed(self.put_code,b'',b'')
        return storage.Completed(0,b'',b'')
    def run_upload(self,**kw):
        original=storage._regular
        def opened(path,*args,**kwargs):
            fd=original(path,*args,**kwargs)
            if str(path)==str(self.source):self.source_fds.append(fd)
            return fd
        with patch.object(storage,'require_linux'),patch.object(storage.shutil,'disk_usage',side_effect=self.disk),patch.object(storage,'_regular',side_effect=opened):
            return storage.upload(self.e,self.raw,verified_memfd_client_sha256=self.e['client_sha256'],runner=self.runner,
                public_open=lambda *a,**k:contextlib.closing(io.BytesIO(self.public)),memory_factory=fixtures.FakeMemory,owned_archive_namespace=self.root,**kw)
    def test_single_copy_tight_budget_and_closed_source_fd_before_full_restore(self):
        with server_archive.pack_lock(self.root):result=self.run_upload()
        self.assertEqual(self.peak,len(self.data));self.assertEqual(self.source.read_bytes(),self.data);self.assertEqual(self.source.stat().st_mode&0o777,0o400)
        self.assertTrue(result['authenticated_whole_object_verified']);self.assertTrue(result['public_whole_object_verified']);self.assertTrue(result['owned_archive_restored']);self.assertTrue(result['source_released_after_put'])
    def test_arm64_package_name_and_scope_use_identical_single_copy_policy(self):
        scope=namespace.directory(self.scope.with_name('dependencies-arm64'),self.root)
        self.source=self.source.rename(scope/'cnb-packages-arm64.tar.gz');self.scope=scope
        self.e['source_path']=str(self.source);self.e['subject']['architecture']='arm64'
        with server_archive.pack_lock(self.root):result=self.run_upload()
        self.assertEqual(result['subject']['architecture'],'arm64');self.assertEqual(self.peak,len(self.data));self.assertTrue(result['owned_archive_restored'])

    def test_upload_or_stat_failure_keeps_original_owned_source(self):
        for mode in ('put','stat'):
            self.calls=[];self.source_fds=[];self.put_code=1 if mode=='put'else 0;self.status=storage.Completed(6,b'',b'StatusCode=404 Code=NoSuchKey')if mode=='put'else storage.Completed(6,b'',b'StatusCode=403')
            with self.subTest(mode=mode),server_archive.pack_lock(self.root),self.assertRaises(storage.Failure):self.run_upload()
            self.assertEqual(self.source.read_bytes(),self.data)
    def test_bad_auth_fails_then_missing_source_can_restore_without_reupload(self):
        self.download=b'bad'
        with server_archive.pack_lock(self.root),self.assertRaises(storage.Failure)as caught:self.run_upload()
        self.assertEqual(caught.exception.stage,storage.Stage.AUTH_READBACK);self.assertFalse(self.source.exists())
        self.download=self.data;self.status=storage.Completed(0,b'',b'');self.calls=[];self.source_fds=[]
        with server_archive.pack_lock(self.root):result=self.run_upload()
        self.assertEqual(len(self.calls),2);self.assertTrue(result['restored_from_existing_object']);self.assertEqual(self.source.read_bytes(),self.data)
    def test_public_mismatch_retains_fully_authenticated_restored_archive(self):
        self.public=b'bad'
        with server_archive.pack_lock(self.root),self.assertRaises(storage.Failure)as caught:self.run_upload()
        self.assertEqual(caught.exception.stage,storage.Stage.PUBLIC_READBACK);self.assertEqual(self.source.read_bytes(),self.data)
    def test_common_lease_and_private_sdk_scope_hardlink_are_required(self):
        with self.assertRaises(storage.Failure):self.run_upload()
        self.assertEqual(self.calls,[])
        alias=self.scope/'keep';os.link(self.source,alias)
        with server_archive.pack_lock(self.root),self.assertRaises(storage.Failure):self.run_upload()
        self.assertEqual(alias.read_bytes(),self.data);self.assertEqual(self.calls,[])
    def test_shared_cache_path_cannot_be_evicted_even_with_a_matching_file_name(self):
        target=self.cache/'blobs/sha256/cnb-packages-amd64.tar.gz';target.write_bytes(self.data);self.e['source_path']=str(target)
        with server_archive.pack_lock(self.root),self.assertRaises(storage.Failure):self.run_upload()
        self.assertEqual(target.read_bytes(),self.data);self.assertEqual(self.source.read_bytes(),self.data);self.assertEqual(self.calls,[])

    def test_missing_source_and_missing_remote_never_puts_or_claims_success(self):
        self.source.unlink()
        with server_archive.pack_lock(self.root),self.assertRaises(storage.Failure):self.run_upload()
        self.assertEqual(len(self.calls),1);self.assertFalse(self.source.exists())

if __name__=='__main__':unittest.main()

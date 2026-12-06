"""Small real OCI graphs exercise the production Images transaction and recovery."""
import copy,hashlib,io,json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import inventory,namespace,remote_storage,server_archive,server_images,server_oci,server_staged
from inventory_test import manifest
from server_oci_test import fixture,tar_from_layout

class ImagesStagedTests(unittest.TestCase):
    def fixture(self,root,*,seed=False):
        layout,m,blobs,kinds=fixture(root);home=root/'home';home.mkdir(mode=0o700)
        ctx={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
        shared,cache,task=namespace.paths(ctx,home);rows=[]
        for p in layout.rglob('*'):
            if not p.is_file():continue
            b=p.read_bytes();sha=hashlib.sha256(b).hexdigest()
            if not seed or kinds.get('sha256:'+sha)!='data':(cache/'blobs/sha256'/sha).write_bytes(b)
            if kinds.get('sha256:'+sha)!='data':rows.append({'path':p.relative_to(layout).as_posix(),'sha256':sha,'size':len(b)})
        value=manifest();value.update(m,release=ctx['release'],snapshot=ctx['snapshot'],dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        raw=json.dumps(value).encode();calls=[];objects={};previous=None
        if seed:
            p=root/'seed.tar.gz';tar_from_layout(layout,p);b=p.read_bytes();url='https://public.example.com/seed.tar.gz';objects[url]=b
            previous={'manifest':m,'packages':[{'kind':'images','architecture':'all','name':'cnb-images-all.tar.gz','url':url,'sha256':hashlib.sha256(b).hexdigest(),'size':len(b)}]}
        class Response(io.BytesIO):
            status=200
            def __init__(self,b):super().__init__(b);self.headers={'Content-Length':str(len(b))}
        def opener(req,timeout):calls.append(req.full_url);return Response(objects[req.full_url])
        seen=[]
        def upload(e,manifest_bytes,**kw):
            selected=remote_storage.select_subject(manifest_bytes,e['binding'],e['subject'],source_sha256=e['source_sha256'],source_size=e['source_size'])
            p=Path(e['source_path']);seen.append(p.read_bytes());return {'ok':True,'sha256':namespace.sha(p),'size':p.stat().st_size,'url':selected['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
        tx=server_images.Images(raw,ctx,rows,home=home,previous=previous,opener=opener,storage_upload=upload)
        profile={'schema_version':1,'tos_config_b64':'public-fixture','tos_config_sha256':'2'*64,'client_path':'/public-client','client_sha256':'3'*64,'verified_memfd_client_sha256':'3'*64,'tos_prefix':'tos://public-test/cnb'}
        return tx,raw,ctx,rows,home,blobs,kinds,calls,seen,profile
    def cache_bytes(self,tx):return {p.name:p.read_bytes()for p in(tx.cache/'blobs/sha256').iterdir()if p.is_file()}
    def test_seed_private_import_release_and_real_transaction_uses_consuming_api(self):
        with tempfile.TemporaryDirectory()as d:
            tx,raw,ctx,rows,home,blobs,kinds,calls,seen,profile=self.fixture(Path(d).resolve(),seed=True);before=self.cache_bytes(tx)
            with server_archive.pack_lock(tx.root),patch.object(server_oci,'assemble',side_effect=AssertionError('no full shared-copy assembler')),patch.object(server_staged,'assemble',wraps=server_staged.assemble)as pack:
                plan=tx.plan();self.assertTrue(plan['complete']);self.assertFalse((tx.scope/'seed.tar.gz').exists())
                self.assertTrue(tx.private_cas.is_dir());self.assertEqual(self.cache_bytes(tx),before)
                tx.preflight({'schema_version':1,'files':[]});part=tx.complete(profile);tx.close()
            self.assertEqual(len(calls),1);self.assertEqual(pack.call_count,1);self.assertEqual(len(seen),1);self.assertEqual(part['package']['sha256'],hashlib.sha256(seen[0]).hexdigest());self.assertEqual(self.cache_bytes(tx),before)
            self.assertFalse((tx.scope/'cnb-images-all.tar.gz').exists());self.assertFalse(list((tx.private_cas/'blobs/sha256').iterdir()))
    def test_preflight_missing_receipt_still_uses_shared_receiver_and_never_deletes_shared(self):
        with tempfile.TemporaryDirectory()as d:
            tx,*rest=self.fixture(Path(d).resolve());blobs=rest[4];kinds=rest[5];profile=rest[-1]
            digest=next(k for k,v in kinds.items()if v=='data');(tx.cache/'blobs/sha256'/digest[7:]).unlink()
            with server_archive.pack_lock(tx.root):
                plan=tx.plan();self.assertEqual(plan['missing'],{digest:len(blobs[digest])});r={'schema_version':1,'files':[{'sha256':digest[7:],'size':len(blobs[digest])}]};b=tx.preflight(r)
                self.assertEqual(b['files'],{digest[7:]:len(blobs[digest])});(tx.cache/'blobs/sha256'/digest[7:]).write_bytes(blobs[digest]);before=self.cache_bytes(tx);tx.complete(profile);tx.close()
            self.assertEqual(self.cache_bytes(tx),before)
    def test_upload_failure_retains_verified_archive_and_restart_reuses_it_without_repack(self):
        with tempfile.TemporaryDirectory()as d:
            tx,raw,ctx,rows,home,blobs,kinds,calls,seen,profile=self.fixture(Path(d).resolve())
            good=tx.upload;tx.upload=lambda *a,**kw:(_ for _ in ()).throw(ValueError('test upload failure'))
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight({'schema_version':1,'files':[]})
                with self.assertRaisesRegex(ValueError,'upload failure'):tx.complete(profile)
                tx.close()
            output=tx.scope/'cnb-images-all.tar.gz';self.assertTrue(output.exists());expected=namespace.sha(output);before=self.cache_bytes(tx)
            resumed=server_images.Images(raw,ctx,rows,home=home,storage_upload=good)
            with server_archive.pack_lock(tx.root),patch.object(server_staged,'assemble',side_effect=AssertionError('no repeated compression')):
                self.assertTrue(resumed.plan()['complete']);resumed.preflight({'schema_version':1,'files':[]});part=resumed.complete(profile);resumed.close()
            self.assertEqual(part['package']['sha256'],expected);self.assertFalse(output.exists());self.assertEqual(self.cache_bytes(tx),before)
    def test_seed_expansion_budget_fails_before_import_then_same_verified_seed_is_reused(self):
        with tempfile.TemporaryDirectory()as d:
            tx,*rest=self.fixture(Path(d).resolve(),seed=True);calls=rest[6];profile=rest[-1];before=self.cache_bytes(tx)
            size=tx.previous['packages'][0]['size']
            with server_archive.pack_lock(tx.root):
                with patch.object(server_staged.shutil,'disk_usage',return_value=SimpleNamespace(free=server_images.RESERVE+size)),self.assertRaises(ValueError):tx.plan()
                self.assertTrue((tx.scope/'seed.tar.gz').exists());self.assertFalse(list((tx.private_cas/'blobs/sha256').iterdir()));self.assertEqual(self.cache_bytes(tx),before)
                self.assertTrue(tx.plan()['complete']);self.assertEqual(len(calls),1)
                tx.preflight({'schema_version':1,'files':[]});tx.complete(profile);tx.close()

    def test_invalid_seed_bytes_are_rejected_before_any_cas_allocation(self):
        with tempfile.TemporaryDirectory()as d:
            tx,*rest=self.fixture(Path(d).resolve(),seed=True);before=self.cache_bytes(tx)
            package=tx.previous['packages'][0];original=tx.opener
            def opener(request,timeout):
                response=original(request,timeout);body=response.read()+b'corrupt gzip suffix';response.close();return io.BytesIO(body)
            tx.opener=opener
            with server_archive.pack_lock(tx.root),self.assertRaises(ValueError):tx.plan()
            self.assertFalse((tx.scope/'seed.part').exists());self.assertFalse(list((tx.private_cas/'blobs/sha256').iterdir()));self.assertEqual(self.cache_bytes(tx),before)

    def test_different_manifest_never_silently_rebinds_local_archive(self):
        with tempfile.TemporaryDirectory()as d:
            tx,raw,ctx,rows,home,*rest=self.fixture(Path(d).resolve());profile=rest[-1]
            tx.upload=lambda *a,**kw:(_ for _ in ()).throw(ValueError('pending upload'))
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight({'schema_version':1,'files':[]})
                with self.assertRaises(ValueError):tx.complete(profile)
                tx.close()
            new=json.loads(raw);new['sources']={'review':'changed'}
            changed=server_images.Images(json.dumps(new).encode(),ctx,rows,home=home)
            with server_archive.pack_lock(tx.root),self.assertRaises(ValueError):changed.plan()

    def test_owned_orphan_assembly_and_copy_partials_are_recovered_under_same_lease(self):
        with tempfile.TemporaryDirectory()as d:
            tx,raw,ctx,rows,home,blobs,kinds,calls,seen,profile=self.fixture(Path(d).resolve())
            before=self.cache_bytes(tx)
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight({'schema_version':1,'files':[]})
                work=tx.scope/'assembly';work.mkdir(mode=0o700);dest=work/'layout/blobs/sha256';dest.mkdir(parents=True)
                source=next((tx.private_cas/'blobs/sha256').iterdir());source.rename(dest/source.name)
                (work/'archive.part').write_bytes(b'public incomplete archive')
                (tx.private_cas/'blobs/sha256/.copy-aborted').write_bytes(b'public incomplete copy')
                tx.close()
            resumed=server_images.Images(raw,ctx,rows,home=home,storage_upload=tx.upload)
            with server_archive.pack_lock(tx.root):
                self.assertTrue(resumed.plan()['complete']);self.assertFalse(work.exists());self.assertFalse(list((resumed.private_cas/'blobs/sha256').glob('.copy-*')))
                resumed.preflight({'schema_version':1,'files':[]});resumed.complete(profile);resumed.close()
            self.assertEqual(self.cache_bytes(tx),before)

    def test_budget_seed_delta_on_14gb_and_new_shared_graph_rejected_when_readback_cannot_fit(self):
        g=5194878540;delta=122115266
        b=server_staged.transaction_budget(g,g-delta,delta,0,332)
        self.assertLess(max(b['required_transfer_live_bytes'],b['required_package_live_bytes']),8621502464)
        crowded=server_staged.transaction_budget(g,0,0,g,332)
        self.assertGreater(crowded['required_package_live_bytes'],13832056832)
    def test_pack_failure_restores_metadata_on_retry_and_corrupt_local_archive_never_reused(self):
        with tempfile.TemporaryDirectory()as d:
            tx,*rest=self.fixture(Path(d).resolve());profile=rest[-1]
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight({'schema_version':1,'files':[]});helper=server_staged.fixed_helper()
                with patch.object(server_staged,'fixed_helper',return_value=helper),patch.object(helper,'write_archive',side_effect=OSError('pack failed')):
                    with self.assertRaises(OSError):tx.complete(profile)
                self.assertFalse((tx.scope/'assembly').exists());self.assertTrue(tx.plan()['complete']);tx.preflight({'schema_version':1,'files':[]})
                good=tx.upload;tx.upload=lambda *a,**kw:(_ for _ in ()).throw(ValueError('publication'))
                with self.assertRaises(ValueError):tx.complete(profile)
                (tx.scope/'cnb-images-all.tar.gz').chmod(0o600);(tx.scope/'cnb-images-all.tar.gz').write_bytes(b'bad')
                tx.upload=good
                with self.assertRaises(ValueError):tx.plan()
                tx.close()

if __name__=='__main__':unittest.main()

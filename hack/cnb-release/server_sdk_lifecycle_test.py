"""SDK production path chooses one-copy readback and reuses its saved archive state."""
import copy,hashlib,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import server_archive,server_driver
import server_driver_test as fixtures

PROFILE={'schema_version':1,'tos_config_b64':'public-fixture','tos_config_sha256':'2'*64,'client_path':'/public-client','client_sha256':'3'*64,'verified_memfd_client_sha256':'3'*64,'tos_prefix':'tos://public-test/cnb'}

class SDKLifecycleTests(unittest.TestCase):
    def fixture(self,root):
        raw,m,first,second,tx,objects,puts=fixtures.VerticalDependenciesTests().fixture(root)
        receipt=fixtures.VerticalDependenciesTests().receipt(raw,m['artifacts'][1],second)
        return tx,receipt,second,objects,puts
    def test_native_amd_sdk_real_size_budget_fits_14gb_without_duplicate_archive(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,*_=self.fixture(Path(d).resolve());tx.plan()
            total=11686794753;largest=375751344
            sizes=[largest]+[(total-largest)//184]*184;sizes[-1]+=total-sum(sizes)
            resolved={str(i):(dict(tx.manifest['artifacts'][i%2]),n)for i,n in enumerate(sizes)}
            b=tx._space_budget(0,sizes,resolved)
            self.assertTrue(b['single_archive_lifecycle']);self.assertLess(b['required_package_live_bytes'],13894053888)
            self.assertGreater(2*b['native_archive_bound']+server_driver.RESERVE,13894053888)
    def test_failure_after_put_restores_or_recovers_without_new_archive_or_raw_download(self):
        for absent in (False,True):
            with self.subTest(absent=absent),tempfile.TemporaryDirectory()as d:
                tx,r,body,objects,puts=self.fixture(Path(d).resolve());good=tx.upload;captured=[]
                def fail(e,raw,**kw):
                    if e['subject']['kind']!='dependencies':return good(e,raw,**kw)
                    self.assertEqual(kw['owned_archive_namespace'],tx.root)
                    p=Path(e['source_path']);data=p.read_bytes();objects[e['binding']['public_base']+'/releases/'+tx.context['snapshot']+'/packages/'+e['source_sha256']+'/'+p.name]=data
                    captured.append(data)
                    if absent:p.unlink()
                    raise ValueError('auth or public failed')
                tx.upload=fail
                with server_archive.pack_lock(tx.root):
                    tx.plan();tx.preflight(r);(tx.cache/'blobs/sha256'/r['resources'][0]['sha256']).write_bytes(body)
                    with self.assertRaisesRegex(ValueError,'auth or public'):tx.complete(PROFILE)
                    self.assertTrue((tx.scope/'sdk-archive-state.json').exists())
                    def resume(e,raw,**kw):
                        if e['subject']['kind']!='dependencies':return good(e,raw,**kw)
                        self.assertEqual(kw['owned_archive_namespace'],tx.root)
                        p=Path(e['source_path'])
                        if not p.exists():p.write_bytes(captured[0]);p.chmod(0o400)
                        return good(e,raw,**kw)
                    tx.upload=resume
                    with patch.object(server_archive,'archive_dependencies',side_effect=AssertionError('no SDK repack')),patch.object(tx,'_complete_raw',side_effect=AssertionError('no second raw pass')):
                        part=tx.complete(PROFILE)
                    self.assertEqual(part['package']['sha256'],hashlib.sha256(captured[0]).hexdigest());self.assertFalse((tx.scope/part['package']['name']).exists());tx.close()
    def test_restarted_transaction_uses_exact_saved_state_and_fresh_raw_plan(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();tx,r,body,objects,puts=self.fixture(root);good=tx.upload;saved=[]
            def fail(e,raw,**kw):
                if e['subject']['kind']!='dependencies':return good(e,raw,**kw)
                saved.append(Path(e['source_path']).read_bytes());raise ValueError('interrupted')
            tx.upload=fail
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight(r);(tx.cache/'blobs/sha256'/r['resources'][0]['sha256']).write_bytes(body)
                with self.assertRaises(ValueError):tx.complete(PROFILE)
                tx.close()
            resumed=server_driver.Dependencies(tx.raw,tx.arch,tx.context,home=root/'home',opener=tx.opener,storage_upload=good)
            receipt={'complete':True,'current_manifest_sha256':tx.hash,'resources':[]}
            with server_archive.pack_lock(tx.root),patch.object(server_archive,'archive_dependencies',side_effect=AssertionError('no duplicate archive')):
                self.assertEqual(resumed.plan()['missing_count'],0);resumed.preflight(receipt);part=resumed.complete(PROFILE);resumed.close()
            self.assertEqual(part['package']['sha256'],hashlib.sha256(saved[0]).hexdigest())

if __name__=='__main__':unittest.main()

"""Raw-only transactions retain provenance and COMMON lease without SDK archives."""
import base64,copy,hashlib,json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import inventory,namespace,remote_storage,server_archive,server_driver
import server_driver_test as fixtures

PROFILE={'schema_version':1,'tos_config_b64':base64.b64encode(b'public fixture').decode(),'tos_config_sha256':hashlib.sha256(b'public fixture').hexdigest(),
         'client_path':'/public-fixture','client_sha256':'2'*64,'verified_memfd_client_sha256':'2'*64,'tos_prefix':'tos://public-test/cnb'}

class ResourcesTests(unittest.TestCase):
    def fixture(self,root):
        raw,value,first,second,old,objects,puts=fixtures.VerticalDependenciesTests().fixture(root)
        tx=server_driver.Resources(raw,'amd64',old.context,home=root/'home',opener=old.opener,storage_upload=old.upload)
        receipt=fixtures.VerticalDependenciesTests().receipt(raw,value['artifacts'][1],second)
        return tx,receipt,raw,value,first,second,objects,puts
    def receive(self,tx,receipt,body):
        # Same validated CAS boundary populated by B's receiver; no upstream fetch on server.
        checksum=receipt['resources'][0]['sha256'];(tx.cache/'blobs/sha256'/checksum).write_bytes(body)
    def test_raw_only_missing_publication_and_receipt_never_build_any_archive(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,raw,m,first,second,objects,puts=self.fixture(Path(d).resolve())
            with server_archive.pack_lock(tx.root),patch.object(server_archive,'archive_dependencies',side_effect=AssertionError('no offline archive')):
                plan=tx.plan();self.assertEqual(plan['missing_count'],1);budget=tx.preflight(r);self.receive(tx,r,second);part=tx.complete(PROFILE);tx.close()
            self.assertEqual(puts,['raw','resource_receipt']);self.assertEqual(part['schema_version'],1);self.assertEqual(part['kind'],'resources');self.assertEqual(part['architecture'],'amd64');self.assertNotIn('package',part)
            self.assertEqual(part['base_manifest_sha256'],hashlib.sha256(raw).hexdigest());self.assertEqual(part['artifacts'],m['artifacts'])
            self.assertEqual(part['resource_checks'],[{'path':x['path'],'sha256':x['sha256'],'bytes':len(body),'url':m['dependency_mirror']+'/'+x['path'],'reused':i==0}for i,(x,body)in enumerate(zip(m['artifacts'],(first,second)))])
            ref=part['raw_resources'];catalog_raw=objects[ref['url']];self.assertEqual(hashlib.sha256(catalog_raw).hexdigest(),ref['sha256']);self.assertEqual(len(catalog_raw),ref['size'])
            catalog=json.loads(catalog_raw);self.assertEqual(base64.b64decode(catalog['base_manifest_payload']),raw);self.assertEqual(catalog['context'],tx.context)
            self.assertFalse(list(tx.scope.rglob('*.tar*')));self.assertFalse((tx.cache/'blobs/sha256'/hashlib.sha256(second).hexdigest()).exists());self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists())
    def test_raw_space_fits_where_offline_archive_budget_rejects(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,*_=self.fixture(Path(d).resolve())
            with server_archive.pack_lock(tx.root):
                tx.plan()
                free=server_driver.RESERVE+1024**2
                with patch.object(server_driver.shutil,'disk_usage',return_value=SimpleNamespace(free=free)):
                    b=tx.preflight(r);self.assertEqual(b['native_archive_bound'],0);self.assertEqual(b['required_package_live_bytes'],0)
                    self.assertLessEqual(b['required_transfer_live_bytes'],free);self.assertLessEqual(b['required_publication_live_bytes'],free)
                    offline=server_driver.Dependencies(tx.raw,tx.arch,tx.context,home=tx.root.parent,opener=tx.opener,storage_upload=tx.upload)
                    offline.plan()
                    with self.assertRaises(ValueError):offline.preflight(r)
                tx.close()
    def test_reuse_requires_room_for_materialized_source_and_authenticated_readback(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,*_=self.fixture(Path(d).resolve())
            with server_archive.pack_lock(tx.root):
                tx.plan();size=3*1024**3;tx.plan_value['resources'][0]['bytes']=size
                with patch.object(server_driver.shutil,'disk_usage',return_value=SimpleNamespace(free=2*size+server_driver.RESERVE-1)),self.assertRaises(ValueError):tx.preflight(r)
                self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists())
    def test_requires_common_lease_from_plan_and_before_any_put(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,*rest=self.fixture(Path(d).resolve());puts=rest[-1]
            for call in (lambda:tx.plan(),lambda:tx.preflight(r),lambda:tx.complete(PROFILE)):
                with self.assertRaises(server_archive.ArchiveError):call()
            self.assertEqual(puts,[])
    def test_fixed_upstream_corrupt_cas_and_unverified_upload_fail_without_part(self):
        for case in ('receipt','corrupt','unverified'):
            with self.subTest(case=case),tempfile.TemporaryDirectory()as d:
                tx,r,*rest=self.fixture(Path(d).resolve());second=rest[3]
                with server_archive.pack_lock(tx.root):
                    tx.plan()
                    if case=='receipt':
                        r['resources'][0]['sha256']='0'*64
                        with self.assertRaises(ValueError):tx.preflight(r)
                    else:
                        tx.preflight(r);self.receive(tx,r,b'bad'if case=='corrupt'else second)
                        if case=='unverified':tx.upload=lambda *a,**k:{'ok':True,'sha256':'0'*64,'size':1}
                        with self.assertRaises(ValueError):tx.complete(PROFILE)
                    self.assertFalse((tx.scope/'part.json').exists());tx.close()
    def test_previous_snapshot_copy_preserves_source_ready_proofs(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,raw,m,first,second,objects,puts=self.fixture(Path(d).resolve());old='https://public.example.com/cnb/releases/'+'2'*16+'/dependencies'
            current=m['dependency_mirror']+'/a/1.tgz';objects.pop(current);objects[old+'/a/1.tgz']=first;tx.mirrors=[old];tx.previous_source={'dependency_mirror':old,'manifest_sha256':'3'*64,'lock_sha256':'4'*64}
            def copy(envelope,manifest_bytes,source_url,**kwargs):
                self.assertEqual(source_url,old+'/a/1.tgz');selected=remote_storage.select_subject(manifest_bytes,envelope['binding'],envelope['subject'],source_sha256=envelope['source_sha256'],source_size=envelope['source_size']);objects[selected['url']]=first
                return {'ok':True,'sha256':hashlib.sha256(first).hexdigest(),'size':len(first),'url':selected['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True,'server_side_copy':True}
            with server_archive.pack_lock(tx.root),patch.object(remote_storage,'copy_verified',side_effect=copy)as copied:
                tx.plan();tx.preflight(r);self.receive(tx,r,second);part=tx.complete(PROFILE)
            self.assertEqual(copied.call_count,1);catalog=json.loads(objects[part['raw_resources']['url']]);proof=catalog['objects'][0]['verification'];self.assertEqual(proof['source_ready_manifest_sha256'],'3'*64);self.assertEqual(proof['source_ready_lock_sha256'],'4'*64)
    def test_reused_cas_is_preserved_and_architecture_scope_stays_exact(self):
        with tempfile.TemporaryDirectory()as d:
            tx,r,raw,m,first,second,objects,puts=self.fixture(Path(d).resolve());self.receive(tx,r,second)
            with server_archive.pack_lock(tx.root):
                tx.plan();b=tx.preflight(r);self.assertEqual(b['incoming_bytes'],0);part=tx.complete(PROFILE);tx.close()
            self.assertEqual(len(part['artifacts']),2);self.assertTrue((tx.cache/'blobs/sha256'/hashlib.sha256(second).hexdigest()).exists())

    def test_arm_scope_and_all_reused_empty_transfer_receipt(self):
        for arch in ('amd64','arm64'):
            with self.subTest(arch=arch),tempfile.TemporaryDirectory()as d:
                root=Path(d).resolve();initial,r,raw,m,first,second,objects,puts=self.fixture(root)
                m['artifacts'][1]['architectures']=['arm64'];raw=json.dumps(m).encode()
                tx=server_driver.Resources(raw,arch,initial.context,home=root/'home',opener=initial.opener,storage_upload=initial.upload)
                receipt={'complete':True,'current_manifest_sha256':hashlib.sha256(raw).hexdigest(),'resources':[]}
                if arch=='arm64':receipt=fixtures.VerticalDependenciesTests().receipt(raw,m['artifacts'][1],second)
                with server_archive.pack_lock(tx.root):
                    tx.plan();b=tx.preflight(receipt)
                    if arch=='arm64':self.receive(tx,receipt,second)
                    part=tx.complete(PROFILE);tx.close()
                self.assertEqual(part['artifacts'],[m['artifacts'][0 if arch=='amd64'else 1]])
                self.assertEqual(len(part['resource_checks']),1)
                self.assertEqual(part['resource_checks'][0]['reused'],arch=='amd64')
                self.assertEqual(b['incoming_bytes'],0 if arch=='amd64'else len(second))

    def test_pending_sha_is_added_without_changing_original_sha512_or_metadata(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();initial,r,raw,m,first,second,objects,puts=self.fixture(root)
            item=m['artifacts'][1];item['sha256']='';item['checksum']='sha512:'+hashlib.sha512(second).hexdigest();raw=json.dumps(m).encode()
            tx=server_driver.Resources(raw,'amd64',initial.context,home=root/'home',opener=initial.opener,storage_upload=initial.upload)
            r=fixtures.VerticalDependenciesTests().receipt(raw,item,second)
            with server_archive.pack_lock(tx.root):
                tx.plan();tx.preflight(r);self.receive(tx,r,second);part=tx.complete(PROFILE);tx.close()
            expected=copy.deepcopy(item);expected['sha256']=hashlib.sha256(second).hexdigest()
            self.assertEqual(part['artifacts'][1],expected)
            self.assertEqual(json.loads(base64.b64decode(json.loads(objects[part['raw_resources']['url']])['base_manifest_payload']))['artifacts'][1]['sha256'],'')

if __name__=='__main__':unittest.main()

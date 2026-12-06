import base64,copy,hashlib,io,json,os,shutil,tempfile,unittest,subprocess,sys
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

import inventory
import namespace
import raw_fetch
import remote_storage
import server_archive
import server_driver
import ssh_receiver
from inventory_test import artifact,manifest


class Response(io.BytesIO):
    status=200
    def __init__(self,body):super().__init__(body);self.headers={'Content-Length':str(len(body))}


class VerticalDependenciesTests(unittest.TestCase):
    def fixture(self,root):
        first=b'existing public SDK';second=b'new public SDK'
        value=manifest(artifact('a/1.tgz',first),artifact('b/2.tgz',second));value.update(snapshot='1'*16,release='v0.0.1-release',dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        raw=json.dumps(value).encode();ctx={'release':value['release'],'snapshot':value['snapshot'],'run_id':'123456789','attempt':1,'source':'a'*40}
        home=root/'home';home.mkdir(mode=0o700);objects={value['dependency_mirror']+'/a/1.tgz':first};puts=[]
        def opener(request,timeout):
            if request.full_url not in objects:raise HTTPError(request.full_url,404,'missing',{},Response(b''))
            return Response(objects[request.full_url])
        def upload(envelope,manifest_bytes,verified_memfd_client_sha256,**kwargs):
            subject=remote_storage.select_subject(manifest_bytes,envelope['binding'],envelope['subject'],source_sha256=envelope['source_sha256'],source_size=envelope['source_size'])
            body=Path(envelope['source_path']).read_bytes();self.assertEqual(hashlib.sha256(body).hexdigest(),envelope['source_sha256'])
            if subject['url']not in objects:puts.append(subject['kind'])
            objects[subject['url']]=body
            return {'ok':True,'sha256':envelope['source_sha256'],'size':len(body),'url':subject['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
        tx=server_driver.Dependencies(raw,'amd64',ctx,home=home,opener=opener,storage_upload=upload)
        return raw,value,first,second,tx,objects,puts
    def test_real_vertical_existing_skip_missing_fetch_reserved_cas_put_archive_and_cleanup(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root)
            plan=tx.plan();self.assertEqual(plan['missing_count'],1)
            manifest_path=root/'manifest.json';manifest_path.write_bytes(raw);plan_path=root/'plan.json';plan_path.write_bytes(server_driver.canonical(plan)+b'\n')
            calls=[]
            def upstream(request,timeout):calls.append(request.full_url);self.assertEqual(request.full_url,value['artifacts'][1]['uri']);return Response(second)
            fetched=raw_fetch.fetch_server_missing(manifest_path,hashlib.sha256(raw).hexdigest(),plan_path,namespace.sha(plan_path),'amd64',[],root/'fetch',opener=upstream,reserve_bytes=0)
            self.assertEqual(len(calls),1);self.assertEqual(fetched['reuse_entries_fetched'],0)
            with server_archive.pack_lock(tx.root):
                preflight=tx.preflight(fetched);self.assertEqual(preflight['incoming_bytes'],len(second));self.assertEqual(preflight['maximum_parallel_files'],4)
                for row in fetched['transfer_manifest']['files']:
                    store=ssh_receiver.Store(tx.cache,reserve_bytes=0,reservation=preflight['reservation_id']);store.begin(row['sha256'],row['size'])
                    body=(root/'fetch'/row['path']).read_bytes();store.put(0,body,hashlib.sha256(body).hexdigest());store.finish();store.close()
                profile={'schema_version':1,'tos_config_b64':base64.b64encode(b'public-config').decode(),'tos_config_sha256':hashlib.sha256(b'public-config').hexdigest(),
                         'client_path':'/public-fixture-client','client_sha256':'2'*64,'verified_memfd_client_sha256':'2'*64,'tos_prefix':'tos://public-test/cnb'}
                part=tx.complete(profile)
            self.assertEqual(part['base_manifest_sha256'],hashlib.sha256(raw).hexdigest());self.assertEqual(len(part['artifacts']),2)
            self.assertEqual(puts,['raw','dependencies','resource_receipt']);self.assertIn('raw_resource_receipt',part)
            self.assertFalse((tx.cache/'blobs/sha256'/hashlib.sha256(second).hexdigest()).exists(),'only newly received verified-published unreferencedCAS is released')
            self.assertFalse((tx.scope/'cnb-packages-amd64.tar.gz').exists(),'verifieduploaded ownarchive released')
            tx.close();self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists())
    def receipt(self,raw,original,body):
        checksum=hashlib.sha256(body).hexdigest()
        return {'complete':True,'current_manifest_sha256':hashlib.sha256(raw).hexdigest(),'resources':[
            {'artifact':original,'sha256':checksum,'bytes':len(body),'upstream_uri':original['uri'],
             'upstream_checksums':inventory._checksums(original),'cas_path':'blobs/sha256/'+checksum}]}
    def test_fixed_upstream_sha_cannot_be_overwritten_by_matching_bad_receipt_and_cas(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root);tx.plan()
            bad=b'different consistent receipt and CAS';receipt=self.receipt(raw,value['artifacts'][1],bad)
            with server_archive.pack_lock(tx.root),self.assertRaises(ValueError):tx.preflight(receipt)
            self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists());self.assertEqual(puts,[])
    def test_common_lease_required_before_reservation_or_any_put(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root);tx.plan();receipt=self.receipt(raw,value['artifacts'][1],second)
            with self.assertRaises(server_archive.ArchiveError):tx.preflight(receipt)
            with self.assertRaises(server_archive.ArchiveError):tx.complete({})
            self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists());self.assertEqual(puts,[])
    def test_dead_prior_owner_marker_is_recovered_under_common_lease_and_prefix_is_reused(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root)
            body=b'B'*(ssh_receiver.CHUNK*2+17);value['artifacts'][1]['sha256']=hashlib.sha256(body).hexdigest();raw=json.dumps(value).encode()
            tx=server_driver.Dependencies(raw,'amd64',tx.context,home=root/'home',opener=tx.opener,storage_upload=tx.upload);tx.plan()
            receipt=self.receipt(raw,value['artifacts'][1],body)
            with server_archive.pack_lock(tx.root):
                initial=tx.preflight(receipt);store=ssh_receiver.Store(tx.cache,reserve_bytes=0,reservation=initial['reservation_id'])
                store.begin(hashlib.sha256(body).hexdigest(),len(body));store.put(0,body[:ssh_receiver.CHUNK],hashlib.sha256(body[:ssh_receiver.CHUNK]).hexdigest());store.close()
            stopped=subprocess.Popen([sys.executable,'-c','pass']);stopped.wait(timeout=5)
            marker=tx.root/'.cnb-transfer-reservation.json';prior=json.loads(marker.read_bytes());prior['owner_pid']=stopped.pid;marker.write_bytes(server_driver.canonical(prior)+b'\n');marker.chmod(0o600)
            context=copy.deepcopy(tx.context);context['attempt']=2
            resumed=server_driver.Dependencies(raw,'amd64',context,home=root/'home',opener=tx.opener,storage_upload=tx.upload);resumed.plan()
            with server_archive.pack_lock(resumed.root):
                budget=resumed.preflight(receipt);self.assertNotEqual(budget['reservation_id'],initial['reservation_id'])
                store=ssh_receiver.Store(resumed.cache,reserve_bytes=0,reservation=budget['reservation_id']);state=store.begin(hashlib.sha256(body).hexdigest(),len(body))
                self.assertEqual(state['offset'],ssh_receiver.CHUNK);self.assertEqual(state['prefix_sha256'],hashlib.sha256(body[:ssh_receiver.CHUNK]).hexdigest());store.close()
            self.assertEqual(puts,[])

    def test_partial_owned_temp_from_killed_writer_is_not_an_active_reservation(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root);tx.plan();receipt=self.receipt(raw,value['artifacts'][1],second)
            interrupted=tx.root/'.cnb-reservation-interrupted'
            program='import os; p='+repr(str(interrupted))+'; fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.write(fd,b"{");os._exit(9)'
            stopped=subprocess.run([sys.executable,'-c',program],capture_output=True,timeout=5);self.assertEqual(stopped.returncode,9)
            self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists())
            with server_archive.pack_lock(tx.root):
                result=tx.preflight(receipt)
                marker=tx.root/'.cnb-transfer-reservation.json'
                self.assertEqual(marker.stat().st_mode&0o777,0o600);self.assertEqual(json.loads(marker.read_bytes())['reservation_id'],result['reservation_id'])
                before=marker.read_bytes()
                with patch.object(server_driver.os,'fsync',side_effect=OSError('synthetic interrupted temp fsync')),self.assertRaises(OSError):tx.preflight(receipt)
                self.assertEqual(marker.read_bytes(),before)
            self.assertEqual(interrupted.read_bytes(),b'{');self.assertEqual(puts,[])

    def test_whole_plan_space_preflight_rejects_before_incoming_reservation(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();raw,value,first,second,tx,objects,puts=self.fixture(root);tx.plan()
            original=value['artifacts'][1];receipt={'complete':True,'current_manifest_sha256':hashlib.sha256(raw).hexdigest(),
                'resources':[{'artifact':original,'sha256':hashlib.sha256(second).hexdigest(),'bytes':len(second),'upstream_uri':original['uri'],
                    'upstream_checksums':inventory._checksums(original),'cas_path':'blobs/sha256/'+hashlib.sha256(second).hexdigest()}]}
            with server_archive.pack_lock(tx.root),patch.object(server_driver.shutil,'disk_usage',return_value=type('Disk',(),{'free':1})()),self.assertRaises(ValueError):tx.preflight(receipt)
            self.assertFalse((tx.root/'.cnb-transfer-reservation.json').exists());self.assertEqual(puts,[])

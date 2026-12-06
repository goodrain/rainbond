import hashlib,json,tempfile,unittest,copy
from pathlib import Path
from unittest.mock import patch

import inventory
import namespace
import remote_storage
import server_archive
import server_images
from inventory_test import manifest
from server_oci_test import fixture


class ServerImageTests(unittest.TestCase):
    def test_server_direct_fetch_only_original_allowed_domestic_repository_and_exact_digest(self):
        for domestic in(False,True):
            with self.subTest(domestic=domestic),tempfile.TemporaryDirectory()as temporary:
                root=Path(temporary).resolve();layout,original,blobs,kinds=fixture(root);images_manifest=copy.deepcopy(original)
                if domestic:images_manifest['images']['builder']=images_manifest['images']['builder'].replace('registry.invalid/public/builder','registry.cn-hangzhou.aliyuncs.com/goodrain/builder')
                home=root/'home';home.mkdir(mode=0o700);context={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
                shared,cache,task=namespace.paths(context,home);missing=next(digest for digest,kind in kinds.items()if kind=='data');rows=[]
                for path in layout.rglob('*'):
                    if not path.is_file():continue
                    body=path.read_bytes();digest=hashlib.sha256(body).hexdigest()
                    if 'sha256:'+digest!=missing:
                        target=cache/'blobs/sha256'/digest
                        if not target.exists():target.write_bytes(body)
                    if not path.name in{d[7:]for d in blobs if kinds[d]=='data'}:rows.append({'path':path.relative_to(layout).as_posix(),'sha256':digest,'size':len(body)})
                value=manifest();value.update(images_manifest,release=context['release'],snapshot=context['snapshot'],dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies');raw=json.dumps(value).encode();calls=[]
                class Fetcher:
                    def __init__(self,*args):pass
                    def stream(self,kind,reference,output,size):
                        calls.append(reference);output.write(blobs[missing]);return len(blobs[missing])
                tx=server_images.Images(raw,context,rows,home=home,crane=Path('/public-pinned-crane'),blob_sources={missing:'registry.cn-hangzhou.aliyuncs.com/goodrain/builder@'+missing})
                with server_archive.pack_lock(shared),patch.object(server_images.registry_metadata,'AnonymousCrane',Fetcher):
                    if domestic:
                        with patch.object(server_images.shutil,'disk_usage',return_value=type('Disk',(),{'free':1})()),self.assertRaises(ValueError):tx.plan()
                        self.assertEqual(calls,[]);self.assertFalse((cache/'blobs/sha256'/missing[7:]).exists())
                        values=iter((type('Disk',(),{'free':100*1024**3})(),type('Disk',(),{'free':1})()))
                        with patch.object(server_images.shutil,'disk_usage',side_effect=lambda path:next(values)),self.assertRaises(ValueError):tx.plan()
                        self.assertFalse((cache/'blobs/sha256'/missing[7:]).exists());self.assertFalse(list(tx.scope.glob('.domestic-crane-*')))
                        calls.clear()
                    plan=tx.plan()
                self.assertEqual(bool(calls),domestic)
                self.assertEqual(missing in plan['missing'],not domestic)
                if domestic:self.assertEqual(calls,['registry.cn-hangzhou.aliyuncs.com/goodrain/builder@'+missing])

    def test_explicit_full_graph_is_archived_onserver0400_published_and_ownarchive_released(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();layout,images_manifest,blobs,kinds=fixture(root);home=root/'home';home.mkdir(mode=0o700)
            context={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
            shared,cache,task=namespace.paths(context,home);rows=[]
            for path in layout.rglob('*'):
                if not path.is_file():continue
                body=path.read_bytes();digest=hashlib.sha256(body).hexdigest();target=cache/'blobs/sha256'/digest
                if not target.exists():target.write_bytes(body)
                if not path.name in {d[7:]for d in blobs if kinds[d]=='data'}:rows.append({'path':path.relative_to(layout).as_posix(),'sha256':digest,'size':len(body)})
            value=manifest();value.update(images_manifest,release=context['release'],snapshot=context['snapshot'],dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
            raw=json.dumps(value).encode();seen=[]
            def upload(envelope,manifest_bytes,**kwargs):
                target=remote_storage.select_subject(manifest_bytes,envelope['binding'],envelope['subject'],source_sha256=envelope['source_sha256'],source_size=envelope['source_size'])
                path=Path(envelope['source_path']);self.assertEqual(path.stat().st_mode&0o777,0o400);seen.append(path.read_bytes())
                return {'ok':True,'sha256':envelope['source_sha256'],'size':envelope['source_size'],'url':target['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
            wrong=copy.deepcopy(context);wrong['snapshot']='2'*16
            with self.assertRaises(ValueError):server_images.Images(raw,wrong,rows,home=home,storage_upload=upload)
            tx=server_images.Images(raw,context,rows,home=home,storage_upload=upload)
            with server_archive.pack_lock(shared):
                plan=tx.plan();self.assertTrue(plan['complete']);tx.preflight({'schema_version':1,'files':[]})
                result=tx.complete({'schema_version':1,'tos_config_b64':'public-fixture','tos_config_sha256':'2'*64,'client_path':'/public-client','client_sha256':'3'*64,'verified_memfd_client_sha256':'3'*64,'tos_prefix':'tos://public-test/cnb'})
            self.assertEqual(result['base_manifest_sha256'],hashlib.sha256(raw).hexdigest());self.assertEqual(result['artifacts'],[])
            self.assertEqual(hashlib.sha256(seen[0]).hexdigest(),result['package']['sha256']);self.assertFalse((tx.scope/'cnb-images-all.tar.gz').exists())
            self.assertTrue(all((cache/'blobs/sha256'/digest[7:]).exists()for digest in blobs))

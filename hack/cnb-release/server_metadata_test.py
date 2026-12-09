import hashlib,json,tempfile,unittest,copy
from pathlib import Path
from unittest.mock import patch

import namespace
import remote_storage
import server_archive
import server_metadata
from inventory_test import artifact,manifest


class ReadyMetadataTests(unittest.TestCase):
    def test_exact_original_ready_bytes_and83byte_sidecar_are_published_under_commonlease(self):
        with tempfile.TemporaryDirectory()as temporary:
            home=Path(temporary).resolve();context={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
            value=manifest(artifact('sdk/file.tgz',b'publicSDK'));value.update(release=context['release'],snapshot=context['snapshot'],smoke_architectures=['amd64','arm64'],dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies',packages=[])
            for kind,arch in(('dependencies','amd64'),('dependencies','arm64'),('images','all')):value['packages'].append({'kind':kind,'architecture':arch})
            raw=json.dumps(value,indent=2).encode()+b'\n';seen=[]
            def upload(envelope,manifest_bytes,**kwargs):
                self.assertEqual(manifest_bytes,raw)
                selected=remote_storage.select_subject(manifest_bytes,envelope['binding'],envelope['subject'],source_sha256=envelope['source_sha256'],source_size=envelope['source_size'])
                body=Path(envelope['source_path']).read_bytes();seen.append((selected['name'],body))
                return {'ok':True,'sha256':hashlib.sha256(body).hexdigest(),'size':len(body),'url':selected['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
            with patch.object(server_metadata.buildkit_proof,'verify_ready'):
                wrong=copy.deepcopy(context);wrong['release']='v0.0.2-release'
                with self.assertRaises(ValueError):server_metadata.Metadata(raw,wrong,home=home,storage_upload=upload)
                tx=server_metadata.Metadata(raw,context,home=home,storage_upload=upload)
                with server_archive.pack_lock(tx.root):
                    result=tx.complete({'schema_version':1,'tos_config_b64':'fixture','tos_config_sha256':'2'*64,'client_path':'/public-client','client_sha256':'3'*64,'verified_memfd_client_sha256':'3'*64,'tos_prefix':'tos://public-test/cnb'})
            self.assertTrue(result['whole_object_verified']);self.assertEqual(seen[0],('cnb-release.json',raw))
            self.assertEqual(seen[1],('cnb-release.json.sha256',(hashlib.sha256(raw).hexdigest()+'  cnb-release.json\n').encode()))

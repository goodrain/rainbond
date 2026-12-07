import hashlib,io,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import namespace,offline_set,offline_server_session
import server_offline_continuation_test as fixture


class SessionTests(unittest.TestCase):
    def test_real_stdio_ready_plan_common_reservation_quit_without_credentials(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();values=fixture.OfflineTransactionTests().fixture(root)
            home,owned,cache,graph,missing,runtime_sha,runtime,job,builder=values
            cnb=job['cnb'];published=job['published'];metadata={'path':str(root/'metadata-record.json'),'sha256':''}
            Path(metadata['path']).write_bytes(b'{"fixture_only":true}');metadata['sha256']=offline_set.sha(metadata['path'])
            descriptor={'path':str(root/'descriptor.json'),'sha256':''};Path(descriptor['path']).write_bytes(b'{"fixture_only":true}');descriptor['sha256']=offline_set.sha(descriptor['path'])
            for item in(cnb,published,metadata,descriptor):
                target=cache/'blobs/sha256'/item['sha256']
                if not target.exists():target.write_bytes(Path(item['path']).read_bytes())
            sealed={'kind':'metadata','context':job['context'],'platform_tag':graph['published_value']['tag'],'cnb':cnb,'published':published,
                'descriptor':descriptor,'metadata':{'native-acceptance.json':metadata},'metadata_files':[],'runtime_inputs':[]}
            raw=namespace.canonical(sealed);digest=hashlib.sha256(raw).hexdigest();(cache/'blobs/sha256'/digest).write_bytes(raw)
            initial={'context':job['context'],'job_sha256':digest,'client_sha256':'a'*64,'tos_prefix':'tos://buildpack/cnb'}
            requests=io.BytesIO(b'{"operation":"plan"}\n{"operation":"reserve","receipt":{"schema_version":1,"files":[]}}\n{"operation":"quit"}\n');out=io.BytesIO()
            with patch.object(Path,'home',return_value=home):self.assertEqual(offline_server_session.serve(initial,requests,out),0)
            frames=[json.loads(line)for line in out.getvalue().splitlines()]
            self.assertEqual(frames[0]['kind'],'offline-set');self.assertEqual([x['operation']for x in frames[1:]],['plan','reserve','quit'])
            self.assertFalse((owned/'.cnb-transfer-reservation.json').exists())


if __name__=='__main__':unittest.main()

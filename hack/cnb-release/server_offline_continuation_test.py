"""Real tiny19 OCI/zstd + two bootstrap files; only external publication is injected."""
import base64,copy,hashlib,json,shutil,tempfile,unittest
from pathlib import Path
import namespace,server_archive,server_controller,offline_set,offline_storage,platform_oci_cache
import platform_oci_cache_test as graphs
import offline_set_test as bootstraps
from server_offline_continuation import OfflineSet


def raw(value):return offline_set.canonical(value)+b'\n'
def sha(body):return hashlib.sha256(body).hexdigest()
def write(path,value):
    body=value if isinstance(value,bytes)else raw(value);path.write_bytes(body)
    return {'path':str(path),'sha256':sha(body)}


class OfflineTransactionTests(unittest.TestCase):
    def fixture(self,root):
        home=root/'home';home.mkdir(mode=0o700)
        context={'release':'v0.0.0-release','snapshot':'6d76cd1fd77dcac7','run_id':'123','attempt':1,'source':'a'*40}
        owned,cache,task=namespace.paths(context,home)
        graph_root=root/'graph';graph_root.mkdir();graph=graphs.graph_fixture(graph_root)
        cnb=json.loads(Path(graph['cnb']['path']).read_bytes());original=copy.deepcopy(cnb);original.update(packages=[],lock_sha256='8'*64)
        original_raw=raw(original);cnb['lock_sha256']='8'*64
        prefix='https://buildpack.rainbond.com/cnb/releases/'+cnb['snapshot']+'/packages/'
        for row in cnb['packages']:row.update(size=100,url=prefix+row['sha256']+'/'+row['name'])
        cnb['offline_continuation']={'schema_version':1,'kind':'append-only-offline-cnb-projection','original_online_manifest_sha256':sha(original_raw),
            'original_online_manifest_payload':base64.b64encode(original_raw).decode(),'original_lock_sha256':'8'*64,
            'original_platform_provenance_sha256':'9'*64,'online_descriptor_unchanged':True,'dependencies_reselected':False,'cnb_part_associations':[{}, {}, {}],'input_contract_mode':'test'}
        cnb_item=write(graph_root/'projected.json',cnb)
        pub=graph['published_value'];pub['cnb_manifest_sha256']=sha(original_raw);published=write(graph_root/'view.json',pub)
        metadata=root/'metadata'
        def fetch(kind,reference,limit):
            digest=reference.split('@')[-1]
            return (graph['manifests']if kind=='manifest'else graph['configs'])[digest]
        platform_oci_cache.fetch_metadata(published,cnb_item,metadata,fetch)
        # Keep one original layer and one public runtime input missing initially.
        missing=next(d for d in graph['blobs']if d not in graph['manifests']and d not in graph['configs'])
        for digest,body in graph['blobs'].items():
            if digest!=missing:(cache/'blobs/sha256'/digest[7:]).write_bytes(body)
        runtime=b'public runtime fixture';runtime_sha=sha(runtime)
        tool=Path(shutil.which('zstd')).resolve();specs={}
        for arch in('amd64','arm64'):
            stage=root/arch;stage.mkdir();values=bootstraps.fixture(stage,arch);sdk=json.loads(Path(values[4][0]['path']).read_bytes())
            sdk['cnb_manifest_sha256']=cnb_item['sha256'];sdk['platform_provenance_sha256']=published['sha256'];item=write(stage/'bound-sdk.json',sdk)
            specs[arch]={'local_assets':values[3],'sdk_proof':item,'sdk_remote_assets':[
                {**{k:v for k,v in a.items()if k!='upstream_uri'},'source_proof_sha256':item['sha256']}for a in sdk['assets']]}
        job={'context':context,'cnb':cnb_item,'published':published,'platform_metadata':str(metadata),'cache':str(cache),
            'platform_archive_limit':1024**2,'bootstrap_limit':1024**2,'compressor':{'path':str(tool),'sha256':offline_set.sha(tool)},
            'sdk_checker':{'path':'not-executed-by-this-injection','sha256':'a'*64},'roi_source_commit':'d'*40,'architectures':specs,
            'runtime_inputs':[{'sha256':runtime_sha,'size':len(runtime)}],
            'continuation':{'descriptor_base':{'schema_version':1,'kind':'rainbond-offline-continuation','release':cnb['release'],
                'snapshot':cnb['snapshot'],'original_online_manifest_sha256':sha(original_raw),'original_lock_sha256':'8'*64,'platform_provenance_sha256':'9'*64}}}
        def bootstrap(pub_item,cnb_item,remote,local,commit,work,*,source_proofs,**kw):
            plan=json.loads(Path(source_proofs[0]['path']).read_bytes())['sdk_plan']
            return offline_set.prepare(pub_item,cnb_item,remote,local,commit,work,source_proofs=source_proofs,original_sdk_plan=plan)
        return home,owned,cache,graph,missing,runtime_sha,runtime,job,bootstrap

    @unittest.skipUnless(shutil.which('zstd'),'real local zstd required')
    def test_common_lease_real19_archive_two_bootstraps_metadata_and_owned_cleanup(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();home,owned,cache,graph,missing,runtime_sha,runtime,job,bootstrap=self.fixture(root)
            calls=[];bodies={};tx=None
            def publish(kind,arch,path,proof):
                document=tx.metadata_catalog_bytes if kind=='metadata'else tx.document_bytes
                binding={'document_sha256':sha(document),'cnb_manifest_sha256':tx.cnb['sha256'],'platform_provenance_sha256':tx.published['sha256'],
                    'snapshot':tx.cnb_value['snapshot'],'platform_tag':tx.tag}
                selector={'kind':kind}
                if kind=='bootstrap':selector['architecture']=arch
                if kind=='metadata':selector['name']=arch
                body=path.read_bytes();selected=offline_storage.select_subject(document,offline_set.read_fixed(tx.cnb),offline_set.read_fixed(tx.published),binding,selector,source_sha256=sha(body),source_size=len(body))
                calls.append((kind,arch));bodies[selected['url']]=body
                return {'sha256':sha(body),'size':len(body),'url':selected['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
            with server_archive.pack_lock(owned):
                tx=OfflineSet(job,home=home,publisher=publish,bootstrap_builder=bootstrap)
                plan=tx.plan();self.assertEqual({r['digest'][7:]for r in plan['missing']},{missing[7:],runtime_sha})
                receipt={'schema_version':1,'files':[{'path':'blobs/sha256/'+r['digest'][7:],'sha256':r['digest'][7:],'size':r['size']}for r in plan['missing']]}
                budget=tx.preflight(receipt);self.assertEqual(set(budget['files']),{missing[7:],runtime_sha})
                with self.assertRaises(ValueError):tx.complete()
                (cache/'blobs/sha256'/missing[7:]).write_bytes(graph['blobs'][missing]);(cache/'blobs/sha256'/runtime_sha).write_bytes(runtime)
                result=tx.complete();self.assertFalse(result['ready'])
                descriptor=json.loads(bodies[result['metadata']['offline-continuation.json']['url']])
                self.assertEqual(descriptor['platform_provenance_sha256'],'9'*64);self.assertFalse(descriptor['ready'])
                self.assertEqual(len(descriptor['platform_artifacts']),2)
                self.assertEqual(calls[:3],[('platform_images','all'),('bootstrap','amd64'),('bootstrap','arm64')])
                self.assertFalse((tx.scope/platform_oci_cache.NAME).exists())
                self.assertTrue((cache/'blobs/sha256'/missing[7:]).is_file())
                tx.close();self.assertFalse((owned/'.cnb-transfer-reservation.json').exists())


if __name__=='__main__':unittest.main()

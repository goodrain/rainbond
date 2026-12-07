"""Actual native full-folder ROI/OCI/Helm consumption of one immutable descriptor."""
import argparse,base64,gzip,hashlib,io,json,os,shutil,subprocess
from pathlib import Path
from urllib.request import Request
import continuation_contract as c
import roi_authority
import offline_wire
import offline_continuation as projection
import offline_inputs,offline_set,platform_test_bundle,remote_storage_ranges,verify_offline_set


class Response:
    def __init__(self,body,url):self.body=body;self.url=url;self.status=200;self.headers=body.headers
    def __enter__(self):self.body.__enter__();return self
    def __exit__(self,*args):return self.body.__exit__(*args)
    def geturl(self):return self.url
    def read(self,size=-1):return self.body.read(size)


def consume(descriptor_ref,architecture,work,*,resolver=None,range_opener=None,runner=subprocess.run):
    c.validate_ref(descriptor_ref);c.require(descriptor_ref['kind']=='https')
    root=Path(work).absolute();c.require(not root.exists()and not any(p.is_symlink()for p in(root,*root.parents)))
    root.mkdir(mode=0o700);resolver=resolver or offline_inputs.Resolver(root/'metadata',{})
    descriptor_raw=resolver.read(descriptor_ref);descriptor=json.loads(descriptor_raw)
    c.require(descriptor.get('schema_version')==1 and descriptor.get('kind')=='rainbond-offline-continuation'
        and descriptor.get('ready')is False and descriptor.get('online_mutated')is False)
    def ref(value):return {'kind':'https',**value}
    cnb_ref=ref(descriptor['offline_cnb']);view_ref=ref(descriptor['platform_view']);document_ref=ref(descriptor['offline_set'])
    cnb_raw=resolver.read(cnb_ref);view_raw=resolver.read(view_ref);document_raw=resolver.read(document_ref)
    cnb=json.loads(cnb_raw);view=json.loads(view_raw);document=json.loads(document_raw)
    original=projection.verify_projection(cnb)
    c.require(hashlib.sha256(original).hexdigest()==descriptor['original_online_manifest_sha256']
        and cnb['offline_continuation']['original_lock_sha256']==descriptor['original_lock_sha256']
        and cnb['offline_continuation']['original_platform_provenance_sha256']==descriptor['platform_provenance_sha256'])
    platform_test_bundle.verify_contract(view,cnb,cnb_ref['sha256'])
    bodies={document_ref['url']:document_raw,cnb_ref['url']:cnb_raw}
    bootstrap=document['artifacts']['bootstraps'][architecture]
    bootstrap_url=__import__('offline_delivery').asset_url(bootstrap,document['snapshot'])
    sizes={bootstrap_url:bootstrap['bytes']}
    def ranged(url,size):
        return remote_storage_ranges.open_public(Request(url),max_bytes=size,expected_size=size,opener=range_opener)
    def opener(request,timeout):
        url=request.full_url
        if url in bodies:
            body=io.BytesIO(bodies[url]);body.headers={'Content-Length':str(len(bodies[url]))};return Response(body,url)
        c.require(url in sizes);return Response(ranged(url,sizes[url]),url)
    def download_assets(folder,assets):
        for row in assets:
            target=folder/row['name'];offline_set.name(row['name'])
            c.require(not target.is_symlink()and not any(p.is_symlink()for p in target.parents))
            if not target.exists():
                c.require(set(row)>={'url'});target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                h=hashlib.sha256();count=0
                with ranged(row['url'],row['bytes'])as source,target.open('xb')as output:
                    while True:
                        body=source.read(1024**2)
                        if not body:break
                        count+=len(body);c.require(count<=row['bytes']);output.write(body);h.update(body)
                c.require(count==row['bytes']and h.hexdigest()==row['sha256'])
            c.require(target.stat().st_size==row['bytes']and offline_set.sha(target)==row['sha256'],'complete native asset bytes differ')
    # The fixed bootstrap catalog carries every original URL and complete hash.
    inputs={'document_url':document_ref['url'],'document_sha256':document_ref['sha256'],
        'cnb_manifest_url':cnb_ref['url'],'cnb_manifest_sha256':cnb_ref['sha256'],
        'published_payload':base64.b64encode(gzip.compress(view_raw,mtime=0)).decode(),'published_sha256':view_ref['sha256']}
    def fetch(folder,assets):
        record=json.loads((folder/'test-bundle.json').read_bytes())
        remote=record.get('remote_assets')
        c.require(isinstance(remote,list),'fixed bootstrap remote asset catalog absent')
        urls={r['name']:r['url']for r in remote}
        download_assets(folder,[dict(row,url=urls[row['name']])if row['name']in urls else row for row in assets])
    source_receipt=verify_offline_set.run(inputs,architecture,root/'native',opener=opener,runner=runner,asset_downloader=fetch)
    folder=root/'native/folder'/(document['platform_tag']+'-'+architecture)
    environment={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'LANG':'C','LC_ALL':'C','HOME':str(root)}
    done=runner([str(folder/'roi'),'--help'],cwd=folder,env=environment,capture_output=True,timeout=60)
    c.require(done.returncode==0,'original native ROI binary did not execute')
    expected={r['image'].split('@')[0]:dict(r,_exact_two=role in platform_test_bundle.FRESH and view.get('kind')!='rainbond-offline-platform-view')
        for role,r in{**view['images'],**view['baseline_images']}.items()}
    platform_test_bundle.verify_oci_archive(folder/'offline-packages'/('rainbond-images-'+architecture+'.tar.zst'),expected,architecture)
    helm=json.loads((root/'native/helm-render.json').read_bytes())
    c.require(helm.get('actual_helm_sdk_render')is True and helm.get('all_image_pull_policy_never')is True)
    pins={r['image']for r in expected.values()};tags=set(expected)
    c.require(all(image in pins or all(part in tags for part in roi_authority.expand_image_spec(image))for image in helm['images']),
        'actual Helm selected an uncached image')
    sdk_charts={}
    if descriptor.get('baseline_selection'):
        baseline=json.loads(resolver.read(ref(descriptor['baseline_selection'])))
        for name,asset in baseline.get('sdk_chart_assets',{}).items():
            chart=folder/'offline-packages'/name;c.require(offline_set.sha(chart)==asset['sha256']and chart.stat().st_size==asset['size'])
            output=root/(name+'-native-helm.json')
            done=runner([str(folder/'render-check'),'--inventory',str(chart),cnb['release'],str(output)],cwd=folder,env=environment,capture_output=True,timeout=120)
            c.require(done.returncode==0);actual=json.loads(output.read_bytes());wanted=baseline['actual_sdk_helm_inventories'][name]['images']
            c.require(actual.get('actual_helm_sdk_render')is True and actual['images']==wanted)
            sdk_charts[name]=actual
    receipt={**source_receipt,'kind':'rainbond-offline-native-consumer','offline_continuation_sha256':descriptor_ref['sha256'],
        'original_online_manifest_sha256':descriptor['original_online_manifest_sha256'],'original_lock_sha256':descriptor['original_lock_sha256'],
        'platform_provenance_sha256':descriptor['platform_provenance_sha256'],'platform_view_sha256':view_ref['sha256'],
        'original_roi_binary_help_executed':True,'platform19_graph_verified':True,'actual_sdk_helm_inventories':sdk_charts,
        'source_native_receipt_sha256':hashlib.sha256((root/'native/native-acceptance.json').read_bytes()).hexdigest(),
        'fixture_only':descriptor.get('fixture_only',False),'execution_test_only':True,
        'platform_deployed':False,'formal_release':False}
    (root/'native-consumer.json').write_bytes(offline_set.canonical(receipt)+b'\n');return receipt


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--descriptor-ref',required=True);p.add_argument('--architecture',choices=c.ARCHES,required=True)
    p.add_argument('--work-dir',required=True);p.add_argument('--output',required=True);a=p.parse_args()
    value=consume(offline_wire.decode_ref(a.descriptor_ref),a.architecture,a.work_dir);Path(a.output).write_bytes(offline_set.canonical(value)+b'\n')


if __name__=='__main__':main()

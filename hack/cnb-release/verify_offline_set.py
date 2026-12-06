#!/usr/bin/env python3
"""Public-only post-upload native acceptance of one complete offline folder."""
import argparse
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import urllib.request

import offline_set as bundle
import offline_delivery as delivery
import offline_storage as storage

MAX_META=8*1024**2


def require(ok):
    if not ok:raise ValueError('public offline-set native acceptance failed')


def download(url,expected,destination,limit,*,size=None,opener=None):
    bundle.https(url);destination=Path(destination).absolute()
    require(not destination.exists()and not any(p.is_symlink()for p in(destination,*destination.parents)))
    h=hashlib.sha256();count=0
    try:
        with (opener or urllib.request.urlopen)(urllib.request.Request(url,headers={'Accept-Encoding':'identity'}),timeout=120)as response,destination.open('xb')as output:
            bundle.https(response.geturl());require(response.status==200)
            while True:
                data=response.read(1024**2)
                if not data:break
                count+=len(data);require(count<=limit)
                output.write(data);h.update(data)
        require(h.hexdigest()==expected and (size is None or size==count))
        return {'path':str(destination),'sha256':expected}
    except BaseException:
        destination.unlink(missing_ok=True)
        raise ValueError('bounded public offline-set bytes differ')from None


def run(inputs,architecture,work_dir,*,opener=None,runner=None,continuation=None,asset_downloader=None):
    require(set(inputs)=={'document_url','document_sha256','cnb_manifest_url','cnb_manifest_sha256','published_payload','published_sha256'}
            and all(isinstance(v,str)and v for v in inputs.values()))
    actual={'x86_64':'amd64','amd64':'amd64','aarch64':'arm64','arm64':'arm64'}.get(platform.machine().lower())
    require(platform.system()=='Linux'and architecture==actual and architecture in bundle.legacy.ARCHES)
    root=Path(work_dir).absolute();require(not root.exists()and not any(p.is_symlink()for p in(root,*root.parents)))
    root.mkdir(mode=0o700)
    encoded=inputs['published_payload'];require(len(encoded)<=512*1024)
    with gzip.GzipFile(fileobj=__import__('io').BytesIO(base64.b64decode(encoded,validate=True)))as stream:
        published_raw=stream.read(MAX_META+1);require(len(published_raw)<=MAX_META and not stream.read(1))
    require(hashlib.sha256(published_raw).hexdigest()==inputs['published_sha256'])
    published=json.loads(published_raw);(root/'published.json').write_bytes(published_raw)
    doc_item=download(inputs['document_url'],inputs['document_sha256'],root/'offline-set.json',MAX_META,opener=opener)
    cnb_item=download(inputs['cnb_manifest_url'],inputs['cnb_manifest_sha256'],root/'cnb-release.json',MAX_META,opener=opener)
    document_raw=(root/'offline-set.json').read_bytes();cnb_raw=(root/'cnb-release.json').read_bytes();value=json.loads(document_raw)
    binding={'document_sha256':doc_item['sha256'],'cnb_manifest_sha256':cnb_item['sha256'],'platform_provenance_sha256':inputs['published_sha256'],
             'snapshot':value['snapshot'],'platform_tag':value['platform_tag']}
    record=value['artifacts']['bootstraps'][architecture]
    selected=storage.select_subject(document_raw,cnb_raw,published_raw,binding,{'kind':'bootstrap','architecture':architecture},source_sha256=record['sha256'],source_size=record['bytes'])
    bootstrap=download(selected['url'],record['sha256'],root/'bootstrap.tar.gz',256*1024**2,size=record['bytes'],opener=opener)
    folder=delivery.extract_bootstrap(bootstrap['path'],value,architecture,root/'folder')
    require((folder/'platform-images.json').read_bytes()==published_raw and (folder/'render-check').is_file())
    assets=json.loads((folder/'test-bundle.json').read_bytes())['assets']
    require(all(type(row.get('bytes'))is int and row['bytes']>=0 for row in assets))
    required_bytes=sum(row['bytes']for row in assets)
    free_bytes=shutil.disk_usage(root).free
    require(free_bytes>=required_bytes+3*1024**3)
    script=folder/'download-assets.sh'
    environment={'PATH':'/usr/bin:/bin','LANG':'C','LC_ALL':'C','HOME':str(root)}
    try:
        if asset_downloader is None:
            done=(runner or subprocess.run)(['sh',str(script)],cwd=folder,env=environment,capture_output=True,timeout=18000)
        else:
            asset_downloader(folder,assets)
            done=(runner or subprocess.run)([str(folder/'verify-cnb'),'--bundle',str(folder)],cwd=folder,env=environment,capture_output=True,timeout=18000)
        require(done.returncode==0)
        if (folder/'render-check').exists():
            done=(runner or subprocess.run)([str(folder/'render-check'),str(folder/'offline-packages/rainbond.tgz'),json.loads(cnb_raw)['release'],str(root/'helm-render.json')],
                cwd=folder,env=environment,capture_output=True,timeout=120)
            require(done.returncode==0)
    except BaseException:raise ValueError('original native offline-folder or Helm acceptance failed')from None
    receipt={'schema_version':1,'test_only':value['test_only'],'architecture':architecture,'platform_tag':value['platform_tag'],
             'document_sha256':doc_item['sha256'],'cnb_manifest_sha256':cnb_item['sha256'],'platform_provenance_sha256':inputs['published_sha256'],
             'bootstrap_sha256':record['sha256'],'actual_free_bytes_before_download':free_bytes,'complete_input_bytes':required_bytes,'original_native_roi_verifier_executed':True,
             'all_assets_sha256_verified':True,'original_cnb_selected_packages_verified':True,
             'actual_helm_render':(folder/'render-check').exists(),'sdk_packages_rebuilt':False,'platform_deployed':False}
    if continuation is not None:
        import offline_continuation
        body,expected=continuation;require(hashlib.sha256(body).hexdigest()==expected)
        link=json.loads(body);require(link['offline_set']['sha256']==doc_item['sha256']and link['offline_cnb']['sha256']==cnb_item['sha256']and link['platform_provenance_sha256']==inputs['published_sha256'])
        original=offline_continuation.verify_projection(json.loads(cnb_raw));require(hashlib.sha256(original).hexdigest()==link['original_online_manifest_sha256'])
        receipt.update(offline_continuation_sha256=expected,original_online_manifest_sha256=link['original_online_manifest_sha256'])
    (root/'native-acceptance.json').write_bytes(bundle.canonical(receipt)+b'\n')
    return receipt


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs',required=True);parser.add_argument('--architecture',choices=bundle.legacy.ARCHES,required=True);parser.add_argument('--work-dir',required=True)
    args=parser.parse_args()
    try:
        receipt=run(json.loads(Path(args.inputs).read_bytes()),args.architecture,args.work_dir)
        raw=bundle.canonical(receipt)+b'\n'
        summary=os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary,'a')as output:output.write('CNB-OFFLINE-NATIVE-ACCEPTANCE-SHA256: '+hashlib.sha256(raw).hexdigest()+'\n\n```text\nCNB-OFFLINE-NATIVE-ACCEPTANCE-PAYLOAD: '+base64.b64encode(gzip.compress(raw,mtime=0)).decode()+'\n```\n')
        print(json.dumps(receipt,sort_keys=True));return 0
    except BaseException:
        print('{"stage":"offline_native_acceptance_failed","exit_code":2}');return 2


if __name__=='__main__':raise SystemExit(main())

#!/usr/bin/env python3
"""Resolve only original ROI-listed existing cloud SDK URLs; hash streams, never repack."""
import copy
import hashlib
import re
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import urlsplit

import offline_set as bundle
import remote_storage_ranges

CLOUD_HOSTS=frozenset(('pkg.rainbond.com','chart.rainbond.com','buildpack.rainbond.com','rainbond-pkg.tos-cn-beijing.volces.com'))
MAX_SOURCE=128*1024**3


def require(ok):
    if not ok:raise ValueError('original cloud SDK source or whole checksum verification failed')


def resolve(original_sdk_plan,architecture,roi_source_commit,native_verifier_sha256,cnb_manifest_sha256,platform_provenance_sha256,*,opener=None,repairs=None):
    require(architecture in('amd64','arm64')and re.fullmatch('[a-f0-9]{40}',roi_source_commit)
        and all(re.fullmatch('[a-f0-9]{64}',value)for value in(native_verifier_sha256,cnb_manifest_sha256,platform_provenance_sha256))
        and isinstance(original_sdk_plan,list)and original_sdk_plan)
    packages={}
    for package in original_sdk_plan:
        require(isinstance(package,dict)and isinstance(package.get('Name'),str)
            and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*',package['Name'])and '..'not in package['Name']
            and not package['Name'].startswith('cnb-')and isinstance(package.get('URLs'),list)and package['URLs']
            and type(package.get('Required'))is bool and package['Name']not in packages)
        for url in package['URLs']:bundle.https(url)
        expected=package.get('SHA256','');require(not expected or re.fullmatch('[a-f0-9]{64}',expected))
        packages[package['Name']]=package
    open_source=opener or (lambda request,timeout:remote_storage_ranges.open_public(request,timeout=timeout,max_bytes=MAX_SOURCE))
    cache={};assets=[];missing=[];checksum_values={};repair_candidates={};repairs=repairs or{}
    require(isinstance(repairs,dict)and set(repairs)<=set(packages))
    # The original checksum text is small and is read before its listed binaries.
    ordered=sorted(packages,key=lambda name:(not name.startswith('sha256sum-'),name))
    for name in ordered:
        package=packages[name];selected=None
        repair=repairs.get(name)
        if repair is not None:
            import calico_repair
            check=next((r for r in assets if r['name']=='offline-packages/sha256sum-'+architecture+'.txt'),None)
            require(check is not None)
            calico_repair.validate(repair,package,actual_checksum_asset=check)
            require(checksum_values.get(name)==repair['source']['sha256'])
        for url in([repair['mirror']['url']]if repair is not None else package['URLs']):
            if urlsplit(url).hostname not in CLOUD_HOSTS:continue
            try:
                if url not in cache:
                    digest=hashlib.sha256();size=0;small=bytearray();started=time.monotonic()
                    with open_source(Request(url,headers={'Accept-Encoding':'identity'}),timeout=120)as response:
                        actual_url=response.geturl()if hasattr(response,'geturl')else url
                        bundle.https(actual_url);require(urlsplit(actual_url).hostname in CLOUD_HOSTS and response.status==200)
                        declared=response.headers.get('Content-Length');require(declared is None or declared.isdigit())
                        require(response.headers.get('Content-Encoding','identity')=='identity')
                        while True:
                            require(time.monotonic()-started<3600)
                            data=response.read(1024**2)
                            if not data:break
                            size+=len(data);require(size<=MAX_SOURCE);digest.update(data)
                            if name.startswith('sha256sum-'):
                                small.extend(data);require(len(small)<=4*1024**2)
                        require(size>0 and(declared is None or size==int(declared)))
                    cache[url]={'sha256':digest.hexdigest(),'bytes':size,'checksum_text':bytes(small)}
                selected={**cache[url],'url':url};break
            except HTTPError as error:
                if error.code!=404:raise ValueError('cloud SDK object is not an explicit missing key')from None
                error.close()
            except BaseException:raise ValueError('bounded original cloud SDK read failed')from None
        if selected is None:
            item=copy.deepcopy(package)
            if not item.get('SHA256')and checksum_values.get(name):item['resolved_sha256']=checksum_values[name]
            missing.append(item);continue
        expected=package.get('SHA256')or checksum_values.get(name)
        if name=='rke2-images-calico.linux-'+architecture+'.tar.zst':
            require(bool(expected))
        if expected and selected['sha256']!=expected:
            # Known ROI Calico mirrors may contain different bytes under the
            # original versioned name. Never promote their observed digest.
            if repair is None and name=='rke2-images-calico.linux-'+architecture+'.tar.zst':
                import calico_repair
                checksum_name='sha256sum-'+architecture+'.txt'
                check=next((r for r in assets if r['name']=='offline-packages/'+checksum_name),None)
                require(check is not None and check['url']in cache)
                text=cache[check['url']]['checksum_text'].decode('ascii')
                evidence={'url':check['upstream_uri'],'sha256':check['sha256'],'bytes':check['bytes'],'text':text}
                candidate=calico_repair.candidate(package,architecture,evidence,{'sha256':selected['sha256'],'bytes':selected['bytes']},original_uri=selected['url'])
                item=copy.deepcopy(package);item['resolved_sha256']=expected;item['repair_candidate']=candidate
                missing.append(item);repair_candidates[name]=candidate;continue
            require(False)
        if name.startswith('sha256sum-'):
            for line in selected['checksum_text'].decode('ascii').splitlines():
                if not line.strip():continue
                match=re.fullmatch(r'([a-fA-F0-9]{64})\s+\*?([A-Za-z0-9][A-Za-z0-9_.-]*)',line)
                require(match is not None and '..'not in match[2])
                old=checksum_values.setdefault(match[2],match[1].lower());require(old==match[1].lower())
        if repair is not None:require(selected['bytes']==repair['source']['bytes'])
        assets.append({'name':'offline-packages/'+name,'url':selected['url'],'sha256':selected['sha256'],'bytes':selected['bytes'],'upstream_uri':repair['source']['url']if repair is not None else selected['url']})
    result={'complete':not missing,'missing':missing,'sdk_archives_rebuilt':False,'sdk_bytes_uploaded':0,'external_server_downloads':False}
    if repair_candidates:result['repair_candidates']=repair_candidates
    if not missing:
        result['proof']={'schema_version':1,'kind':'native-roi-sdk-source','architecture':architecture,'roi_source_commit':roi_source_commit,
            'native_verifier_sha256':native_verifier_sha256,'cnb_manifest_sha256':cnb_manifest_sha256,'platform_provenance_sha256':platform_provenance_sha256,
            'sdk_plan':copy.deepcopy(original_sdk_plan),'assets':sorted(assets,key=lambda row:row['name'])}
        if repairs:result['proof']['schema_version']=2;result['proof']['repairs']=copy.deepcopy(repairs)
    else:result['verified_existing_assets']=assets
    return result

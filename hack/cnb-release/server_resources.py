#!/usr/bin/env python3
"""Verify only explicitly selected current raw TOS objects before external GHA fetch."""
import copy
import hashlib
import json
import re
from urllib.error import HTTPError
from urllib.request import Request

import inventory
import remote_storage_ranges

LIMIT=8*1024**3


def require(ok):
    if not ok:raise ValueError('explicit current raw resource plan rejected')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


def load(raw):
    require(isinstance(raw,bytes)and 0<len(raw)<=4*1024**2)
    value=json.loads(raw);inventory.validate_manifest(value)
    require(re.fullmatch('[0-9a-f]{16}',value.get('snapshot',''))and re.fullmatch('v[0-9]+[.][0-9]+[.][0-9]+-release',value.get('release','')))
    inventory._uri(value['dependency_mirror'],prefix=True)
    require(value['dependency_mirror'].endswith('/releases/'+value['snapshot']+'/dependencies'))
    return value


def identity(value):return {key:item for key,item in value.items()if key not in('sha256','architectures','buildpack')}


def candidates(manifest,mirrors):
    require(isinstance(mirrors,list)and len(mirrors)<=8)
    result=[]
    for value in [manifest['dependency_mirror'],*mirrors]:
        inventory._uri(value,prefix=True);require(not value.endswith('/'))
        if value not in result:result.append(value)
    return result


def inspect_object(url,checksums,*,opener=None,max_bytes=LIMIT):
    """A HEAD or old receipt alone cannot grant reuse: read the complete object."""
    inventory._uri(url);require(checksums and type(max_bytes)is int and 0<max_bytes<=16*1024**3)
    actual={name:hashlib.new(name)for name in {'sha256',*checksums}}
    count=0
    try:
        response=remote_storage_ranges.open_public(Request(url,headers={'Accept-Encoding':'identity'}),timeout=60,max_bytes=max_bytes,opener=opener)
    except HTTPError as error:
        status=error.code;error.close()
        if status==404:return None
        raise ValueError('current raw object could not be verified')from None
    with response:
        status=getattr(response,'status',getattr(response,'code',200));require(status==200)
        length=response.headers.get('Content-Length')
        require(length is None or(isinstance(length,str)and length.isdigit()and 0<int(length)<=max_bytes))
        require(response.headers.get('Content-Encoding','identity')=='identity')
        while True:
            body=response.read(min(1024**2,max_bytes-count+1))
            if not body:break
            count+=len(body);require(count<=max_bytes)
            for checksum in actual.values():checksum.update(body)
    require(count>0 and(length is None or count==int(length)))
    require(all(actual[name].hexdigest()==expected for name,expected in checksums.items()))
    return {'sha256':actual['sha256'].hexdigest(),'bytes':count,'whole_public_object_verified':True}


def plan(manifest_bytes,architecture,*,mirrors=None,known_artifacts=None,opener=None,max_resource_bytes=LIMIT):
    manifest=load(manifest_bytes);require(architecture in('amd64','arm64'))
    prefixes=candidates(manifest,[]if mirrors is None else mirrors)
    known_artifacts=[]if known_artifacts is None else known_artifacts
    require(isinstance(known_artifacts,list))
    known={}
    for item in known_artifacts:
        probe=copy.deepcopy(manifest);probe['artifacts']=[item];inventory.validate_manifest(probe,require_complete=True)
        known.setdefault(item['path'],[]).append(item)
    rows=[]
    selected=sorted((item for item in manifest['artifacts']if architecture in item['architectures']),key=lambda item:item['path'])
    require(selected)
    for original in selected:
        item=copy.deepcopy(original);checksums=inventory._checksums(item)
        if not checksums:
            possible=[old for old in known.get(item['path'],[])if identity(old)==identity(item)]
            if possible:
                require(len({old['sha256']for old in possible})==1)
                checksums={'sha256':possible[0]['sha256']}
        target=manifest['dependency_mirror']+'/'+item['path'];found=None
        if checksums:
            for prefix in prefixes:
                url=prefix+'/'+item['path'];verified=inspect_object(url,checksums,opener=opener,max_bytes=max_resource_bytes)
                if verified is not None:
                    item['sha256']=verified['sha256'];found={'artifact':item,'source_url':url,'target_url':target,**verified};break
        if found is None:rows.append({'disposition':'missing','artifact':copy.deepcopy(original),'target_url':target})
        else:rows.append({'disposition':'reuse','original_artifact':copy.deepcopy(original),**found})
    return {'schema_version':1,'purpose':'current_server_raw_resource_plan','manifest_sha256':hashlib.sha256(manifest_bytes).hexdigest(),
        'snapshot':manifest['snapshot'],'architecture':architecture,'mirrors':prefixes,'resources':rows,
        'missing_count':sum(row['disposition']=='missing'for row in rows),'ready':False}


def validate_plan(manifest_bytes,architecture,value,*,mirrors=None):
    manifest=load(manifest_bytes);prefixes=candidates(manifest,[]if mirrors is None else mirrors)
    require(isinstance(value,dict)and set(value)=={'schema_version','purpose','manifest_sha256','snapshot','architecture','mirrors','resources','missing_count','ready'}
        and type(value['schema_version'])is int and value['schema_version']==1 and value['purpose']=='current_server_raw_resource_plan'
        and value['manifest_sha256']==hashlib.sha256(manifest_bytes).hexdigest()and value['snapshot']==manifest['snapshot']
        and value['architecture']==architecture and value['mirrors']==prefixes and value['ready']is False)
    selected={item['path']:item for item in manifest['artifacts']if architecture in item['architectures']}
    rows=value['resources'];require(isinstance(rows,list)and len(rows)==len(selected));seen=set();missing=[]
    for row in rows:
        require(isinstance(row,dict));kind=row.get('disposition')
        if kind=='missing':
            require(set(row)=={'disposition','artifact','target_url'});original=row['artifact'];missing.append(copy.deepcopy(original))
        else:
            require(kind=='reuse'and set(row)=={'disposition','original_artifact','artifact','source_url','target_url','sha256','bytes','whole_public_object_verified'})
            original=row['original_artifact'];complete=row['artifact']
            require({key:item for key,item in complete.items()if key!='sha256'}=={key:item for key,item in original.items()if key!='sha256'}
                and re.fullmatch('[0-9a-f]{64}',complete['sha256'])and complete['sha256']==row['sha256']
                and(not original['sha256']or complete['sha256']==original['sha256'])and type(row['bytes'])is int and 0<row['bytes']<=LIMIT
                and row['whole_public_object_verified']is True and row['source_url']in(prefix+'/'+original['path']for prefix in prefixes))
        path=original['path'];require(path not in seen and selected.get(path)==original and row['target_url']==manifest['dependency_mirror']+'/'+path);seen.add(path)
    require(seen==set(selected)and value['missing_count']==len(missing))
    return missing

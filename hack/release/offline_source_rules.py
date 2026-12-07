"""Resolve stable source rules once into the original intent's immutable capture."""
import base64
import json
import os
from pathlib import Path
import re
from urllib.parse import quote

from dev_build_proof import canonical,digest,require,sha

RULES=Path(__file__).with_name('offline-source-rules.json')


def load_rules(path=RULES):
    raw=Path(path).read_bytes();require(len(raw)<=65536,'source rules exceed bound');value=json.loads(raw)
    require(set(value)=={'schema_version','kind','roi','compressor','chart','client','selection_profile','reuse_catalog_directory','limits'}
        and value['schema_version']==1 and value['kind']=='rainbond-offline-source-rules'
        and value['roi']=={'repository_env':'ROI_REPO','ref':'main','version_file':'pkg/version/version.go'}
        and value['client']=={'url_env':'TOSUTIL_URL','sha256_env':'TOSUTIL_SHA256'}
        and value['chart']=='original-producer-source'and value['selection_profile']=='full-default'
        and value['reuse_catalog_directory']=='hack/cnb-release/offline-reuse-candidates',
        'source rules contain unknown or release-specific fields')
    require(set(value['compressor'])=={'repository','ref'}and value['compressor']['repository']=='facebook/zstd'
        and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+',value['compressor']['ref']), 'fixed compressor source rule required')
    require(set(value['limits'])=={'platform_archive_limit','bootstrap_limit'}and
        all(type(v)is int and 0<v<=128*1024**3 for v in value['limits'].values()),'invalid fixed space limits')
    return value,sha(raw)


def capture(api,read=None,environment=None,rules_path=RULES):
    environment=os.environ if environment is None else environment
    rules,rules_sha=load_rules(rules_path);repo=environment.get('ROI_REPO','goodrain/roi')
    require(re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo)is not None,'fixed original ROI repository required')
    def commit(repository,ref):return digest(api('repos/'+repository+'/commits/'+quote(ref,safe=''))['sha'],40)
    reviewed=environment.get('REVIEWED_ROI_SOURCE_SHA')
    if reviewed:
        digest(reviewed,40);require(repo=='goodrain/roi','reviewed private ROI repository differs')
    roi=commit(repo,reviewed or rules['roi']['ref'])
    require(not reviewed or roi==reviewed,'reviewed ROI metadata resolved to a different commit')
    compressor=commit(rules['compressor']['repository'],rules['compressor']['ref'])
    if read is None:
        row=api('repos/'+repo+'/contents/'+rules['roi']['version_file']+'?ref='+roi)
        require(row.get('type')=='file' and row.get('encoding')=='base64'
            and type(row.get('size')) is int and 0<row['size']<=128*1024
            and isinstance(row.get('content'),str) and len(row['content'])<=180*1024,
            'original ROI version source must be a bounded ordinary file')
        version=base64.b64decode(row['content'].replace('\n',''),validate=True)
        require(len(version)==row['size'],'original ROI version source size differs')
    else:version=read(repo,rules['roi']['version_file'],roi)
    require(isinstance(version,bytes)and len(version)<=128*1024,'original ROI version source exceeds bound')
    matches=re.findall(rb'^\s*DefaultRKE2Version\s*=\s*"(v[0-9]+\.[0-9]+\.[0-9]+\+rke2r[0-9]+)"\s*$',version,re.M)
    require(len(matches)==1,'fixed original ROI RKE2 default is missing or ambiguous')
    url=environment.get('TOSUTIL_URL','');checksum=environment.get('TOSUTIL_SHA256','')
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import ssh_auth
    ssh_auth.validate_url(url);digest(checksum)
    return {'schema_version':1,'kind':'rainbond-offline-fixed-sources','rules_sha256':rules_sha,
        'roi_source':{'repository':repo,'commit':roi,'existing_assets':None},
        'compressor_source':{'repository':rules['compressor']['repository'],'commit':compressor},
        'tosutil_source':{'url':url,'sha256':checksum},'limits':rules['limits'],
        'selection':{'rke2_version':matches[0].decode(),'cni':'canal','nfs_storage_class':True,'mysql':True},
        'roi_version_source':{'file':rules['roi']['version_file'],'sha256':sha(version)},
        'reuse_catalog_directory':rules['reuse_catalog_directory'],
        'image_reuse_evidence':None}

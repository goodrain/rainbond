"""Explicit same-version Calico source correction; original checksums win."""
import copy,hashlib,re
from urllib.parse import quote,unquote,urlsplit

def require(value):
    if not value:raise ValueError('official Calico repair identity or original checksum differs')

def checksum_rows(text):
    require(isinstance(text,str)and 0<len(text.encode())<=65536)
    rows={}
    for line in text.splitlines():
        if not line.strip():continue
        match=re.fullmatch(r'([a-fA-F0-9]{64})\s+\*?([A-Za-z0-9][A-Za-z0-9_.-]*)',line)
        require(match is not None);name=match[2];digest=match[1].lower()
        require(name not in rows or rows[name]==digest);rows[name]=digest
    return rows

def validate(row,package,*,require_publication=True,actual_checksum_asset=None,pending=False):
    require(set(row)=={'schema_version','kind','architecture','name','version','original_uri','rejected','source','checksum_source','mirror'})
    arch=row['architecture'];name=row['name'];version=row['version']
    require(row['schema_version']==1 and row['kind']==('official-rke2-calico-candidate'if pending else'verified-official-rke2-calico-repair')
        and arch in('amd64','arm64')and re.fullmatch(r'v[0-9]+[.][0-9]+[.][0-9]+[+]rke2r[0-9]+',version)
        and name=='rke2-images-calico.linux-'+arch+'.tar.zst'and package['Name']==name)
    original='https://pkg.rainbond.com/rke2/releases/download/'+version+'/'+name
    require(row['original_uri']==original and original in package['URLs'])
    source=row['source'];require(set(source)=={'url','asset_id','bytes','sha256'})
    require(unquote(source['url'])=='https://github.com/rancher/rke2/releases/download/'+version+'/'+name
        and(source['asset_id']is None or type(source['asset_id'])is int and source['asset_id']>0)
        and(source['bytes']is None if pending else type(source['bytes'])is int and 0<source['bytes']<=16*1024**3)
        and re.fullmatch('[a-f0-9]{64}',source['sha256']))
    check=row['checksum_source'];require(set(check)=={'url','bytes','sha256','text'})
    raw=check['text'].encode();require(check['url']=='https://pkg.rainbond.com/rke2/releases/download/'+version+'/sha256sum-'+arch+'.txt'
        and len(raw)==check['bytes']and hashlib.sha256(raw).hexdigest()==check['sha256']
        and checksum_rows(check['text']).get(name)==source['sha256'])
    if actual_checksum_asset is not None:
        require(actual_checksum_asset['upstream_uri']==check['url']and actual_checksum_asset['sha256']==check['sha256']and actual_checksum_asset['bytes']==len(raw))
    rejected=row['rejected'];require(set(rejected)=={'bytes','sha256'}and type(rejected['bytes'])is int and rejected['bytes']>0
        and re.fullmatch('[a-f0-9]{64}',rejected['sha256'])and rejected['sha256']!=source['sha256'])
    mirror=row['mirror']
    if pending:require(mirror=={});return row
    require(set(mirror)=={'url','sha256','bytes','publication'})
    require(mirror['sha256']==source['sha256']and mirror['bytes']==source['bytes']
        and re.fullmatch('https://buildpack[.]rainbond[.]com/cnb/releases/[a-f0-9]{16}/packages/'+source['sha256']+'/'+re.escape(name),mirror['url']))
    if require_publication:
        p=mirror['publication'];require(p.get('ok')is True and p.get('sha256')==source['sha256']and p.get('size')==source['bytes']and p.get('url')==mirror['url']
            and p.get('authenticated_whole_object_verified')is True and p.get('public_whole_object_verified')is True)
    return row

def candidate(package,architecture,checksum_source,rejected,*,original_uri=None):
    """Derive a same-version official candidate only after an observed bad cloud."""
    name=package['Name'];prefix='https://pkg.rainbond.com/rke2/releases/download/'
    cloud=[url for url in package['URLs']if url.startswith(prefix)]
    require(len(cloud)==1 and(original_uri is None or original_uri==cloud[0]))
    version=unquote(cloud[0][len(prefix):].split('/')[0])
    row={'schema_version':1,'kind':'official-rke2-calico-candidate','architecture':architecture,'name':name,'version':version,
         'original_uri':cloud[0],'rejected':copy.deepcopy(rejected),'checksum_source':copy.deepcopy(checksum_source),
         'source':{'url':'https://github.com/rancher/rke2/releases/download/'+quote(version,safe='')+'/'+name,'asset_id':None,'bytes':None,
                   'sha256':checksum_rows(checksum_source['text']).get(name)},'mirror':{}}
    return validate(row,package,require_publication=False,pending=True)

def published(candidate_row,package,size,publication):
    validate(candidate_row,package,require_publication=False,pending=True)
    row=copy.deepcopy(candidate_row);row['kind']='verified-official-rke2-calico-repair';row['source']['bytes']=size
    row['mirror']={'url':publication['url'],'sha256':row['source']['sha256'],'bytes':size,'publication':copy.deepcopy(publication)}
    return validate(row,package)

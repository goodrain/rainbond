"""Fetch only server-confirmed missing original ROI SDK assets on the runner."""
import hashlib,re,shutil,time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
import continuation_contract as c
import inventory

MAX_ASSET=16*1024**3


def checksum_text(raw):
    c.require(len(raw)<=4*1024**2);result={}
    for line in raw.decode('ascii').splitlines():
        if not line.strip():continue
        match=re.fullmatch(r'([a-fA-F0-9]{64})\s+\*?([A-Za-z0-9][A-Za-z0-9_.-]*)',line)
        c.require(match and '..'not in match[2],'original SDK checksum text rejected')
        value=match[1].lower();c.require(result.setdefault(match[2],value)==value)
    return result


def fetch_missing(resolution,sdk_plans,work,*,opener=None):
    root=Path(work);root.mkdir(mode=0o700);cas=root/'blobs/sha256';cas.mkdir(mode=0o700,parents=True)
    rows=[];by_url={};checksums={};open_source=opener or inventory._safe_open
    for arch in c.ARCHES:
        original={p['Name']:p for p in sdk_plans[arch]};missing=resolution['architectures'][arch]['missing']
        for package in sorted(missing,key=lambda p:(not p['Name'].startswith('sha256sum-'),p['Name'])):
            name=package['Name'];c.require(name in original and package['URLs']==original[name]['URLs'])
            candidate=package.get('repair_candidate')
            if candidate is not None:
                import calico_repair
                calico_repair.validate(candidate,original[name],require_publication=False,pending=True)
                c.require(package.get('resolved_sha256')==candidate['source']['sha256'])
            selected=None
            for url in([candidate['source']['url']]if candidate is not None else package['URLs']):
                c.https(url)
                if url in by_url:selected=by_url[url];break
                temporary=root/('incoming-'+arch);c.require(not temporary.exists());h=hashlib.sha256();count=0;started=time.monotonic()
                try:
                    with open_source(Request(url,headers={'Accept-Encoding':'identity'}),timeout=120)as response,temporary.open('xb')as output:
                        while True:
                            c.require(time.monotonic()-started<14400 and shutil.disk_usage(root).free>1024**3)
                            data=response.read(1024**2)
                            if not data:break
                            count+=len(data);c.require(count<=MAX_ASSET);output.write(data);h.update(data)
                    c.require(count>0);digest=h.hexdigest();target=cas/digest
                    if target.exists():c.require(target.stat().st_size==count and file_sha(target)==digest);temporary.unlink()
                    else:temporary.rename(target);target.chmod(0o400)
                    selected={'sha256':digest,'size':count,'upstream_uri':url};by_url[url]=selected;break
                except HTTPError as error:
                    temporary.unlink(missing_ok=True)
                    if error.code!=404:raise ValueError('original public SDK fetch failed')from None
                    error.close()
                except BaseException:
                    temporary.unlink(missing_ok=True);raise
            c.require(selected is not None,'all original SDK URLs are missing')
            expected=original[name].get('SHA256')or package.get('resolved_sha256')or checksums.get(name)
            c.require(not expected or selected['sha256']==expected,'original whole SDK checksum differs')
            if name.startswith('sha256sum-'):checksums.update(checksum_text((cas/selected['sha256']).read_bytes()))
            rows.append({'architecture':arch,'name':name,**selected})
    return {'schema_version':1,'files':rows},root


def file_sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb')as f:
        for body in iter(lambda:f.read(1024**2),b''):h.update(body)
    return h.hexdigest()

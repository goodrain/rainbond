"""Validate a prior committed Ready source for reuse; current code hashes may evolve."""
import hashlib,json,re
import inventory
import buildkit_proof


def require(ok):
    if not ok:raise ValueError('previous Ready resource source is not verifiable')


def validate(manifest_bytes,lock_bytes):
    require(isinstance(manifest_bytes,bytes)and isinstance(lock_bytes,bytes)and 0<len(manifest_bytes)<=4*1024**2 and 0<len(lock_bytes)<=4*1024**2)
    manifest=json.loads(manifest_bytes);lock=json.loads(lock_bytes);inventory.validate_manifest(manifest,require_complete=True)
    require(manifest.get('smoke_architectures')==['amd64','arm64']and manifest.get('lock_sha256')==hashlib.sha256(lock_bytes).hexdigest()
        and manifest.get('release')==lock.get('release')and manifest.get('sources')==lock.get('sources')and manifest.get('snapshot')==lock.get('snapshot'))
    original=dict(lock);snapshot=original.pop('snapshot')
    canonical=json.dumps(original,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()
    require(re.fullmatch('[0-9a-f]{16}',snapshot)and hashlib.sha256(canonical).hexdigest()[:16]==snapshot)
    require(manifest.get('worker_sha256')==lock.get('worker_sha256')and isinstance(lock.get('preparer_sha256'),dict)and lock['preparer_sha256'])
    buildkit_proof.verify_ready(manifest);buildkit_proof.verify_lock(lock.get('buildkit'),manifest)
    packages=manifest.get('packages',[])
    require(len(packages)==3 and{(row.get('kind'),row.get('architecture'))for row in packages}=={('dependencies','amd64'),('dependencies','arm64'),('images','all')})
    inventory._uri(manifest['dependency_mirror'],prefix=True)
    require(manifest['dependency_mirror'].endswith('/releases/'+snapshot+'/dependencies'))
    for row in packages:
        require(isinstance(row.get('sha256'),str)and re.fullmatch('[0-9a-f]{64}',row['sha256'])and type(row.get('size'))is int and row['size']>0)
        inventory._uri(row['url'])
    return {'manifest_sha256':hashlib.sha256(manifest_bytes).hexdigest(),'lock_sha256':hashlib.sha256(lock_bytes).hexdigest(),
            'dependency_mirror':manifest['dependency_mirror'],'artifacts':manifest['artifacts'],'packages':packages,'manifest':manifest}

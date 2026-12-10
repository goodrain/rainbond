"""Keep test recovery and freshly prepared online release candidates distinct."""
import copy,hashlib,json,re,time,threading
import importlib.util
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request
SNAPSHOT='6d76cd1fd77dcac7'
HEX=re.compile('[0-9a-f]{64}')
def sha(raw):return hashlib.sha256(raw).hexdigest()
def capture(manifest,base_sha,inventory,query):
    """Legacy recovery evidence remains explicitly test-only."""
    return _capture(manifest,base_sha,inventory,query,{'schema_version':1,'test_only':True})

def sdk_package_catalog_sha256(manifest):
    """Bind normal online SDK packages, retaining old raw-only read compatibility."""
    packages=manifest.get('packages')
    if packages==[]:return None
    if not isinstance(packages,list)or len(packages)!=2:raise ValueError('both online SDK packages are required')
    prefix=manifest['dependency_mirror'].removesuffix('/dependencies');arches=set()
    for row in packages:
        if not isinstance(row,dict):raise ValueError('invalid online SDK package')
        arch=row.get('architecture');checksum=row.get('sha256','');name='cnb-packages-'+str(arch)+'.tar.gz'
        if (arch not in ('amd64','arm64')or arch in arches or row.get('kind')!='dependencies'
            or row.get('name')!=name or not isinstance(checksum,str)or not HEX.fullmatch(checksum)
            or type(row.get('size'))is not int or row['size']<=0
            or row.get('url')!=prefix+'/packages/'+checksum+'/'+name):raise ValueError('online SDK package differs from its architecture or snapshot CAS identity')
        arches.add(arch)
    receipts=manifest.get('raw_resource_receipts');seen=set()
    if not isinstance(receipts,list)or len(receipts)!=2:raise ValueError('both online raw resource receipts are required')
    for row in receipts:
        if (not isinstance(row,dict)or set(row)!={'sha256','size','url','architecture'}
            or row.get('architecture')not in arches or row['architecture']in seen
            or not isinstance(row.get('sha256'),str)or not HEX.fullmatch(row['sha256'])
            or type(row.get('size'))is not int or row['size']<=0
            or row.get('url')!=prefix+'/resources/'+row['sha256']+'/raw-resources.json'):
            raise ValueError('online raw resource receipt differs from its native SDK package')
        seen.add(row['architecture'])
    return sha(json.dumps(packages,sort_keys=True,separators=(',',':')).encode())

def _capture(manifest,base_sha,inventory,query,identity):
    result=copy.deepcopy(manifest)
    sdk_catalog=sdk_package_catalog_sha256(result)
    metadata={}
    for role,ref in result['images'].items():
        raw=query('manifest',ref)
        if 'sha256:'+sha(raw)!=ref.split('@')[1]:raise ValueError('actual image manifest differs')
        value=json.loads(raw);entries=value.get('manifests')
        children={}
        for arch in result['image_architectures'][role]:
            if entries is None:
                digest=ref.split('@')[1];child=raw
            else:
                rows=[r for r in entries if r.get('platform',{}).get('os')=='linux' and r['platform'].get('architecture')==arch]
                if len(rows)!=1:raise ValueError('native child missing')
                digest=rows[0]['digest'];child=query('manifest',ref.split('@')[0]+'@'+digest)
                if len(child)!=rows[0]['size']:raise ValueError('child size differs')
            if 'sha256:'+sha(child)!=digest:raise ValueError('child digest differs')
            image=json.loads(child);config_raw=query('blob',ref.split('@')[0].rsplit(':',1)[0]+'@'+image['config']['digest']);config=json.loads(config_raw)
            if config.get('architecture')!=arch or config.get('os')!='linux':raise ValueError('actual child config architecture differs')
            if 'sha256:'+sha(config_raw)!=image['config']['digest']:raise ValueError('actual config digest differs')
            children[arch]={'digest':digest,'config_digest':image['config']['digest'],'manifest_bytes':len(child)}
        metadata[role]={'image':ref,'manifest_sha256':sha(raw),'children':children}
    mirror=result['dependency_mirror'].rstrip('/')
    started=time.monotonic(); stopped=threading.Event(); completed=0; progress_lock=threading.Lock()
    def check(artifact):
        nonlocal completed
        url=mirror+'/'+artifact['path'];digest=hashlib.sha256();size=0;item_started=time.monotonic()
        with inventory._safe_open(Request(url),timeout=120) as response:
            while True:
                if stopped.is_set() or time.monotonic()-started>3600 or time.monotonic()-item_started>900:
                    raise ValueError('online dependency validation deadline: '+artifact['path'])
                data=response.read(1024*1024)
                if not data:break
                size+=len(data);digest.update(data)
        if digest.hexdigest()!=artifact['sha256'] or not size:raise ValueError('whole online dependency differs: '+artifact['path'])
        row={'path':artifact['path'],'url':url,'sha256':digest.hexdigest(),'bytes':size,'architectures':artifact['architectures'],
             'elapsed_ms':round((time.monotonic()-item_started)*1000)}
        with progress_lock:
            completed+=1
            print(json.dumps({'stage':'online_dependency_verified','completed':completed,'total':len(result['artifacts']),
                              'path':row['path'],'bytes':size,'elapsed_ms':row['elapsed_ms']}),flush=True)
        return row
    pool=ThreadPoolExecutor(max_workers=8)
    def task(artifact):
        try:return check(artifact)
        except BaseException:
            stopped.set()
            raise
    futures=[pool.submit(task,artifact)for artifact in result['artifacts']]
    try:
        # Collect in original catalog order; task completion order never changes manifest identity ordering.
        dependencies=[future.result()for future in futures]
    except BaseException:
        stopped.set()
        for future in futures:future.cancel()
        raise
    finally:pool.shutdown(wait=True,cancel_futures=True)
    result['online_readiness']={**identity,'state':'awaiting_native_acceptance','snapshot':result['snapshot'],
      'source_base_manifest_sha256':base_sha,'carrier_manifest_sha256':base_sha,
      'images':metadata,'dependencies':dependencies,'dependency_catalog_sha256':sha(json.dumps(result['artifacts'],sort_keys=True,separators=(',',':')).encode()),
      'offline_archive_required':False,'verification_concurrency':8,'verification_elapsed_ms':round((time.monotonic()-started)*1000)}
    if sdk_catalog is not None:result['online_readiness']['sdk_package_catalog_sha256']=sdk_catalog
    return result

def _verify_public_evidence(manifest,inventory):
    inventory.validate_manifest(manifest,require_complete=True)
    ready=manifest.get('online_readiness',{})
    if (not re.fullmatch('[a-f0-9]{16}',str(manifest.get('snapshot','')))
        or ready.get('snapshot')!=manifest['snapshot'] or ready.get('offline_archive_required')is not False
        or manifest.get('offline_evidence',{}).get('current_images_archived')is not False):raise ValueError('explicit online contract required')
    sdk_catalog=sdk_package_catalog_sha256(manifest)
    if sdk_catalog is not None and ready.get('sdk_package_catalog_sha256')!=sdk_catalog:raise ValueError('online SDK package catalog changed')
    if ready.get('dependency_catalog_sha256')!=sha(json.dumps(manifest['artifacts'],sort_keys=True,separators=(',',':')).encode()):raise ValueError('online dependency catalog changed')
    expected={a['path']:a for a in manifest['artifacts']};rows=ready.get('dependencies',[])
    if len(rows)!=len(expected) or {r['path']for r in rows}!=set(expected):raise ValueError('full online dependency availability required')
    for row in rows:
        a=expected[row['path']]
        if (row.get('url')!=manifest['dependency_mirror'].rstrip('/')+'/'+a['path'] or row.get('sha256')!=a['sha256']
            or type(row.get('bytes'))is not int or row['bytes']<=0 or row.get('architectures')!=a['architectures']):raise ValueError('online dependency receipt differs')
    if set(ready.get('images',{}))!=set(manifest['images']):raise ValueError('all role metadata required')
    for role,ref in manifest['images'].items():
        row=ready['images'][role]
        if row.get('image')!=ref or row.get('manifest_sha256')!=ref.split('@')[1].removeprefix('sha256:') or set(row.get('children',{}))!=set(manifest['image_architectures'][role]):raise ValueError('actual native role metadata required')
        for child in row['children'].values():
            if not re.fullmatch('sha256:[a-f0-9]{64}',child.get('digest',''))or not re.fullmatch('sha256:[a-f0-9]{64}',child.get('config_digest',''))or type(child.get('manifest_bytes'))is not int or child['manifest_bytes']<=0:raise ValueError('invalid child metadata')
    return True

def verify(manifest,inventory,proof,require_native=True):
    """Validate legacy recovery without promoting its test-only evidence."""
    ready=manifest.get('online_readiness',{})
    if ready.get('schema_version')!=1 or ready.get('test_only')is not True:raise ValueError('explicit test-only online contract required')
    _verify_public_evidence(manifest,inventory)
    if require_native:
        proof.verify_ready(manifest)
        if not manifest.get('test_recovery',{}).get('header_delta_contract'):return True
        results=manifest.get('test_recovery',{}).get('header_delta_verification',{})
        if manifest.get('smoke_architectures')!=['amd64','arm64'] or set(results)!={'amd64','arm64'}:raise ValueError('both full native security/application results required')
        for arch,count in [('amd64',9),('arm64',8)]:
            result=results[arch]['result']
            if result.get('architecture')!=arch or len(result.get('applications',{}))!=count or any(v.get('state')!='pass'for v in result['applications'].values()):raise ValueError('full native application acceptance required')
    return True

CANDIDATE_REPOSITORIES={'builder':'ubuntu-noble-builder','run':'ubuntu-noble-run',
                        'php_builder':'builder-jammy-full','php_run':'run-jammy-full','buildkit':'buildkit'}
RECOVERY_FIELDS={'test_recovery','delivery_generation','delivery_images','delivery_images_proof'}

@lru_cache(maxsize=1)
def _candidate_release():
    # The publication helper is also named release.py. Keep this sibling private
    # without changing a caller's cached module or its import search path.
    spec=importlib.util.spec_from_file_location('_rainbond_cnb_online_release',Path(__file__).resolve().with_name('release.py'))
    if spec is None or spec.loader is None:raise ValueError('CNB release helper source is missing')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def candidate_inputs(manifest,lock,lock_sha256):
    """Bind a fresh normal preparation to immutable lock bytes and one candidate run."""
    release=_candidate_release()
    import buildkit_proof
    if not isinstance(lock,dict) or lock.get('schema_version')!=1:raise ValueError('complete candidate dependency lock required')
    version=lock.get('release','')
    if (not isinstance(version,str) or not release.RELEASE.fullmatch(version) or version=='v0.0.0-release'
        or manifest.get('release')!=version or RECOVERY_FIELDS.intersection(manifest) or manifest.get('test_only')is True):
        raise ValueError('a fresh release candidate cannot reuse test recovery or a placeholder release')
    content=copy.deepcopy(lock);snapshot=content.pop('snapshot',None)
    if (not isinstance(snapshot,str) or not re.fullmatch('[a-f0-9]{16}',snapshot) or release.snapshot_id(content)!=snapshot
        or manifest.get('snapshot')!=snapshot or not isinstance(lock_sha256,str) or not HEX.fullmatch(lock_sha256)
        or manifest.get('lock_sha256')!=lock_sha256 or not isinstance(lock.get('sources'),dict)
        or not lock['sources'] or manifest.get('sources')!=lock['sources']):
        raise ValueError('candidate manifest differs from the exact immutable dependency lock')
    release.verify_preparers(lock.get('preparer_sha256'))
    buildkit_proof.verify_sources(lock.get('worker_sha256'),Path(__file__).resolve().parents[2])
    if manifest.get('worker_sha256')!=lock['worker_sha256']:raise ValueError('candidate worker sources differ from the lock')
    registry=lock.get('registry');public_base=lock.get('public_base')
    if not isinstance(registry,str) or not re.fullmatch('[a-z0-9][a-z0-9./_:-]*',registry):raise ValueError('candidate registry required')
    if (not isinstance(public_base,str) or manifest.get('dependency_mirror')!=public_base.rstrip('/')+'/releases/'+snapshot+'/dependencies'):
        raise ValueError('online dependency mirror differs from the candidate lock')
    images=manifest.get('images',{});architectures=manifest.get('image_architectures',{})
    if set(images)!=set(CANDIDATE_REPOSITORIES) or set(architectures)!=set(images):raise ValueError('all five candidate role images required')
    release.verify_shared_php_images(lock,manifest)
    repositories=dict(CANDIDATE_REPOSITORIES)
    if release.shared_noble_php(lock):
        repositories.update(php_builder=repositories['builder'],php_run=repositories['run'])
    build_ids=set()
    for role,repository in repositories.items():
        prefix=registry+'/'+repository+':'+version.removeprefix('v').removesuffix('-release')+'-cnb.'+snapshot+'.'
        image=images[role]
        if not isinstance(image,str) or not release.IMAGE.fullmatch(image) or not image.startswith(prefix):
            raise ValueError('role image does not belong to this release candidate: '+role)
        build_id=image.split('@',1)[0][len(prefix):]
        if not re.fullmatch('[A-Za-z0-9_.-]{1,40}',build_id):raise ValueError('invalid candidate build identity')
        build_ids.add(build_id)
        supported=architectures[role]
        if (not isinstance(supported,list) or not supported or len(set(supported))!=len(supported)
            or set(supported)-{'amd64','arm64'}):raise ValueError('actual candidate role architectures required')
    if len(build_ids)!=1:raise ValueError('candidate role images must belong to the same preparation run')
    return {'release':version,'snapshot':snapshot,'lock_sha256':lock_sha256,'build_id':build_ids.pop()}

def capture_candidate(manifest,base_sha,inventory,query,lock,lock_sha256):
    binding=candidate_inputs(manifest,lock,lock_sha256)
    if ('online_readiness'in manifest or any(k in manifest for k in ('smoke_architectures','buildkit_smoke','all_version_smoke','generated_files','console_generated_files'))
        or not isinstance(base_sha,str) or not HEX.fullmatch(base_sha)):
        raise ValueError('candidate public capture requires fresh unaccepted image inventory')
    inventory.validate_manifest(manifest,require_complete=True)
    identity={'schema_version':2,'purpose':'release_candidate','test_only':False,
              'lock_sha256':binding['lock_sha256'],'build_id':binding['build_id']}
    return _capture(manifest,base_sha,inventory,query,identity)

def verify_candidate(manifest,inventory,proof,lock,lock_sha256,require_native=True):
    binding=candidate_inputs(manifest,lock,lock_sha256)
    ready=manifest.get('online_readiness',{})
    if (type(ready.get('schema_version'))is not int or ready['schema_version']!=2
        or ready.get('purpose')!='release_candidate' or ready.get('test_only')is not False
        or ready.get('lock_sha256')!=binding['lock_sha256'] or ready.get('build_id')!=binding['build_id']
        or ready.get('state')!=('native_verified'if require_native else'awaiting_native_acceptance')
        or not HEX.fullmatch(str(ready.get('source_base_manifest_sha256','')))
        or ready.get('carrier_manifest_sha256')!=ready['source_base_manifest_sha256']):
        raise ValueError('fresh online release candidate readiness required')
    _verify_public_evidence(manifest,inventory)
    if require_native:
        import selectable_smoke
        proof.verify_ready(manifest)
        versions=manifest.get('all_version_smoke',{})
        if set(versions)!={'amd64','arm64'}:raise ValueError('both all-version native candidate receipts required')
        # Native acceptance consumes the assembled input before final source
        # generation. Reconstruct exactly that input; neither receipt is edited.
        accepted=copy.deepcopy(manifest)
        accepted.pop('generated_files',None);accepted.pop('console_generated_files',None)
        accepted['online_readiness']['state']='awaiting_native_acceptance'
        for arch in ('amd64','arm64'):selectable_smoke.validate_receipt(accepted,arch,versions[arch])
    return True

# Original metadata bytes cross SSH/TOS-bearing job boundaries without decimal Secret matches.
def encode_receipt(raw):
    import gzip
    if len(raw)>4*1024*1024:raise ValueError('receipt exceeds original metadata bound')
    json.loads(raw)
    encoded=gzip.compress(raw,mtime=0).hex().translate(str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP'))
    if len(encoded)>120000:raise ValueError('receipt exceeds bounded environment transport; use original-file artifact')
    return encoded

def decode_receipt(encoded):
    import gzip,io
    if not isinstance(encoded,str)or len(encoded)>120000 or len(encoded)%2 or not re.fullmatch('[A-P]+',encoded):raise ValueError('invalid A-P receipt transport')
    compressed=bytes.fromhex(encoded.translate(str.maketrans('ABCDEFGHIJKLMNOP','0123456789abcdef')))
    with gzip.GzipFile(fileobj=io.BytesIO(compressed))as stream:raw=stream.read(4*1024*1024+1)
    if len(raw)>4*1024*1024:raise ValueError('receipt exceeds original metadata bound')
    json.loads(raw)
    return raw

if __name__=='__main__':
    import argparse,os
    parser=argparse.ArgumentParser(description='Carry original receipt bytes using a bounded A-P encoding')
    parser.add_argument('command',choices=('emit-receipt','restore-receipt'));parser.add_argument('--file',required=True)
    args=parser.parse_args();path=Path(args.file)
    if any(p.is_symlink()for p in(path,*path.parents)):raise ValueError('receipt path must be unlinked')
    if args.command=='emit-receipt':
        value=encode_receipt(path.read_bytes())
        with open(os.environ['GITHUB_OUTPUT'],'a')as output:output.write('payload='+value+'\n')
    else:
        raw=decode_receipt(os.environ['CNB_RECEIPT_AP']);path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)

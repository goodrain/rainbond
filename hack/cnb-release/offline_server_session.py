"""Closed stdio production operations for the continuation-owned server job."""
import base64,hashlib,json,os,sys,tempfile
from pathlib import Path
import namespace,server_archive,client_config,remote_storage_ranges
import offline_set,offline_storage,server_controller
from server_offline_continuation import OfflineSet,MetadataSet

LIMIT=4*1024**2

def read(stream):
    raw=stream.readline(LIMIT+1)
    if not raw:return None
    if len(raw)>LIMIT or not raw.endswith(b'\n'):raise ValueError('bounded offline session frame required')
    return json.loads(raw)

def emit(stream,op,value):
    raw=namespace.canonical({'type':'result','operation':op,'value':value})+b'\n'
    if len(raw)>LIMIT:raise ValueError('offline session output exceeds bound')
    stream.write(raw);stream.flush()

def serve(initial,source=sys.stdin.buffer,sink=sys.stdout.buffer):
    context=namespace.context(initial['context']);root,cache,task=namespace.paths(context)
    job_raw=namespace.regular(cache/'blobs/sha256'/initial['job_sha256'],LIMIT).read_bytes()
    if hashlib.sha256(job_raw).hexdigest()!=initial['job_sha256']:raise ValueError('offline job original bytes differ')
    job=json.loads(job_raw);execution=context['run_id']+'.'+str(context['attempt'])+('-metadata'if job.get('kind')=='metadata'else'-pack')
    if job.get('context')!=context:raise ValueError('original offline job context differs')
    scope=root/'platform-tests'/job['platform_tag']/execution
    # Every path is derived from fixed SHA refs in this job; caller paths are not executed.
    for name in('cnb','published','sdk_checker','compressor','selection'):
        if name in job:job[name]['path']=str(cache/'blobs/sha256'/job[name]['sha256'])
    if job.get('continuation',{}).get('baseline'):
        item=job['continuation']['baseline'];item['path']=str(cache/'blobs/sha256'/item['sha256'])
    if job.get('continuation',{}).get('source_materials'):
        item=job['continuation']['source_materials'];item['path']=str(cache/'blobs/sha256'/item['sha256'])
    if job.get('descriptor'):job['descriptor']['path']=str(cache/'blobs/sha256'/job['descriptor']['sha256'])
    for item in job.get('metadata',{}).values():item['path']=str(cache/'blobs/sha256'/item['sha256'])
    for arch,spec in job.get('architectures',{}).items():
        if spec.get('sdk_proof'):spec['sdk_proof']['path']=str(cache/'blobs/sha256'/spec['sdk_proof']['sha256'])
        for item in spec['local_assets']:item['path']=str(cache/'blobs/sha256'/item['sha256'])
    job['cache']=str(cache);job['context']=context
    server_controller.owned_root(job['platform_tag'],create=True,execution=execution)
    metadata=scope/'metadata';metadata.mkdir(mode=0o700,exist_ok=True)
    for row in job.get('metadata_files',[]):
        target=metadata/row['path'];base=namespace.regular(cache/'blobs/sha256'/row['sha256'],16*1024**2)
        if row['path']not in('index.json','oci-layout','blob_sources.json')and not __import__('re').fullmatch(r'blobs/sha256/[a-f0-9]{64}',row['path']):raise ValueError('invalid original platform metadata path')
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        if namespace.sha(base)!=row['sha256']or base.stat().st_size!=row['size']:raise ValueError('original metadata bytes differ')
        if target.exists():
            if namespace.sha(target)!=row['sha256']:raise ValueError('existing metadata differs')
        else:__import__('shutil').copyfile(base,target)
    job['platform_metadata']=str(metadata)
    tx=None;profile=None;opaque=None
    try:
        with server_archive.pack_lock(root):
            tx=MetadataSet(job)if job.get('kind')=='metadata'else OfflineSet(job)
            sink.write(namespace.canonical({'type':'ready','context':context,'kind':'offline-set'})+b'\n');sink.flush()
            while True:
                request=read(source)
                if request is None:break
                op=request.get('operation')
                if request=={'operation':'plan'}:value=tx.plan()
                elif op=='reserve'and set(request)=={'operation','receipt'}:value=tx.preflight(request['receipt'])
                elif request=={'operation':'resolve-sdk'}:
                    for name in('sdk_checker','compressor'):
                        if name not in job:continue
                        tool=namespace.regular(Path(job[name]['path']),256*1024**2)
                        if namespace.sha(tool)!=job[name]['sha256']:raise ValueError('pinned public tool differs')
                        tool.chmod(0o500)
                    value=tx.resolve_sdk()
                elif op=='reserve-sdk'and set(request)=={'operation','receipt'}:value=tx.reserve_sdk(request['receipt'])
                elif op in('client-gate','complete-sdk','complete')and set(request)=={'operation','tos_config_b64','tos_config_sha256'}:
                    for name in('sdk_checker','compressor'):
                        if name not in job:continue
                        tool=namespace.regular(Path(job[name]['path']),256*1024**2)
                        if namespace.sha(tool)!=job[name]['sha256']:raise ValueError('pinned public server tool differs')
                        tool.chmod(0o500)
                    status=client_config.stage_existing_client(initial['client_sha256'])
                    if status['state']not in('pinned_client_present','pinned_client_staged'):raise ValueError('pinned TOS client remains absent')
                    opaque=bytearray(base64.b64decode(request['tos_config_b64'],validate=True))
                    if len(opaque)>65536 or hashlib.sha256(opaque).hexdigest()!=request['tos_config_sha256']:raise ValueError('opaque config bytes differ')
                    with tempfile.TemporaryDirectory(prefix='.offline-client-',dir=scope)as temporary:
                        rebased=client_config.rebase_documented_paths(opaque,Path(temporary));opaque[:]=b'\0'*len(opaque)
                        profile={'schema_version':1,'tos_config_b64':base64.b64encode(rebased).decode(),'tos_config_sha256':hashlib.sha256(rebased).hexdigest(),'client_path':str(root/'tools'/initial['client_sha256']/'tosutil'),'client_sha256':initial['client_sha256'],'tos_prefix':initial['tos_prefix']}
                        rebased[:]=b'\0'*len(rebased)
                        def publish(kind,arch,path,proof):
                            document=tx.sdk_catalog_bytes if kind=='roi_sdk'else tx.metadata_catalog_bytes if kind=='metadata'else tx.document_bytes
                            binding={'document_sha256':hashlib.sha256(document).hexdigest(),'cnb_manifest_sha256':tx.cnb['sha256'],'platform_provenance_sha256':tx.published['sha256'],'snapshot':tx.cnb_value['snapshot'],'platform_tag':tx.tag}
                            selector={'kind':kind}
                            if kind=='bootstrap':selector['architecture']=arch
                            elif kind=='metadata':selector['name']=arch
                            elif kind=='roi_sdk':selector.update(architecture=arch.split('/',1)[0],name=arch.split('/',1)[1])
                            envelope=dict({k:profile[k]for k in('schema_version','tos_config_b64','tos_config_sha256','client_path','client_sha256')},source_path=str(path),source_sha256=offline_set.sha(path),source_size=path.stat().st_size,disk_budget_bytes=2*path.stat().st_size+1024**3,binding=binding,subject=selector)
                            return server_controller.publish(envelope,document,offline_set.read_fixed(tx.cnb),offline_set.read_fixed(tx.published),scope,verified_memfd_client_sha256=initial['client_sha256'],execution=execution,
                                public_open=lambda request,timeout:remote_storage_ranges.open_public(request,timeout=timeout,max_bytes=path.stat().st_size,expected_size=path.stat().st_size))
                        client=Path(profile['client_path'])
                        if client_config.exact_client(client,initial['client_sha256'])is None:raise ValueError('pinned client unavailable')
                        suffix='/releases/'+tx.cnb_value['snapshot']+'/dependencies'
                        public=tx.cnb_value['dependency_mirror'][:-len(suffix)]
                        anchor=next(p['url']for p in tx.cnb_value['packages']if p['kind']=='dependencies')
                        gate=client_config.verify_anchor(profile,public,anchor)
                        if not gate.get('stat_succeeded'):raise ValueError('actual memory config client gate failed')
                        tx.publisher=publish
                        value=gate if op=='client-gate'else tx.complete_sdk()if op=='complete-sdk'else tx.complete()
                elif request=={'operation':'quit'}:emit(sink,op,{'closed':True});break
                else:raise ValueError('unsupported offline operation')
                emit(sink,op,value)
    finally:
        if tx is not None:tx.close()
        if opaque is not None:opaque[:]=b'\0'*len(opaque)
    return 0

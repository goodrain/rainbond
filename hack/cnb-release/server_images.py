"""Five-role OCI publication using task-private CAS under the caller's COMMON lease."""
import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.request import Request

import inventory
import namespace
import phase_log
import remote_storage
import remote_storage_ranges
import server_archive
import server_driver
import server_oci
import server_staged
import registry_metadata

RESERVE=2*1024**3


class Images:
    def __init__(self,manifest_bytes,context,metadata,*,home=None,previous=None,opener=None,storage_upload=None,log=None,crane=None,blob_sources=None):
        self.raw=manifest_bytes;self.manifest=json.loads(manifest_bytes);inventory.validate_manifest(self.manifest)
        self.hash=hashlib.sha256(manifest_bytes).hexdigest();self.context=namespace.context(context)
        namespace.require(context['release']==self.manifest['release']and context['snapshot']==self.manifest['snapshot'])
        self.root,self.cache,task=namespace.paths(context,home)
        self.scope=namespace.directory(task/'images-all',self.root)
        self.previous=previous;self.opener=opener;self.upload=storage_upload or remote_storage.upload
        self.log=log or phase_log.Log('all',context['attempt'],runner='server')
        self.metadata=copy.deepcopy(metadata);self.reservation=None;self.plan_value=None
        self.crane=crane;self.blob_sources={}if blob_sources is None else blob_sources
        self.layout=namespace.directory(self.scope/'metadata',self.root)
        self.private_cas=namespace.directory(self.scope/'cas',self.root)
        for base in(self.layout,self.private_cas):
            namespace.directory(base/'blobs',self.root);namespace.directory(base/'blobs/sha256',self.root)
        self.output=self.scope/'cnb-images-all.tar.gz';self.resume_state=None;self.completed_part=None
        self._restore_metadata()

    def _write(self,name,value):
        namespace.require(re.fullmatch(r'[a-z-]+[.]json',name))
        target=namespace.unlinked(self.scope/name)
        if target.exists():namespace.regular(target,4*1024**2)
        raw=namespace.canonical(value)+b'\n';namespace.require(len(raw)<=4*1024**2)
        descriptor,temporary=tempfile.mkstemp(prefix='.state-',dir=self.scope);temporary=Path(temporary)
        try:
            with os.fdopen(descriptor,'wb')as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,target)
        finally:temporary.unlink(missing_ok=True)

    def _restore_metadata(self):
        namespace.require(isinstance(self.metadata,list)and len(self.metadata)>2);seen=set()
        for row in self.metadata:
            namespace.require(isinstance(row,dict)and set(row)=={'path','sha256','size'}and row['path']not in seen)
            namespace.require(isinstance(row['sha256'],str)and re.fullmatch('[0-9a-f]{64}',row['sha256'])and type(row['size'])is int and 0<=row['size']<=16*1024**2)
            name=row['path'];namespace.require(name in('index.json','oci-layout')or re.fullmatch('blobs/sha256/[0-9a-f]{64}',name))
            source=namespace.regular(self.cache/'blobs/sha256'/row['sha256'],16*1024**2)
            namespace.require(source.stat().st_size==row['size']and namespace.sha(source)==row['sha256'])
            target=namespace.unlinked(self.layout/name)
            if target.exists():namespace.require(target.stat().st_size==row['size']and namespace.sha(target)==row['sha256'])
            else:shutil.copyfile(source,target)
            seen.add(name)
        namespace.require({'index.json','oci-layout'}<=seen)

    def _cleanup_partials(self):
        server_archive._held_lock(self.root)
        paths=list((self.private_cas/'blobs/sha256').glob('.copy-*'))+list(self.scope.glob('.state-*'))
        partial=self.scope/'seed.part'
        if partial.exists()or partial.is_symlink():paths.append(partial)
        for path in paths:
            info=namespace.regular(path,server_oci.MAX_BYTES).stat()
            namespace.require(info.st_uid==os.geteuid()and info.st_nlink==1)
        for path in paths:path.unlink()

    def _plan(self):
        result=server_oci.plan(self.layout,self.manifest['images'],self.manifest['image_architectures'],self.private_cas)
        for digest,size in list(result['missing'].items()):
            if server_oci.cache_blob(self.cache,digest,size)is not None:
                del result['missing'][digest];result['available'][digest]='cache'
        result['complete']=not result['missing']
        return result

    def _prune_private(self,required):
        # Validate before deleting any file. Only this task's independent copies
        # are eligible; B's shared CAS is never moved, linked or removed.
        deletions=[]
        for path in self.private_cas.rglob('*'):
            namespace.unlinked(path)
            if path.is_dir():
                namespace.require(path.relative_to(self.private_cas).as_posix()in('blobs','blobs/sha256'));continue
            namespace.require(path.parent==self.private_cas/'blobs/sha256'and re.fullmatch('[0-9a-f]{64}',path.name))
            info=namespace.regular(path,server_oci.MAX_BYTES).stat()
            namespace.require(info.st_uid==os.geteuid()and info.st_nlink==1 and namespace.sha(path)==path.name)
            digest='sha256:'+path.name
            if digest not in required or server_oci.digest_path(self.layout,digest).exists():deletions.append(path)
        for path in deletions:path.unlink()

    def _budget(self,incoming):
        required=self.plan_value['required'];private=0;shared=0
        for digest,size in required.items():
            if server_oci.digest_path(self.layout,digest).exists():continue
            if server_oci.cache_blob(self.private_cas,digest,size)is not None:private+=size
            elif server_oci.cache_blob(self.cache,digest,size)is not None:shared+=size
        return server_staged.transaction_budget(sum(required.values()),private,shared,incoming,len(required),reserve=RESERVE)

    def _check_budget(self,budget):
        namespace.require(shutil.disk_usage(self.root).free>=max(budget['required_transfer_live_bytes'],budget['required_package_live_bytes']))

    def _copy_shared(self,required):
        for digest,size in required.items():
            if server_oci.digest_path(self.layout,digest).exists()or server_oci.cache_blob(self.private_cas,digest,size)is not None:continue
            source=server_oci.cache_blob(self.cache,digest,size)
            if source is None:continue
            target=server_oci.digest_path(self.private_cas,digest)
            descriptor,temporary=tempfile.mkstemp(prefix='.copy-',dir=target.parent);temporary=Path(temporary)
            try:
                with source.open('rb')as stream,os.fdopen(descriptor,'wb')as output:
                    for body in iter(lambda:stream.read(1024**2),b''):
                        namespace.require(shutil.disk_usage(self.root).free>=len(body)+RESERVE);output.write(body)
                    output.flush();os.fsync(output.fileno())
                server_oci.check_blob(temporary,digest,size);temporary.chmod(0o400)
                os.link(temporary,target)
            finally:temporary.unlink(missing_ok=True)

    def _local_archive(self,required):
        state_path=self.scope/'archive-state.json'
        if not self.output.exists():return None
        namespace.require(state_path.exists())
        state=json.loads(namespace.regular(state_path,4*1024**2).read_bytes());record=state['archive']
        namespace.require(state.get('schema_version')==1 and state.get('manifest_sha256')==self.hash and state.get('context')==self.context
            and state.get('required')==required and record.get('complete')is True
            and record.get('images')==self.manifest['images']and record.get('image_architectures')==self.manifest['image_architectures']
            and record.get('archive_helper_sha256')==server_oci.HELPER_SHA
            and record.get('required_blob_count')==len(required)and record.get('required_blob_bytes')==sum(required.values()))
        output=namespace.regular(self.output,server_oci.MAX_BYTES);namespace.require(output.stat().st_size==record['bytes']and namespace.sha(output)==record['sha256'])
        return state

    def _download_seed(self,package):
        seed=namespace.unlinked(self.scope/'seed.tar.gz')
        if seed.exists():return seed
        namespace.require(type(package['size'])is int and package['size']>0 and re.fullmatch('[0-9a-f]{64}',package['sha256']))
        inventory._uri(package['url']);namespace.require(shutil.disk_usage(self.root).free>=package['size']+RESERVE)
        partial=namespace.unlinked(self.scope/'seed.part');namespace.require(not partial.exists())
        value=hashlib.sha256();count=0
        try:
            response=(self.opener(Request(package['url']),timeout=60)if self.opener is not None
                      else remote_storage_ranges.Reader(package['url'],package['size']))
            with response as source,partial.open('xb')as output:
                while True:
                    body=source.read(1024**2)
                    if not body:break
                    count+=len(body);namespace.require(count<=package['size']and shutil.disk_usage(self.root).free>=len(body)+RESERVE)
                    value.update(body);output.write(body)
                output.flush();os.fsync(output.fileno())
            namespace.require(count==package['size']and value.hexdigest()==package['sha256']);os.replace(partial,seed)
            return seed
        finally:partial.unlink(missing_ok=True)

    def plan(self):
        server_archive._held_lock(self.root)
        with self.log.phase('server_verify'):
            self._cleanup_partials();self._restore_metadata();result=self._plan()
            server_staged.recover_work(self.scope/'assembly',self.private_cas,result['required'],namespace=self.root)
            result=self._plan()
            state=self._local_archive(result['required'])
            if state is not None:
                # Restore real private CAS availability for the unchanged plan
                # schema, then release these redundant copies in preflight.
                if not result['complete']:
                    server_staged.import_seed(self.output,state['archive']['sha256'],state['archive']['bytes'],self.private_cas,self.manifest,namespace=self.root,reserve_bytes=RESERVE)
                self.resume_state=state;result=self._plan()
            elif result['missing']and self.previous:
                package=next(row for row in self.previous['packages']if row['kind']=='images'and row['architecture']=='all')
                seed=self._download_seed(package)
                receipt=server_staged.import_seed(seed,package['sha256'],package['size'],self.private_cas,self.previous['manifest'],namespace=self.root,reserve_bytes=RESERVE)
                self._write('seed-import.json',receipt)
                namespace.require(seed.stat().st_size==package['size']and namespace.sha(seed)==package['sha256']);seed.unlink()
                result=self._plan()
            self._prune_private(result['required']);result=self._plan()
        self.plan_value=copy.deepcopy(result)
        repositories={reference.split('@')[0].rsplit(':',1)[0]for reference in self.manifest['images'].values()}
        allowed={repo for repo in repositories if repo.startswith('registry.cn-hangzhou.aliyuncs.com/goodrain/')}
        if self.crane is not None and allowed and result['missing']:
            domestic={d:s for d,s in result['missing'].items()if self.blob_sources.get(d,'').split('@',1)[0]in allowed}
            if domestic:
                budget=self._budget(0);budget['required_transfer_live_bytes']+=sum(domestic.values());self._check_budget(budget)
                class ReservedWriter:
                    def __init__(stream,output):stream.output=output
                    def write(stream,body):
                        namespace.require(shutil.disk_usage(self.root).free>=len(body)+RESERVE);return stream.output.write(body)
                with tempfile.TemporaryDirectory(prefix='.domestic-crane-',dir=self.scope)as temporary:
                    fetcher=registry_metadata.AnonymousCrane(self.crane,Path(temporary)/'auth')
                    for digest,size in domestic.items():
                        source=self.blob_sources[digest];namespace.require(source.rsplit('@',1)[1]==digest)
                        target=server_oci.digest_path(self.private_cas,digest);partial=Path(temporary)/digest[7:]
                        with partial.open('xb')as output:
                            count=fetcher.stream('blob',source,ReservedWriter(output),size);output.flush();os.fsync(output.fileno())
                        namespace.require(count==size and namespace.sha(partial)==digest[7:]);partial.chmod(0o400);os.replace(partial,target)
                result=self._plan()
        self.plan_value=copy.deepcopy(result);return result

    def preflight(self,receipt):
        server_archive._held_lock(self.root)
        namespace.require(self.plan_value is not None and isinstance(receipt,dict)and set(receipt)=={'schema_version','files'}and type(receipt['schema_version'])is int and receipt['schema_version']==1)
        files={row['sha256']:row['size']for row in receipt['files']}
        namespace.require(len(files)==len(receipt['files'])and files=={d[7:]:s for d,s in self.plan_value['missing'].items()})
        needed=sum(size for digest,size in files.items()if server_oci.cache_blob(self.cache,'sha256:'+digest,size)is None)
        free=shutil.disk_usage(self.root).free
        if self.resume_state is not None:
            namespace.require(not files);self._local_archive(self.plan_value['required']);self._prune_private({})
            required=self.resume_state['archive']['bytes']+RESERVE
            budget={'required_transfer_live_bytes':RESERVE,'required_package_live_bytes':required,'required_publication_live_bytes':required,'reserve_bytes':RESERVE,'resume_verified_archive':True}
            self._check_budget(budget)
        else:
            budget=self._budget(needed);self._check_budget(budget);self._copy_shared(self.plan_value['required'])
        token=hashlib.sha256(namespace.canonical({'context':self.context,'manifest_sha256':self.hash,'images':files})).hexdigest()
        namespace.reserve_marker(self.root,{'schema_version':1,'reservation_id':token,'owner_pid':os.getpid(),'context':self.context,'files':files,
            'manifest_sha256':self.hash,'incoming_bytes':needed,'reserve_bytes':RESERVE})
        self.reservation=token;self._write('stage-budgets.json',budget)
        return {'reservation_id':token,'files':files,'maximum_parallel_files':4,'available_bytes':free,'incoming_bytes':needed,**budget}

    def complete(self,profile):
        server_archive._held_lock(self.root);namespace.require(self.reservation is not None)
        if self.completed_part is not None:
            namespace.require(profile['tos_prefix']==self.published_tos_prefix)
            return copy.deepcopy(self.completed_part)
        self._restore_metadata();required=self.plan_value['required'];state=self._local_archive(required)
        if state is None:
            self._copy_shared(required)
            with self.log.phase('server_pack',bytes=sum(required.values())):
                record=server_staged.assemble(self.layout,self.manifest['images'],self.manifest['image_architectures'],self.private_cas,self.scope/'assembly',self.output,namespace=self.root,reserve_bytes=RESERVE)
            state={'schema_version':1,'manifest_sha256':self.hash,'context':copy.deepcopy(self.context),'required':copy.deepcopy(required),'archive':record}
            self._write('archive-state.json',state)
        record=state['archive'];namespace.require(shutil.disk_usage(self.root).free>=record['bytes']+RESERVE)
        mirror=self.manifest['dependency_mirror'];public=mirror[:-13]if mirror.endswith('/dependencies')else mirror
        package={'name':self.output.name,'architecture':'all','kind':'images','sha256':record['sha256'],'size':record['bytes'],
                 'url':public+'/packages/'+record['sha256']+'/'+self.output.name}
        manifest=json.loads(self.raw);manifest['packages']=[package]
        helper=server_driver.Dependencies.__new__(server_driver.Dependencies);helper.manifest=manifest;helper.upload=self.upload;helper.log=self.log
        with self.log.phase('package_publication',bytes=record['bytes']):publication=helper._publish(self.output,{'kind':'images','architecture':'all'},manifest,profile)
        namespace.require(publication['sha256']==record['sha256']and publication['url']==package['url'])
        self._write('publication.json',publication)
        part={'base_manifest_sha256':self.hash,'artifacts':[],'package':package};self._write('part.json',part)
        namespace.require(namespace.sha(self.output)==record['sha256']);self.output.unlink();self._prune_private({})
        self.published_tos_prefix=profile['tos_prefix'];self.completed_part=copy.deepcopy(part);return part

    def close(self):
        path=self.root/'.cnb-transfer-reservation.json'
        if path.exists():
            value=json.loads(namespace.regular(path,2*1024**2).read_bytes())
            if value.get('owner_pid')==os.getpid()and value.get('reservation_id')==self.reservation:path.unlink()

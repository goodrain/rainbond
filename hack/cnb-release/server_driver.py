#!/usr/bin/env python3
"""Server-owned explicit dependency publication and bounded native archive transaction."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.request import Request

import inventory
import phase_log
import functools
import namespace
import remote_storage
import remote_storage_ranges
import server_archive
import server_resources

RESERVE=1024**3
MAX_RESOURCE=8*1024**3


def require(ok):
    if not ok:raise ValueError('current server dependency transaction rejected')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


def materialize(url,artifact,expected_path,*,opener=None,reserve_bytes=RESERVE,expected_bytes=None):
    """Only current verified TOS URLs are used here; upstream fetch belongs to GHA."""
    path=namespace.unlinked(expected_path);require(not path.exists())
    inventory._uri(url);checksums=inventory._checksums(artifact,require_complete=True);count=0
    try:
        with remote_storage_ranges.open_public(Request(url,headers={'Accept-Encoding':'identity'}),timeout=60,max_bytes=MAX_RESOURCE,expected_size=expected_bytes,opener=opener)as response,path.open('xb')as output:
            require(getattr(response,'status',200)==200 and response.headers.get('Content-Encoding','identity')=='identity')
            while True:
                body=response.read(1024**2)
                if not body:break
                count+=len(body);require(count<=MAX_RESOURCE and shutil.disk_usage(path.parent).free>=len(body)+reserve_bytes)
                output.write(body)
            output.flush();os.fsync(output.fileno())
        require(count>0 and inventory._verify_file(path,checksums)==artifact['sha256'])
        path.chmod(0o400);return path
    except BaseException:
        path.unlink(missing_ok=True);raise


def timed(name):
    def decorate(function):
        @functools.wraps(function)
        def call(self,*args,**kwargs):
            with self.log.phase(name):return function(self,*args,**kwargs)
        return call
    return decorate


class Dependencies:
    """One caller-held COMMON pack lease covers preflight, incoming bytes and upload.

    The caller keeps this object in the same server Python process while GHA
    downloads/sends only its missing bytes. No archive can bypass that lease.
    """
    scope_kind='dependencies'

    def __init__(self,manifest_bytes,architecture,context,*,home=None,mirrors=None,opener=None,storage_upload=None,log=None,previous_source=None):
        self.raw=manifest_bytes;self.manifest=server_resources.load(manifest_bytes)
        self.hash=hashlib.sha256(manifest_bytes).hexdigest();self.arch=architecture
        require(architecture in('amd64','arm64')and context['snapshot']==self.manifest['snapshot']and context['release']==self.manifest['release'])
        self.context=namespace.context(context);self.root,self.cache,self.work=namespace.paths(context,home)
        self.scope=namespace.directory(self.work/(self.scope_kind+'-'+architecture),self.root)
        self.mirrors=[]if mirrors is None else mirrors;self.opener=opener
        self.upload=storage_upload or remote_storage.upload;self.previous_source=previous_source
        self.log=log or phase_log.Log(architecture,context['attempt'],runner='server')
        self.plan_value=None;self.receipt=None;self.owned=set();self.reservation=None;self.raw_completed=False
    @timed('server_raw_plan')
    def plan(self,known_artifacts=None):
        self.plan_value=server_resources.plan(self.raw,self.arch,mirrors=self.mirrors,known_artifacts=known_artifacts,opener=self.opener)
        path=self.scope/'raw-plan.json'
        if path.exists():server_resources.validate_plan(self.raw,self.arch,json.loads(namespace.regular(path,4*1024**2).read_bytes()),mirrors=self.mirrors)
        self._write('raw-plan.json',self.plan_value,replace=True)
        return self.plan_value
    def _write(self,name,value,replace=False):
        path=namespace.unlinked(self.scope/name);raw=canonical(value)+b'\n'
        if path.exists():
            old=namespace.regular(path,4*1024**2).read_bytes()
            if old==raw:return path
            require(replace)
            fd,temporary_name=tempfile.mkstemp(prefix='.cnb-state-',dir=self.scope);temporary=Path(temporary_name)
            try:
                with os.fdopen(fd,'wb')as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
                os.replace(temporary,path);return path
            finally:temporary.unlink(missing_ok=True)
        with path.open('xb')as stream:stream.write(raw)
        path.chmod(0o600);return path
    def _missing(self):
        require(self.plan_value is not None)
        return server_resources.validate_plan(self.raw,self.arch,self.plan_value,mirrors=self.mirrors)
    @timed('disk_preflight')
    def preflight(self,receipt):
        server_archive._held_lock(self.root)
        missing=self._missing();require(isinstance(receipt,dict)and receipt.get('complete')is True and receipt.get('current_manifest_sha256')==self.hash)
        rows=receipt.get('resources');require(isinstance(rows,list)and len(rows)==len(missing))
        expected={item['path']:item for item in missing};resolved={};files={}
        for row in rows:
            original=row.get('artifact');require(isinstance(original,dict)and expected.get(original.get('path'))==original and original['path']not in resolved)
            checksum=row.get('sha256');size=row.get('bytes')
            require(isinstance(checksum,str)and re.fullmatch('[0-9a-f]{64}',checksum)and type(size)is int and 0<size<=MAX_RESOURCE
                and row.get('upstream_uri')==original['uri']and row.get('upstream_checksums')==inventory._checksums(original)
                and row.get('cas_path')=='blobs/sha256/'+checksum
                and(not original['sha256']or checksum==original['sha256']))
            require(checksum not in files or files[checksum]==size);files[checksum]=size
            item=copy.deepcopy(original);item['sha256']=checksum;inventory._checksums(item,require_complete=True);resolved[original['path']]=(item,size)
        require(set(resolved)==set(expected))
        incoming=0;self.owned=set()
        for checksum,size in files.items():
            path=namespace.unlinked(self.cache/'blobs/sha256'/checksum)
            if path.exists():require(namespace.regular(path,MAX_RESOURCE).stat().st_size==size and namespace.sha(path)==checksum)
            else:
                incoming+=size;self.owned.add(checksum)
        sizes=[row['bytes']for row in self.plan_value['resources']if row['disposition']=='reuse']+[size for _,size in resolved.values()]
        require(sizes)
        budget=self._space_budget(incoming,sizes,resolved);free=shutil.disk_usage(self.root).free
        require(free>=max(budget['required_transfer_live_bytes'],budget['required_package_live_bytes'],budget.get('required_publication_live_bytes',0)))
        self.budget=budget
        self.receipt=copy.deepcopy(receipt);self.resolved=resolved
        token=hashlib.sha256(canonical({'context':self.context,'architecture':self.arch,'manifest_sha256':self.hash,'files':files})).hexdigest()
        marker={'schema_version':1,'reservation_id':token,'owner_pid':os.getpid(),'context':self.context,'files':files,
                'manifest_sha256':self.hash,'incoming_bytes':incoming,'reserve_bytes':RESERVE}
        path=self.root/'.cnb-transfer-reservation.json'
        if path.exists():
            original_path=namespace.regular(path,2*1024**2);info=original_path.stat()
            require(info.st_mode&0o777==0o600)
            prior=json.loads(original_path.read_bytes())
            require(set(prior)=={'schema_version','reservation_id','owner_pid','context','files','manifest_sha256','incoming_bytes','reserve_bytes'}
                and prior['schema_version']==1 and re.fullmatch('[0-9a-f]{64}',prior['reservation_id'])
                and type(prior['owner_pid'])is int and prior['owner_pid']>0 and re.fullmatch('[0-9a-f]{64}',prior['manifest_sha256'])
                and isinstance(prior['files'],dict)and all(re.fullmatch('[0-9a-f]{64}',key)and type(size)is int and 0<size<=MAX_RESOURCE for key,size in prior['files'].items())
                and type(prior['incoming_bytes'])is int and 0<=prior['incoming_bytes']<=sum(prior['files'].values())
                and type(prior['reserve_bytes'])is int and prior['reserve_bytes']>=RESERVE)
            namespace.context(prior['context'])
            # The proven COMMON lease excludes an active prior transaction. Recover
            # only this owned valid marker; never kill its PID or delete CAS bytes.
            current=path.stat();require((current.st_dev,current.st_ino)==(info.st_dev,info.st_ino))
        self._reservation_path=path
        descriptor,temporary_name=tempfile.mkstemp(prefix='.cnb-reservation-',dir=self.root)
        temporary=Path(temporary_name)
        try:
            os.fchmod(descriptor,0o600)
            with os.fdopen(descriptor,'wb')as stream:
                stream.write(canonical(marker)+b'\n');stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,path)
            directory=os.open(self.root,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
            try:os.fsync(directory)
            finally:os.close(directory)
        finally:temporary.unlink(missing_ok=True)
        self.reservation=token
        return {'schema_version':1,'reservation_id':token,'files':files,'incoming_bytes':incoming,
            'available_bytes':free,'maximum_parallel_files':4,'ready':False,**budget}
    def _space_budget(self,incoming,sizes,resolved):
        largest=max(sizes);native_bytes=sum(sizes)
        archive_bound=native_bytes+4096*(len(sizes)+1)+len(self.raw)+native_bytes//1000+1024**2
        state_bound=3*len(self.raw)+8192*(len(sizes)+1)+65536
        require(state_bound<=4*1024**2)
        missing=[size for _,size in resolved.values()]
        reuse=[row['bytes']for row in self.plan_value['resources']if row['disposition']=='reuse']
        raw_transient=max([0,*missing,*[2*size for size in reuse]])
        metadata=3*state_bound
        return {'native_resource_bytes':native_bytes,'maximum_auth_resource_bytes':largest,'native_archive_bound':archive_bound,
            'required_transfer_live_bytes':incoming+raw_transient+metadata+RESERVE,
            'required_package_live_bytes':archive_bound+largest+metadata+RESERVE,
            'required_publication_live_bytes':archive_bound+metadata+RESERVE,
            'sdk_state_bound':state_bound,'metadata_live_bytes':metadata,'single_archive_lifecycle':True}
    def _binding(self,raw,tos_prefix):
        suffix='/releases/'+self.manifest['snapshot']+'/dependencies'
        mirror=self.manifest['dependency_mirror'];require(mirror.endswith(suffix));public=mirror[:-len(suffix)]
        return {'release':self.manifest['release'],'snapshot':self.manifest['snapshot'],'manifest_sha256':hashlib.sha256(raw).hexdigest(),
            'tos_prefix':tos_prefix,'public_base':public}
    def _publish(self,path,selector,manifest,profile,manifest_bytes=None,copy_from=None,source_record=None):
        raw=canonical(manifest)+b'\n' if manifest_bytes is None else manifest_bytes
        single=selector.get('kind')=='dependencies'
        if source_record is None:
            size=namespace.regular(path,1024**4).stat().st_size;checksum=namespace.sha(path)
        else:
            require(single);size=source_record['size'];checksum=source_record['sha256']
            require(type(size)is int and 0<size<=1024**4 and isinstance(checksum,str)and re.fullmatch('[0-9a-f]{64}',checksum))
            if path.exists():require(namespace.regular(path,1024**4).stat().st_size==size and namespace.sha(path)==checksum)
        envelope={key:profile[key]for key in('schema_version','tos_config_b64','tos_config_sha256','client_path','client_sha256')}
        envelope.update(source_path=str(path),source_sha256=checksum,source_size=size,disk_budget_bytes=(size if single else 2*size)+RESERVE,
            binding=self._binding(raw,profile['tos_prefix']),subject=selector)
        base_runner=remote_storage.ProcessRunner()
        def measured(argv,**kwargs):
            if argv[1]=='stat':phase='tos_stat';count=0
            elif argv[1]=='cp'and argv[2].startswith('tos://')and argv[3].startswith('tos://'):phase='tos_server_copy';count=size
            elif argv[1]=='cp'and argv[2].startswith('tos://'):phase='tos_authenticated_readback';count=size
            else:phase='tos_put';count=size
            with self.log.phase(phase,bytes=count):return base_runner(argv,**kwargs)
        import contextlib
        @contextlib.contextmanager
        def public_open(request,**kwargs):
            with self.log.phase('tos_public_readback',bytes=size):
                response=remote_storage_ranges.open_public(request,timeout=kwargs.get('timeout',60),max_bytes=size,expected_size=size)
                with response:yield response
        if copy_from is not None:
            if self.previous_source and copy_from.startswith(self.previous_source['dependency_mirror']+'/'):
                require(copy_from==self.previous_source['dependency_mirror']+'/'+selector['path'])
            else:
                require(copy_from==envelope['binding']['public_base']+'/'+selector['path'])
            result=remote_storage.copy_verified(envelope,raw,copy_from,verified_memfd_client_sha256=profile['verified_memfd_client_sha256'],runner=measured,public_open=public_open)
            result['source_ready_manifest_sha256']=self.previous_source['manifest_sha256']if self.previous_source and copy_from.startswith(self.previous_source['dependency_mirror']+'/')else None
            result['source_ready_lock_sha256']=self.previous_source['lock_sha256']if result['source_ready_manifest_sha256']else None
        else:
            result=self.upload(envelope,raw,verified_memfd_client_sha256=profile['verified_memfd_client_sha256'],runner=measured,public_open=public_open,
                **({'owned_archive_namespace':self.root}if single else{}))
        require(result.get('ok')is True and result.get('sha256')==checksum and result.get('size')==size
            and result.get('authenticated_whole_object_verified')is True and result.get('public_whole_object_verified')is True)
        return result
    def _complete_raw(self,profile):
        server_archive._held_lock(self.root)
        require(self.receipt is not None and self.reservation is not None)
        completed=copy.deepcopy(self.manifest);lookup={item['path']:item for item in completed['artifacts']};catalog=[]
        for row in self.plan_value['resources']:
            if row['disposition']=='reuse':lookup[row['artifact']['path']]['sha256']=row['sha256']
            else:lookup[row['artifact']['path']]['sha256']=self.resolved[row['artifact']['path']][0]['sha256']
        resources=namespace.directory(self.scope/'publish-resources',self.root)
        counts={}
        for item,_ in self.resolved.values():counts[item['sha256']]=counts.get(item['sha256'],0)+1
        for row in self.plan_value['resources']:
            original=row.get('original_artifact',row['artifact']);item=lookup[original['path']]
            target=self.manifest['dependency_mirror']+'/'+item['path']
            owned_temp=None
            if row['disposition']=='reuse':
                path=resources/item['sha256'];owned_temp=path
                materialize(row['source_url'],item,path,opener=self.opener)
            else:
                path=namespace.regular(self.cache/'blobs/sha256'/item['sha256'],MAX_RESOURCE)
            # Preserve the ORIGINAL upstream constraints before any immutable Put;
            # a newly computed SHA cannot replace a fixed upstream SHA.
            require(inventory._verify_file(path,inventory._checksums(original))==item['sha256'])
            require(inventory._verify_file(path,inventory._checksums(item,require_complete=True))==item['sha256'])
            try:
                size=path.stat().st_size;evidence=self._publish(path,{'kind':'raw','path':item['path']},completed,profile,copy_from=row['source_url']if row['disposition']=='reuse'and row['source_url']!=target else None)
            finally:
                if owned_temp is not None:owned_temp.unlink(missing_ok=True)
            require(evidence.get('url')==target)
            if row['disposition']=='missing':
                checksum=item['sha256'];counts[checksum]-=1
                if counts[checksum]==0 and checksum in self.owned:
                    require(namespace.sha(path)==checksum);path.unlink();self.owned.remove(checksum)
            catalog.append({'artifact':copy.deepcopy(item),'sha256':item['sha256'],'bytes':size,'url':target,'verification':evidence})
        expected={item['path']for item in self.manifest['artifacts']if self.arch in item['architectures']}
        require({row['artifact']['path']for row in catalog}==expected)
        self.raw_completed=True
        return completed,catalog
    def _sdk_resume(self,output):
        state_path=self.scope/'sdk-archive-state.json'
        if not state_path.exists():
            require(not output.exists());return None
        state=json.loads(namespace.regular(state_path,4*1024**2).read_bytes())
        require(state.get('schema_version')==1 and state.get('context')==self.context and state.get('manifest_sha256')==self.hash)
        part=state['part'];catalog=state['catalog']
        require(set(part)=={'base_manifest_sha256','artifacts','package'}and part['base_manifest_sha256']==self.hash)
        originals={row['path']:row for row in self.manifest['artifacts']if self.arch in row['architectures']}
        require(isinstance(part['artifacts'],list)and len(part['artifacts'])==len(originals))
        completed=copy.deepcopy(self.manifest);lookup={row['path']:row for row in completed['artifacts']};seen=set()
        for item in part['artifacts']:
            require(item['path']in originals and item['path']not in seen)
            server_archive._completed(originals[item['path']],item);lookup[item['path']]['sha256']=item['sha256'];seen.add(item['path'])
        require(seen==set(originals)and isinstance(catalog,list)and len(catalog)==len(originals))
        seen=set()
        for row in catalog:
            item=row['artifact'];path=item['path'];proof=row['verification']
            require(path in originals and path not in seen and item==lookup[path]and row['sha256']==item['sha256']
                and type(row['bytes'])is int and row['bytes']>0 and row['url']==self.manifest['dependency_mirror']+'/'+path
                and proof.get('ok')is True and proof.get('sha256')==item['sha256']and proof.get('size')==row['bytes']
                and proof.get('url')==row['url']and proof.get('authenticated_whole_object_verified')is True and proof.get('public_whole_object_verified')is True)
            seen.add(path)
        package=part['package'];require(package['kind']=='dependencies'and package['architecture']==self.arch and package['name']==output.name)
        expected_public=self._binding(self.raw,'tos://public-check/cnb')['public_base']
        require(isinstance(package['sha256'],str)and re.fullmatch('[0-9a-f]{64}',package['sha256'])and type(package['size'])is int
            and 0<package['size']<=self.budget['native_archive_bound']
            and package['url']==expected_public+'/releases/'+self.manifest['snapshot']+'/packages/'+package['sha256']+'/'+output.name)
        if output.exists():require(namespace.regular(output,1024**4).stat().st_size==package['size']and namespace.sha(output)==package['sha256'])
        for row in self.plan_value['resources']:
            if row['disposition']=='reuse':require(row['sha256']==lookup[row['artifact']['path']]['sha256'])
        return completed,catalog,copy.deepcopy(part)

    @timed('package_publication')
    def complete(self,profile):
        server_archive._held_lock(self.root)
        require(self.receipt is not None and self.reservation is not None)
        output=self.scope/('cnb-packages-'+self.arch+'.tar.gz')
        saved=self._sdk_resume(output)
        if saved is None:
            completed,catalog=self._complete_raw(profile)
            lookup={item['path']:item for item in completed['artifacts']}
            receipts={row['artifact']['path']:row for row in catalog}
            def provider(original,expected_path):
                item=copy.deepcopy(lookup[original['path']]);metadata=receipts[item['path']]
                expected_path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                materialize(metadata['url'],item,expected_path,opener=self.opener)
                require(expected_path.stat().st_size==metadata['bytes'])
                return item,expected_path
            with self.log.phase('server_pack',bytes=sum(row['bytes']for row in catalog)):
                part=server_archive.archive_dependencies(self.raw,self.arch,output,manifest_sha256=self.hash,
                    resource_provider=provider,namespace_dir=self.root,disk_budget_bytes=self.budget['required_package_live_bytes'])
            state={'schema_version':1,'manifest_sha256':self.hash,'context':self.context,'part':part,'catalog':catalog}
            require(len(canonical(state))+1<=self.budget['sdk_state_bound']);self._write('sdk-archive-state.json',state)
        else:
            completed,catalog,part=saved
            if self.plan_value['missing_count']and not self.raw_completed:completed,catalog=self._complete_raw(profile)
        package_manifest=copy.deepcopy(completed);package_manifest['packages']=[part['package']]
        package_publication=self._publish(output,{'kind':'dependencies','architecture':self.arch},package_manifest,profile,source_record=part['package'])
        require(package_publication['sha256']==part['package']['sha256']and package_publication['url']==part['package']['url'])
        # The complete package is now in TOS with authenticated and public full
        # readback; only this transaction's owned temporary archive is released.
        require(namespace.sha(output)==part['package']['sha256']);output.unlink()
        part['raw_resource_receipt']=self._publish_raw_receipt(completed,catalog,profile)
        self._write('part.json',part);self._write('phase-durations.json',self.log.summary(),replace=True);return part
    def _publish_raw_receipt(self,completed,catalog,profile):
        receipt={'schema_version':1,'purpose':'verified_raw_resource_catalog','base_manifest_sha256':self.hash,
            'base_manifest_payload':__import__('base64').b64encode(self.raw).decode(),'release':self.manifest['release'],'snapshot':self.manifest['snapshot'],
            'architecture':self.arch,'context':self.context,'objects':catalog,'complete':True,'ready':False}
        bound=getattr(self,'budget',{}).get('resource_receipt_bound')
        if bound is not None:require(len(canonical(receipt))+1<=bound)
        catalog_path=self._write('raw-resources.json',receipt)
        publication=self._publish(catalog_path,{'kind':'resource_receipt','name':'raw-resources.json'},completed,profile)
        return {'sha256':publication['sha256'],'size':publication['size'],'url':publication['url'],'architecture':self.arch}
    def close(self):
        path=getattr(self,'_reservation_path',None)
        if path is not None and path.exists():
            value=json.loads(namespace.regular(path,2*1024**2).read_bytes())
            if value.get('owner_pid')==os.getpid()and value.get('reservation_id')==self.reservation:path.unlink()


class Resources(Dependencies):
    """Online raw-only transaction; never builds SDK or image archives.

    Caller holds the same COMMON lease from plan through handoff, complete and
    close. Reuses the original raw SHA/source checks, server-copy and receipts.
    """
    scope_kind='resources'

    def plan(self,known_artifacts=None):
        server_archive._held_lock(self.root)
        return super().plan(known_artifacts)

    def _space_budget(self,incoming,sizes,resolved):
        missing=[size for _,size in resolved.values()]
        reused=[row['bytes']for row in self.plan_value['resources']if row['disposition']=='reuse']
        # Missing sources are already in CAS; reuse temporarily materializes one
        # source in addition to its one authenticated readback/copy-source check.
        transient=max([0,*missing,*[2*size for size in reused]])
        receipt_bound=3*len(self.raw)+8192*(len(sizes)+1)+65536
        require(receipt_bound<=remote_storage.MAX_MANIFEST)
        return {'native_resource_bytes':sum(sizes),'maximum_auth_resource_bytes':max(sizes),
            'native_archive_bound':0,'required_package_live_bytes':0,
            'required_transfer_live_bytes':incoming+transient+RESERVE,
            'required_publication_live_bytes':max(incoming+transient,2*receipt_bound)+RESERVE,
            'resource_receipt_bound':receipt_bound,'raw_only':True}

    @timed('raw_publication')
    def complete(self,profile):
        server_archive._held_lock(self.root)
        completed,catalog=self._complete_raw(profile)
        require(len(canonical(catalog))+len(self.raw)*2<=self.budget['resource_receipt_bound'])
        reference=self._publish_raw_receipt(completed,catalog,profile)
        part={'schema_version':1,'base_manifest_sha256':self.hash,'kind':'resources','architecture':self.arch,
            'artifacts':[copy.deepcopy(row['artifact'])for row in catalog],
            'resource_checks':[{'path':row['artifact']['path'],'sha256':row['sha256'],'bytes':row['bytes'],'url':row['url'],
                'reused':plan['disposition']=='reuse'or row['verification'].get('state')=='reused'}
                for plan,row in zip(self.plan_value['resources'],catalog)],
            'raw_resources':{'schema_version':1,**reference}}
        require(len(canonical(part))<=self.budget['resource_receipt_bound'])
        self._write('part.json',part);self._write('phase-durations.json',self.log.summary(),replace=True);return part

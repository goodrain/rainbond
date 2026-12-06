"""Prepared offline-set transaction; caller retains one COMMON server lease.

All data is referenced by explicit local path/SHA after B's existing public
handoff. It never resolves dependencies, builds platform images or mutates the
original online manifest/provenance. SDK and image parts must already be bound.
"""
import copy,hashlib,json,os,shutil
from pathlib import Path
import offline_continuation as contract
import offline_set,offline_delivery,platform_oci_cache,server_controller

class OfflineSet:
    def __init__(self,job,*,home=None,publisher=None,sdk_resolver=None,bootstrap_builder=None):
        self.job=copy.deepcopy(job);self.home=Path.home()if home is None else Path(home)
        self.namespace=self.home/'cnb-transfer';self.publisher=publisher;self.reservation=None
        self.cnb=job['cnb'];self.published=job['published'];self.metadata=Path(job['platform_metadata']);self.cache=Path(job['cache'])
        cnb=json.loads(offline_set.read_fixed(self.cnb));contract.verify_projection(cnb)
        pub=json.loads(offline_set.read_fixed(self.published));self.tag=offline_set.legacy.verify_contract(pub,cnb,self.cnb['sha256'])
        context=job['context'];self.execution=context['run_id']+'.'+str(context['attempt'])+'-pack'
        self.scope=server_controller.owned_root(self.tag,self.home,create=True,execution=self.execution)
        self.cnb_value=cnb;self.published_value=pub;self.platform=None;self.bootstrap={}
        self.sdk_resolver=sdk_resolver or server_controller.resolve_sdk_sources
        self.bootstrap_builder=bootstrap_builder or server_controller.prepare_bootstrap
        self.sdk_results={};self.sdk_receipt=None
        sizes={r['sha256']:r['size']for r in job.get('runtime_inputs',[])}
        sizes.update({r['sha256']:r['size']for r in job.get('bootstrap_inputs',[])})
        self.local_plain_bytes=0
        for spec in job['architectures'].values():
            for row in spec['local_assets']:
                size=sizes.get(row['sha256'])
                if size is None:size=offline_set.regular(row['path']).stat().st_size
                self.local_plain_bytes+=size
        binding={'cnb':self.cnb['sha256'],'platform_view':self.published['sha256'],'context':job['context'],
            'runtime':sorted(sizes.items()),'roi_source_commit':job['roi_source_commit'],'sdk_checker':job['sdk_checker']['sha256'],
            'compressor':job['compressor']['sha256'],'selection':job.get('selection',{}).get('sha256'),
            'runtime_modules_sha256':job.get('runtime_modules_sha256',{})}
        self.binding_sha256=hashlib.sha256(offline_set.canonical(binding)).hexdigest()
        self._proof('input-binding.json',binding)
    def _held(self):
        # pack_lease borrows an already held canonical lock; one outer transaction
        # must retain it across plan, receiver handoff, complete and cleanup.
        import server_archive
        server_archive._held_lock(self.namespace)
    def plan(self):
        self._held();plan=platform_oci_cache.plan(self.metadata,self.published,self.cnb,self.cache)
        by_digest={row['digest']:row for row in plan['required']};missing={row['digest']:row for row in plan['missing']}
        for row in self.job.get('runtime_inputs',[]):
            contract.require(set(row)=={'sha256','size'}and contract.HEX.fullmatch(row['sha256'])and type(row['size'])is int and 0<row['size']<=256*1024**2)
            digest='sha256:'+row['sha256'];value={'digest':digest,'size':row['size'],'sources':[{'kind':'runner','reference':row['sha256']}]}
            if digest in by_digest:contract.require(by_digest[digest]['size']==row['size']);continue
            by_digest[digest]=value;path=self.cache/'blobs/sha256'/row['sha256']
            if path.exists():contract.require(path.stat().st_size==row['size']and offline_set.sha(path)==row['sha256'])
            else:missing[digest]=value
        plan['required']=[by_digest[k]for k in sorted(by_digest)];plan['missing']=[missing[k]for k in sorted(missing)]
        self.plan_value=plan;return plan
    def preflight(self,receipt):
        self._held();expected={r['digest'][7:]:r['size']for r in self.plan_value['missing']}
        files={r['sha256']:r['size']for r in receipt['files']}
        contract.require(receipt.get('schema_version')==1 and files==expected and len(files)==len(receipt['files']))
        budget=offline_set.disk_plan(sum(files.values()),self.job['platform_archive_limit'],self.job['bootstrap_limit'],shutil.disk_usage(self.scope).free)
        incoming=sum(files.values());artifact_peak=incoming+min(incoming,512*1024**2)+128*1024+1024**3
        required=max(budget['required_free_bytes']+self.local_plain_bytes,artifact_peak)
        contract.require(budget['actual_free_bytes']>=required,'offline-set source/pack/readback budget exceeds free space')
        import namespace
        token=hashlib.sha256(namespace.canonical({'job_sha256':hashlib.sha256(namespace.canonical(self.job)).hexdigest(),'files':files})).hexdigest()
        namespace.reserve_marker(self.namespace,{'schema_version':1,'reservation_id':token,'owner_pid':os.getpid(),'context':self.job['context'],'files':files,
            'manifest_sha256':self.cnb['sha256'],'incoming_bytes':sum(files.values()),'reserve_bytes':1024**3})
        self.reservation=token
        return {'schema_version':1,'reservation_id':token,'files':files,'available_bytes':budget['actual_free_bytes'],'incoming_bytes':sum(files.values()),
                'required_transfer_live_bytes':incoming+1024**3,'required_package_live_bytes':required,'maximum_parallel_files':1,'ready':False}
    def _publish(self,kind,architecture,path,proof):
        contract.require(callable(self.publisher),'explicit verified content publisher required')
        size=path.stat().st_size;checksum=offline_set.sha(path)
        result=self.publisher(kind,architecture,path,proof)
        contract.require(result.get('sha256')==checksum and result.get('size')==size and result.get('authenticated_whole_object_verified')is True and result.get('public_whole_object_verified')is True)
        return result

    def resolve_sdk(self):
        self._held();result={}
        for arch in('amd64','arm64'):
            spec=self.job['architectures'][arch]
            if spec.get('sdk_proof'):
                result[arch]={'complete':True,'missing':[]};continue
            saved=self.scope/('sdk-'+arch+'-proof.json')
            if saved.exists():
                proof=json.loads(offline_set.read_fixed({'path':str(saved),'sha256':offline_set.sha(saved)}))
                native=next(r['sha256']for r in spec['local_assets']if r['name']=='verify-cnb')
                contract.require(proof.get('roi_source_commit')==self.job['roi_source_commit']and proof.get('native_verifier_sha256')==native
                    and proof.get('cnb_manifest_sha256')==self.cnb['sha256']and proof.get('platform_provenance_sha256')==self.published['sha256'])
                self._accept_sdk(arch,proof);result[arch]={'complete':True,'missing':[]};continue
            native=next(row['sha256']for row in spec['local_assets']if row['name']=='verify-cnb')
            value=self.sdk_resolver(self.job['sdk_checker'],arch,self.job['roi_source_commit'],native,self.cnb,self.published,self.scope,
                selection=self.job.get('selection'),execution=self.execution,home=self.home)
            for asset in value.get('proof',{}).get('assets',value.get('verified_existing_assets',[])):
                expected=self.job.get('sdk_expected_assets',{}).get(asset['name'].split('/',1)[1])
                if expected:contract.require(asset['sha256']==expected['sha256']and asset['bytes']==expected['size'],'fixed SDK chart changed after baseline derivation')
            self.sdk_results[arch]=value;result[arch]={'complete':value['complete'],'missing':value['missing']}
            if value['complete']:self._accept_sdk(arch,value['proof'])
        return {'complete':all(v['complete']for v in result.values()),'architectures':result}

    def _accept_sdk(self,arch,proof):
        contract.require(proof['sdk_plan']==self.job['sdk_plans'][arch],'original server SDK authority differs from prepared plan')
        item=self._proof('sdk-'+arch+'-proof.json',proof);spec=self.job['architectures'][arch];spec['sdk_proof']=item
        spec['sdk_remote_assets']=[{**{k:v for k,v in row.items()if k!='upstream_uri'},'source_proof_sha256':item['sha256']}for row in proof['assets']]

    def reserve_sdk(self,receipt):
        self._held();contract.require(receipt.get('schema_version')==1 and isinstance(receipt.get('files'),list))
        declared={};artifacts={'amd64':{},'arm64':{}}
        for row in receipt['files']:
            contract.require(set(row)=={'architecture','name','upstream_uri','sha256','size'}and row['architecture']in artifacts)
            arch=row['architecture'];missing={r['Name']:r for r in self.sdk_results[arch]['missing']}
            candidate=missing.get(row['name'],{}).get('repair_candidate')
            if candidate is not None:
                import calico_repair
                calico_repair.validate(candidate,missing[row['name']],require_publication=False,pending=True)
            permitted=[candidate['source']['url']]if candidate is not None else missing.get(row['name'],{}).get('URLs',[])
            contract.require(row['name']in missing and row['name']not in artifacts[arch]and row['upstream_uri']in permitted
                and contract.HEX.fullmatch(row['sha256'])and type(row['size'])is int and 0<row['size']<=16*1024**3)
            expected=missing[row['name']].get('SHA256')or missing[row['name']].get('resolved_sha256');contract.require(not expected or expected==row['sha256'])
            contract.require(declared.setdefault(row['sha256'],row['size'])==row['size'])
            artifacts[arch][row['name']]={'sha256':row['sha256'],'bytes':row['size'],'upstream_uri':row['upstream_uri']}
        for arch in artifacts:contract.require(set(artifacts[arch])=={r['Name']for r in self.sdk_results.get(arch,{}).get('missing',[])})
        incoming=sum(declared.values());largest=max(declared.values(),default=0);free=shutil.disk_usage(self.scope).free
        transfer_peak=incoming+min(incoming,512*1024**2)+128*1024+1024**3
        package_peak=incoming+2*largest+1024**3;contract.require(free>=max(transfer_peak,package_peak),'native SDK publication exceeds actual disk budget')
        token=hashlib.sha256(offline_set.canonical({'context':self.job['context'],'sdk_files':declared})).hexdigest()
        import namespace
        namespace.reserve_marker(self.namespace,{'schema_version':1,'reservation_id':token,'owner_pid':os.getpid(),'context':self.job['context'],
            'files':declared,'manifest_sha256':self.cnb['sha256'],'incoming_bytes':incoming,'reserve_bytes':1024**3})
        self.reservation=token;self.sdk_receipt=artifacts
        return {'schema_version':1,'reservation_id':token,'files':declared,'available_bytes':free,'incoming_bytes':incoming,
            'required_transfer_live_bytes':incoming+1024**3,'required_package_live_bytes':package_peak,'maximum_parallel_files':1}

    def complete_sdk(self):
        self._held();contract.require(self.sdk_receipt is not None)
        resolved_plans=copy.deepcopy(self.job['sdk_plans'])
        for arch,rows in self.sdk_receipt.items():
            for package in resolved_plans[arch]:
                candidate=self.sdk_results.get(arch,{}).get('repair_candidates',{}).get(package['Name'])
                if candidate is not None and candidate['source']['url']not in package['URLs']:package['URLs'].append(candidate['source']['url'])
        catalog={'schema_version':1,'kind':'rainbond-offline-roi-sdk-catalog','snapshot':self.cnb_value['snapshot'],'platform_tag':self.tag,
            'cnb_manifest_sha256':self.cnb['sha256'],'platform_provenance_sha256':self.published['sha256'],
            'sdk_plans':resolved_plans,'artifacts':self.sdk_receipt}
        self.sdk_catalog_bytes=offline_set.canonical(catalog)+b'\n'
        from offline_sdk import checksum_text
        checksums={}
        for rows in self.sdk_receipt.values():
            for name,row in rows.items():
                if name.startswith('sha256sum-'):
                    source=self.cache/'blobs/sha256'/row['sha256'];contract.require(offline_set.sha(source)==row['sha256'])
                    for name,digest in checksum_text(source.read_bytes()).items():contract.require(checksums.setdefault(name,digest)==digest)
        for arch,rows in self.sdk_receipt.items():
            value=self.sdk_results.get(arch)
            if not rows:continue
            assets=list(value['verified_existing_assets']);repairs={}
            for name,row in rows.items():
                source=self.cache/'blobs/sha256'/row['sha256']
                contract.require(source.stat().st_size==row['bytes']and offline_set.sha(source)==row['sha256'])
                if name in checksums:contract.require(row['sha256']==checksums[name],'actual original SDK checksum text differs')
                target=self.scope/name;contract.require(not target.exists());shutil.copyfile(source,target);target.chmod(0o400)
                publication=self._publish('roi_sdk',arch+'/'+name,target,row);target.unlink()
                candidate=value.get('repair_candidates',{}).get(name)
                if candidate is not None:
                    import calico_repair
                    original=next(p for p in self.job['sdk_plans'][arch]if p['Name']==name)
                    repairs[name]=calico_repair.published(candidate,original,row['bytes'],publication)
                assets.append({'name':'offline-packages/'+name,'url':publication['url'],'sha256':row['sha256'],'bytes':row['bytes'],'upstream_uri':row['upstream_uri']})
            native=next(r['sha256']for r in self.job['architectures'][arch]['local_assets']if r['name']=='verify-cnb')
            proof={'schema_version':1,'kind':'native-roi-sdk-source','architecture':arch,'roi_source_commit':self.job['roi_source_commit'],
                'native_verifier_sha256':native,'cnb_manifest_sha256':self.cnb['sha256'],'platform_provenance_sha256':self.published['sha256'],
                'sdk_plan':self.job['sdk_plans'][arch],'assets':sorted(assets,key=lambda r:r['name'])}
            if repairs:proof['schema_version']=2;proof['repairs']=repairs
            self._accept_sdk(arch,proof)
        return {'complete':True,'sdk_archives_rebuilt':False,'new_content_addressed_assets':sum(len(v)for v in self.sdk_receipt.values())}
    def complete(self,profile=None):
        self._held();contract.require(self.reservation is not None)
        checkpoint=self.scope/'complete-result.json'
        if checkpoint.exists():
            value=json.loads(offline_set.read_fixed({'path':str(checkpoint),'sha256':offline_set.sha(checkpoint)}))
            contract.require(value['input_binding_sha256']==self.binding_sha256 and value['result']['ready']is False)
            return {**value['result'],'checkpoint_reused':True}
        contract.require(all(s.get('sdk_proof')for s in self.job['architectures'].values()),'native SDK source phase is incomplete')
        missing=self.plan()['missing'];contract.require(not missing,'exact19/runtime CAS remains incomplete')
        budget=offline_set.disk_plan(0,self.job['platform_archive_limit'],self.job['bootstrap_limit'],shutil.disk_usage(self.scope).free)
        contract.require(budget['actual_free_bytes']>=budget['required_free_bytes']+self.local_plain_bytes)
        platform_path=self.scope/platform_oci_cache.NAME
        proof_file=self.scope/'platform-proof.json'
        if proof_file.exists()and platform_path.exists():
            proof=json.loads(offline_set.read_fixed({'path':str(proof_file),'sha256':offline_set.sha(proof_file)}))
            contract.require(proof['cnb_manifest_sha256']==self.cnb['sha256']and proof['platform_provenance_sha256']==self.published['sha256']
                and platform_path.stat().st_size==proof['artifact']['bytes']and offline_set.sha(platform_path)==proof['artifact']['sha256'])
        else:
            proof=server_controller.make_platform(self.metadata,self.published,self.cnb,self.cache,self.scope,compressor=self.job['compressor']['path'],
                compressor_sha256=self.job['compressor']['sha256'],max_output_bytes=self.job['platform_archive_limit'],execution=self.execution,home=self.home)
        # The common archive is never embedded in both bootstraps.
        platform_item=self._proof('platform-proof.json',proof)
        outputs={}
        for arch in('amd64','arm64'):
            spec=self.job['architectures'][arch]
            remote={'architecture':arch,'assets':copy.deepcopy(spec['sdk_remote_assets'])}
            for row in offline_set.legacy.selected_cnb_packages(self.cnb_value,arch):remote['assets'].append({'name':'offline-packages/'+row['name'],'url':row['url'],'sha256':row['sha256'],'bytes':row['size'],'source_proof_sha256':self.cnb['sha256']})
            remote['assets'].append({'name':'offline-packages/rainbond-images-'+arch+'.tar.zst','url':proof['artifact']['url'],'sha256':proof['artifact']['sha256'],'bytes':proof['artifact']['bytes'],'source_proof_sha256':platform_item['sha256']})
            remote_item=self._proof('remote-'+arch+'.json',remote)
            prior=self.scope/arch/'bootstrap-proof.json'
            if prior.exists():
                bootstrap=json.loads(offline_set.read_fixed({'path':str(prior),'sha256':offline_set.sha(prior)}))
                archive=self.scope/arch/bootstrap['bootstrap']['name']
                contract.require(bootstrap['cnb_manifest_sha256']==self.cnb['sha256']and bootstrap['published_sha256']==self.published['sha256']
                    and archive.stat().st_size==bootstrap['bootstrap']['bytes']and offline_set.sha(archive)==bootstrap['bootstrap']['sha256'])
            else:
                incomplete=self.scope/arch
                if incomplete.exists():
                    contract.require(not incomplete.is_symlink()and all(not p.is_symlink()for p in incomplete.rglob('*')))
                    shutil.rmtree(incomplete) # Only this bound execution's unpublished bootstrap workspace.
                bootstrap=self.bootstrap_builder(self.published,self.cnb,remote_item,spec['local_assets'],self.job['roi_source_commit'],self.scope/arch,
                    source_proofs=[spec['sdk_proof'],platform_item],sdk_checker=self.job['sdk_checker'],selection=self.job.get('selection'),execution=self.execution,
                    max_bootstrap_bytes=self.job['bootstrap_limit'],home=self.home)
            contract.require(bootstrap['bootstrap']['bytes']<=self.job['bootstrap_limit'],'bootstrap exceeded the fixed budget')
            item=self._proof('bootstrap-'+arch+'-proof.json',bootstrap);path=self.scope/arch/bootstrap['bootstrap']['name']
            outputs[arch]={'proof':item,'path':str(path),'prepared':bootstrap}
        raw=offline_delivery.document(self.published,self.cnb,platform_item,{a:v['proof']for a,v in outputs.items()})
        document=self.scope/(self.tag+'-offline-set.json')
        if document.exists():contract.require(document.read_bytes()==raw)
        else:document.write_bytes(raw);document.chmod(0o400)
        self.document_bytes=raw
        self._publish('platform_images','all',platform_path,proof)
        contract.require(offline_set.sha(platform_path)==proof['artifact']['sha256'])
        for arch,row in outputs.items():
            path=Path(row['path']);row['publication']=self._publish('bootstrap',arch,path,row['prepared'])
            contract.require(offline_set.sha(path)==row['prepared']['bootstrap']['sha256'])
            del row['prepared'];del row['path']
        result=self._publish('offline_set','all',document,{'sha256':hashlib.sha256(raw).hexdigest()})
        metadata_outputs=self._publish_metadata(raw,result,proof)
        # This contains no Ready/native assertion. Finalize only after real consumers.
        value={'schema_version':1,'offline_set':result,'platform_proof':platform_item,'bootstraps':outputs,'metadata':metadata_outputs,'original_online_manifest_sha256':self.cnb_value['offline_continuation']['original_online_manifest_sha256'],'ready':False,'native_acceptance_pending':['amd64','arm64']}
        self._proof('complete-result.json',{'input_binding_sha256':self.binding_sha256,'result':value})
        platform_path.unlink()
        for arch,row in outputs.items():(self.scope/arch/(self.tag+'-'+arch+'-bootstrap.tar.gz')).unlink()
        return value

    def _publish_metadata(self,offline_raw,offline_receipt,platform_proof):
        spec=self.job.get('continuation')
        if spec is None:return {}
        def reference(raw,name):
            digest=hashlib.sha256(raw).hexdigest()
            return {'url':'https://buildpack.rainbond.com/cnb/releases/'+self.cnb_value['snapshot']+'/packages/'+digest+'/'+self.tag+'-'+name,'sha256':digest,'size':len(raw)}
        cnb_raw=offline_set.read_fixed(self.cnb);pub_raw=offline_set.read_fixed(self.published)
        descriptor=copy.deepcopy(spec['descriptor_base'])
        descriptor.update(offline_cnb=reference(cnb_raw,'cnb-offline.json'),platform_view=reference(pub_raw,'platform-view.json'),
            offline_set={'url':offline_receipt['url'],'sha256':hashlib.sha256(offline_raw).hexdigest(),'size':len(offline_raw)},
            state='uploaded_native_acceptance_pending',ready=False,online_mutated=False,
            platform_artifacts=[dict(architecture=arch,**platform_proof['artifact'])for arch in('amd64','arm64')])
        if spec.get('baseline')is not None:descriptor['baseline_selection']=reference(offline_set.read_fixed(spec['baseline']),'baseline-selection.json')
        if spec.get('source_materials')is not None:descriptor['source_materials']=reference(offline_set.read_fixed(spec['source_materials']),'source-materials.tar.gz')
        descriptor['roi_sdk_sources']={arch:reference(offline_set.read_fixed(self.job['architectures'][arch]['sdk_proof']),'roi-sdk-'+arch+'-proof.json')for arch in('amd64','arm64')}
        contract.require(descriptor['original_online_manifest_sha256']==self.cnb_value['offline_continuation']['original_online_manifest_sha256']
            and descriptor['platform_provenance_sha256']==self.cnb_value['offline_continuation']['original_platform_provenance_sha256'])
        bodies={'cnb-offline.json':cnb_raw,'platform-view.json':pub_raw,'offline-continuation.json':offline_set.canonical(descriptor)+b'\n'}
        if spec.get('baseline')is not None:bodies['baseline-selection.json']=offline_set.read_fixed(spec['baseline'])
        if spec.get('source_materials')is not None:bodies['source-materials.tar.gz']=offline_set.read_fixed(spec['source_materials'])
        bodies.update({'roi-sdk-'+arch+'-proof.json':offline_set.read_fixed(self.job['architectures'][arch]['sdk_proof'])for arch in('amd64','arm64')})
        catalog={'schema_version':1,'kind':'rainbond-offline-metadata-catalog','snapshot':self.cnb_value['snapshot'],'platform_tag':self.tag,
            'cnb_manifest_sha256':self.cnb['sha256'],'platform_provenance_sha256':self.published['sha256'],
            'artifacts':{name:{'sha256':hashlib.sha256(body).hexdigest(),'bytes':len(body)}for name,body in bodies.items()}}
        self.metadata_catalog_bytes=offline_set.canonical(catalog)+b'\n';outputs={}
        for name,body in bodies.items():
            path=self.scope/(self.tag+'-'+name)
            if path.exists():contract.require(path.read_bytes()==body)
            else:path.write_bytes(body);path.chmod(0o400)
            outputs[name]=self._publish('metadata',name,path,catalog['artifacts'][name])
        return outputs
    def _proof(self,name,value):
        path=self.scope/name;raw=offline_set.canonical(value)+b'\n'
        if path.exists():contract.require(offline_set.read_fixed({'path':str(path),'sha256':hashlib.sha256(raw).hexdigest()})==raw)
        else:path.write_bytes(raw);path.chmod(0o600)
        return {'path':str(path),'sha256':hashlib.sha256(raw).hexdigest()}
    def close(self):
        path=self.namespace/'.cnb-transfer-reservation.json'
        if self.reservation and path.exists():
            import namespace
            value=json.loads(namespace.regular(path,4*1024**2).read_bytes())
            if value.get('owner_pid')==os.getpid()and value.get('reservation_id')==self.reservation:path.unlink()


class MetadataSet(OfflineSet):
    """Publish only new small final records; no archive construction or mutation."""
    def __init__(self,job,*,home=None,publisher=None):
        self.job=copy.deepcopy(job);self.home=Path.home()if home is None else Path(home);self.namespace=self.home/'cnb-transfer'
        self.publisher=publisher;self.reservation=None;self.cnb=job['cnb'];self.published=job['published'];self.cache=Path(job['cache'])
        self.cnb_value=json.loads(offline_set.read_fixed(self.cnb));contract.verify_projection(self.cnb_value)
        self.published_value=json.loads(offline_set.read_fixed(self.published));self.tag=offline_set.legacy.verify_contract(self.published_value,self.cnb_value,self.cnb['sha256'])
        ctx=job['context'];self.execution=ctx['run_id']+'.'+str(ctx['attempt'])+'-metadata'
        self.scope=server_controller.owned_root(self.tag,self.home,create=True,execution=self.execution)
        self.local_plain_bytes=0;self.job.update(platform_archive_limit=1,bootstrap_limit=1)
        contract.require(set(job['metadata'])<= {'native-acceptance.json','continuation-result.json','original-platform-parent.json','publication-receipts.json','native-amd64.json','native-arm64.json'}and job['metadata'])
    def plan(self):
        self._held();required=[];missing=[]
        for row in self.job.get('runtime_inputs',[]):
            value={'digest':'sha256:'+row['sha256'],'size':row['size'],'sources':[{'kind':'runner','reference':row['sha256']}]};required.append(value)
            path=self.cache/'blobs/sha256'/row['sha256']
            if path.exists():contract.require(path.stat().st_size==row['size']and offline_set.sha(path)==row['sha256'])
            else:missing.append(value)
        self.plan_value={'required':required,'missing':missing};return self.plan_value
    def resolve_sdk(self):return {'complete':True,'architectures':{}}
    def complete(self,profile=None):
        self._held();contract.require(self.reservation is not None and not self.plan()['missing'])
        descriptor=json.loads(offline_set.read_fixed(self.job['descriptor']))
        contract.require(descriptor['offline_cnb']['sha256']==self.cnb['sha256']and descriptor['platform_view']['sha256']==self.published['sha256'])
        bodies={name:offline_set.read_fixed(ref)for name,ref in self.job['metadata'].items()}
        for name,body in bodies.items():
            value=json.loads(body)
            if name=='native-acceptance.json':
                contract.require(value.get('kind')=='offline-continuation-native-acceptance'and value.get('offline_delivery_verified')is True
                    and value.get('offline_continuation_sha256')==self.job['descriptor']['sha256']
                    and value.get('original_online_manifest_sha256')==descriptor['original_online_manifest_sha256']
                    and value.get('platform_provenance_sha256')==descriptor['platform_provenance_sha256']
                    and set(value.get('native_receipts_sha256',{}))=={'amd64','arm64'})
            elif name=='original-platform-parent.json':contract.validate_producer(value,descriptor['original_platform_producer'])
            elif name=='publication-receipts.json':contract.require(value.get('ready')is False and 'offline_set'in value and 'metadata'in value)
            elif name in('native-amd64.json','native-arm64.json'):
                contract.require(value.get('kind')=='rainbond-offline-native-consumer'and value.get('architecture')==name[7:-5]
                    and value.get('offline_continuation_sha256')==self.job['descriptor']['sha256']
                    and value.get('original_roi_binary_help_executed')is True and value.get('platform19_graph_verified')is True)
            else:contract.require(value.get('kind')=='rainbond-offline-continuation-result'and value.get('schema_version')==2
                and value.get('ready')is True and value.get('formal_release')is False and value.get('customer_deployed')is False)
        catalog={'schema_version':1,'kind':'rainbond-offline-metadata-catalog','snapshot':self.cnb_value['snapshot'],'platform_tag':self.tag,
            'cnb_manifest_sha256':self.cnb['sha256'],'platform_provenance_sha256':self.published['sha256'],
            'artifacts':{name:{'sha256':hashlib.sha256(body).hexdigest(),'bytes':len(body)}for name,body in bodies.items()}}
        self.metadata_catalog_bytes=offline_set.canonical(catalog)+b'\n';result={}
        for name,body in bodies.items():
            path=self.scope/(self.tag+'-'+name)
            if path.exists():contract.require(path.read_bytes()==body)
            else:path.write_bytes(body);path.chmod(0o400)
            result[name]=self._publish('metadata',name,path,catalog['artifacts'][name])
        return {'metadata':result,'ready':True,'formal_release':False,'customer_deployed':False}

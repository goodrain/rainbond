"""Append-only offline metadata from exact accepted online inputs; no resolve/build.

Legacy online validation is supplied by the checked-out runtime; schema2
candidates also bind their original lock bytes to online.verify_candidate.
Original manifest/lock/SDK/platform evidence bytes are retained by hash, never
rewritten into a successful producer or silently rebound to a new descriptor.
"""
import argparse,base64,copy,hashlib,json,re
from pathlib import Path

HEX=re.compile(r'[0-9a-f]{64}\Z')
ARCHES=('amd64','arm64')
PAIRS={('dependencies','amd64'),('dependencies','arm64'),('images','all')}
MAX_META=8*1024**2


def require(ok,reason='offline continuation binding rejected'):
    if not ok:raise ValueError(reason)


def sha(raw):return hashlib.sha256(raw).hexdigest()
def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


def fixed(root,ref):
    require(isinstance(ref,dict)and set(ref)=={'path','sha256'}and isinstance(ref['sha256'],str)and HEX.fullmatch(ref['sha256']))
    p=Path(root)/ref['path'];require(not Path(ref['path']).is_absolute()and'..'not in Path(ref['path']).parts)
    require(not any(x.is_symlink()for x in(p,*p.parents))and p.is_file()and p.stat().st_nlink==1 and 0<p.stat().st_size<=MAX_META)
    raw=p.read_bytes();require(sha(raw)==ref['sha256'],'original input bytes or SHA drifted');return raw


def dependency_identity(manifest,arch):
    rows=[]
    for value in manifest['artifacts']:
        if arch not in value['architectures']:continue
        item=copy.deepcopy(value);item['architectures']=[arch];rows.append(item)
    return sorted(rows,key=lambda r:r['path'])


def raw_catalog_receipts(source,part,proof,completed,arch):
    """Read the unchanged server_driver catalog, retaining its original binding."""
    require(type(proof.get('schema_version'))is int and proof['schema_version']==1
        and proof.get('purpose')=='verified_raw_resource_catalog'and proof.get('complete')is True
        and proof.get('ready')is False and proof.get('architecture')==arch
        and proof.get('snapshot')==source['snapshot']and proof.get('release')==source['release']
        and proof.get('base_manifest_sha256')==part['base_manifest_sha256'],
        'original raw catalog identity differs')
    payload=proof.get('base_manifest_payload');require(isinstance(payload,str),'original raw catalog source bytes missing')
    raw=base64.b64decode(payload,validate=True)
    require(sha(raw)==part['base_manifest_sha256']and json.loads(raw)==source,'original raw catalog source bytes differ')
    objects=proof.get('objects');require(isinstance(objects,list)and len(objects)==len(completed),'original raw catalog inventory differs')
    rows=[];seen=set()
    for row in objects:
        require(isinstance(row,dict)and isinstance(row.get('artifact'),dict),'original raw catalog object malformed')
        artifact=copy.deepcopy(row['artifact']);path=artifact.get('path')
        require(isinstance(path,str)and path in completed and path not in seen,'original raw catalog path differs')
        seen.add(path);artifact['architectures']=[arch]
        verification=row.get('verification',{});url=source['dependency_mirror']+'/'+path
        require(artifact==completed[path]and row.get('sha256')==completed[path]['sha256']
            and type(row.get('bytes'))is int and row['bytes']>0 and row.get('url')==url
            and isinstance(verification,dict)and verification.get('ok')is True
            and verification.get('sha256')==row['sha256']and type(verification.get('size'))is int and verification['size']==row['bytes']
            and verification.get('url')==url and verification.get('authenticated_whole_object_verified')is True
            and verification.get('public_whole_object_verified')is True,'original raw catalog bytes/readback differ')
        rows.append({'path':path,'sha256':row['sha256'],'bytes':row['bytes'],'verified':True})
    return rows


def sdk_coverage(source,part,current,arch,resource_proof=None):
    """Validate the original full claim, then require every active raw byte path.

    Builder/catalog/buildpack projection may change. The original SDK descriptor,
    its extra files, archive URL and hash remain its original facts.
    """
    original=dependency_identity(source,arch);required=dependency_identity(current,arch)
    rows=part['artifacts'];require(isinstance(rows,list))
    completed={row['path']:copy.deepcopy(row)for row in rows}
    require(len(completed)==len(rows)==len(original)and set(completed)=={r['path']for r in original},'original SDK part inventory differs from original source')
    for row in original:
        value=completed[row['path']];value['architectures']=[arch]
        require(HEX.fullmatch(value.get('sha256','')),'original SDK part lacks complete raw SHA256')
        require({k:v for k,v in row.items()if k!='sha256'}=={k:v for k,v in value.items()if k!='sha256'},'original SDK provenance metadata changed')
        require(not row['sha256']or row['sha256']==value['sha256'],'original SDK raw SHA claim changed')
    sizes={}
    if resource_proof is not None:
        require(isinstance(resource_proof,dict),'original resource receipt must be an object')
        if 'proof'in resource_proof:
            require(resource_proof.get('part')==part,'resource receipt envelope differs from original SDK part')
            resource_proof=resource_proof['proof']
        require(resource_proof.get('complete')is True and resource_proof.get('architecture')==arch
            and resource_proof.get('base_manifest_sha256')==part['base_manifest_sha256']and resource_proof.get('snapshot')==source['snapshot'],
            'original SDK resource receipt binding differs')
        receipts=raw_catalog_receipts(source,part,resource_proof,completed,arch)if resource_proof.get('purpose')=='verified_raw_resource_catalog'else resource_proof['resources']
        require(isinstance(receipts,list)and len(receipts)==len(completed))
        for row in receipts:
            path=row['path'];require(path in completed and path not in sizes and row.get('verified')is True
                and type(row.get('bytes'))is int and row['bytes']>0 and row.get('sha256')==completed[path]['sha256'],
                'original per-path SDK bytes/SHA receipt differs')
            sizes[path]=row['bytes']
    missing=[];changed=[];metadata=[];covered=[];unproven=[]
    ignored={'architectures','buildpack','size'}
    for row in required:
        path=row['path'];prior=completed.get(path)
        if prior is None:missing.append(path);continue
        require(HEX.fullmatch(row.get('sha256','')),'current active raw SHA256 must be fixed before SDK reuse')
        fields=sorted(k for k in(set(prior)|set(row))-ignored if prior.get(k)!=row.get(k))
        if fields:changed.append({'path':path,'fields':fields})
        elif path not in sizes:unproven.append(path)
        elif 'size'in row and row['size']!=sizes[path]:changed.append({'path':path,'fields':['bytes']})
        else:
            covered.append({'path':path,'bytes':sizes[path],'sha256':row['sha256']})
            if prior.get('buildpack')!=row.get('buildpack'):metadata.append(path)
    return {'complete':not missing and not changed and not unproven,'architecture':arch,'required_artifact_count':len(required),
        'covered_artifact_count':len(covered),'covered_artifacts':covered,'unproven_byte_paths':unproven,
        'archive_extra_artifact_count':len(set(completed)-{r['path']for r in required}),
        'missing_paths':missing,'changed_raw_paths':changed,'buildpack_metadata_only_paths':metadata,
        'active_raw_inventory_sha256':sha(canonical([{k:v for k,v in r.items()if k not in ignored}for r in required]))}


def validate_producer(records,expected,*,require_run_success=True):
    require(isinstance(records,dict)and set(records)=={'run','jobs'})
    run=records['run'];status=run.get('status');conclusion=run.get('conclusion')
    require((status=='completed'and conclusion in('success','failure','cancelled','neutral','skipped','timed_out','action_required','stale','startup_failure'))
        or(status in('queued','in_progress','waiting','requested','pending')and conclusion is None),'invalid original producer state')
    require((not require_run_success or status=='completed'and conclusion=='success')
        and str(run.get('id'))==str(expected['run_id'])and run.get('run_attempt')==expected['attempt']
        and run.get('head_sha')==expected['source_sha']and run.get('path')==expected['workflow_path']
        and run.get('repository',{}).get('full_name')==expected['repository'],'actual producer run is not the requested successful source')
    require(isinstance(expected.get('jobs'),dict)and expected['jobs']and len(set(expected['jobs'].values()))==len(expected['jobs']))
    jobs=records['jobs'];require(isinstance(jobs,list));by_id={str(j['id']):j for j in jobs};require(len(by_id)==len(jobs))
    for job_id in expected['jobs'].values():
        j=by_id.get(str(job_id),{});require(j.get('status')=='completed'and j.get('conclusion')=='success'
            and str(j.get('run_id'))==str(expected['run_id'])and j.get('run_attempt')==expected['attempt'],'actual required producer job failed or differs')
    return True


def validate_inputs(request,root,*,online_validator):
    import offline_inputs
    require(request.get('schema_version')==1 and request.get('kind')=='offline-continuation-request')
    mode=request.get('mode','test');require(mode in('test','production'),'explicit test/production input contract required')
    originals={name:fixed(root,request[name])for name in('online_manifest','lock','platform_provenance','platform_producer_records')}
    online=json.loads(originals['online_manifest']);lock=json.loads(originals['lock']);published=json.loads(originals['platform_provenance'])
    require(online.get('packages')==[] and online.get('lock_sha256')==sha(originals['lock']))
    require(lock.get('release')==online['release']and request['snapshot']==online['snapshot'])
    require(offline_inputs.bind_online_validator(originals['lock'],online_validator)(online)is True,'original online native/security acceptance has not passed')
    require(published.get('cnb_manifest_sha256')==sha(originals['online_manifest'])and published.get('cnb_snapshot')==online['snapshot'])
    require(len(published.get('images',{}))==8 and len(published.get('baseline_images',{}))==11
            and len(set(published['images'])|set(published['baseline_images']))==19,'actual eight plus eleven image set required')
    require(published.get('tag')==request['platform_tag'])
    require(published.get('test_only')is True if mode=='test'else published.get('test_only')is not True,'ordinary producer cannot be relabeled test-only')
    if request.get('caller'):
        caller=request['caller'];producer=request['platform_producer']
        require((caller['repository'],str(caller['run_id']))!=(producer['repository'],str(producer['run_id'])),
            'continuation cannot synchronously wait on its own caller')
    validate_producer(json.loads(originals['platform_producer_records']),request['platform_producer'],require_run_success=False)
    return originals,online,lock,published


def select_cnb_parts(request,root,online,online_sha,*,new_production=False):
    selected=[];evidence=[];missing=[]
    for pair in sorted(PAIRS):
        key=pair[0]+'-'+pair[1];entry=request.get('cnb_parts',{}).get(key)
        if entry is None:missing.append({'kind':pair[0],'architecture':pair[1]});continue
        source_raw=fixed(root,entry['source_manifest']);part_raw=fixed(root,entry['part']);producer_raw=fixed(root,entry['producer_records'])
        source=json.loads(source_raw);part=json.loads(part_raw);package=part['package']
        require(part.get('base_manifest_sha256')==sha(source_raw))
        require((package.get('kind'),package.get('architecture'))==pair and isinstance(package.get('sha256'),str)and HEX.fullmatch(package['sha256'])
                and type(package.get('size'))is int and package['size']>0)
        mirror=source['dependency_mirror'];public=mirror[:-len('/dependencies')]
        name='cnb-'+('packages'if pair[0]=='dependencies'else'images')+'-'+pair[1]+'.tar.gz'
        require(package.get('name')==name and package.get('url')==public+'/packages/'+package['sha256']+'/'+name)
        if pair[0]=='dependencies':
            resource_raw=fixed(root,entry['resource_proof'])if entry.get('resource_proof')else None
            coverage=sdk_coverage(source,part,online,pair[1],json.loads(resource_raw)if resource_raw else None)
            validate_producer(json.loads(producer_raw),entry['producer'],require_run_success=False)
            if new_production:
                require(sha(source_raw)==online_sha and dependency_identity(source,pair[1])==dependency_identity(online,pair[1]),'new SDK part must use the exact current manifest')
                coverage['complete']=True;coverage['source']='new-production-bound-to-exact-current-manifest'
            if not coverage['complete']:
                missing.append({'kind':pair[0],'architecture':pair[1]});continue
            # Original SDK producer stays associated with its own original bytes.
            association={'kind':'sdk-original-byte-reuse','source_manifest_sha256':sha(source_raw),'source_part_sha256':sha(part_raw),'producer_records_sha256':sha(producer_raw),'current_online_manifest_sha256':online_sha,'architecture':pair[1],'original_run_conclusion':json.loads(producer_raw)['run']['conclusion'],'whole_run_promoted_to_success':False,
                'source_snapshot':source['snapshot'],'current_snapshot':online['snapshot'],'coverage':coverage,'original_archive_rewritten':False}
            if new_production:association['kind']='new-sdk-part-current-manifest'
            if resource_raw:association['original_resource_proof_sha256']=sha(resource_raw)
        else:
            require(source.get('snapshot')==online['snapshot'])
            require(source.get('images')==online['images']and source.get('image_architectures')==online['image_architectures'])
            if sha(source_raw)!=online_sha or entry.get('association'):
                link_raw=fixed(root,entry['association']);link=json.loads(link_raw)
                require(link.get('purpose')=='explicit_identical_image_graph_candidate_reuse'and link.get('current_manifest_sha256')==online_sha
                    and link.get('source_manifest_sha256')==sha(source_raw)and link.get('archive')==package
                    and link['source_evidence']['source-image-part.json']['sha256']==sha(part_raw)
                    and link['source_evidence']['source-registry-producer.json']['sha256']==sha(producer_raw))
                require('source_evidence_root'in entry,'image reuse needs original immutable evidence bundle')
                import server_image_reuse
                regenerated=server_image_reuse.associate(fixed(root,request['online_manifest']),Path(root)/entry['source_evidence_root'],allowed_metadata_fields=link['allowed_metadata_fields'])
                require(all(link.get(k)==v for k,v in regenerated.items()),'candidate reuse association cannot replace original source validation')
                association={'kind':'explicit-image-graph-association','association_sha256':sha(link_raw),'source_manifest_sha256':sha(source_raw),'source_part_sha256':sha(part_raw),'producer_records_sha256':sha(producer_raw),'current_online_manifest_sha256':online_sha}
            else:
                validate_producer(json.loads(producer_raw),entry['producer'],require_run_success=False)
                association={'kind':'new-image-archive-part','source_manifest_sha256':online_sha,'source_part_sha256':sha(part_raw),'producer_records_sha256':sha(producer_raw)}
        selected.append(copy.deepcopy(package));evidence.append(association)
    return selected,evidence,missing


def plan(request,root,*,online_validator):
    originals,online,lock,published=validate_inputs(request,root,online_validator=online_validator)
    packages,evidence,missing=select_cnb_parts(request,root,online,sha(originals['online_manifest']))
    return {'schema_version':1,'kind':'offline-continuation-plan','snapshot':online['snapshot'],'release':online['release'],'platform_tag':published['tag'],
        'online_manifest_sha256':sha(originals['online_manifest']),'lock_sha256':sha(originals['lock']),
        'platform_provenance_sha256':sha(originals['platform_provenance']),'platform_producer_records_sha256':sha(originals['platform_producer_records']),
        'original_platform_producer':copy.deepcopy(request['platform_producer']),
        'mode':request.get('mode','test'),'cnb_packages':packages,'cnb_part_associations':evidence,'missing_cnb_parts':missing,'dependencies_reselected':False,
        'online_mutation_required':False,'ready':False,'requires_server_platform19':True,'requires_native_acceptance':list(ARCHES)}


def project_cnb(request,root,*,online_validator):
    result=plan(request,root,online_validator=online_validator);require(not result['missing_cnb_parts'],'offline CNB parts are still missing')
    raw=fixed(root,request['online_manifest']);online=json.loads(raw);derived=copy.deepcopy(online)
    derived['packages']=result['cnb_packages']
    derived['offline_continuation']={'schema_version':1,'kind':'append-only-offline-cnb-projection','original_online_manifest_sha256':sha(raw),
        'original_online_manifest_payload':base64.b64encode(raw).decode(),'original_lock_sha256':result['lock_sha256'],
        'input_contract_mode':request.get('mode','test'),'original_platform_provenance_sha256':result['platform_provenance_sha256'],'cnb_part_associations':result['cnb_part_associations'],
        'online_descriptor_unchanged':True,'dependencies_reselected':False}
    projected=canonical(derived)+b'\n';require(len(projected)<=MAX_META,'derived descriptor exceeds bounded format')
    verify_projection(derived);return projected


def verify_projection(derived):
    link=derived.get('offline_continuation',{});require(link.get('schema_version')==1 and link.get('kind')=='append-only-offline-cnb-projection'
        and link.get('online_descriptor_unchanged')is True and link.get('dependencies_reselected')is False)
    encoded=link['original_online_manifest_payload'];require(isinstance(encoded,str)and len(encoded)<=6*1024**2)
    raw=base64.b64decode(encoded,validate=True);require(0<len(raw)<=MAX_META and sha(raw)==link['original_online_manifest_sha256'])
    original=json.loads(raw);require(original.get('packages')==[] and original.get('lock_sha256')==link['original_lock_sha256'])
    expected=copy.deepcopy(original);expected['packages']=derived['packages'];expected['offline_continuation']=link
    require(expected==derived,'offline projection changed online content/source/selection')
    require(len(derived['packages'])==3 and{(p['kind'],p['architecture'])for p in derived['packages']}==PAIRS)
    require(len(link['cnb_part_associations'])==3)
    return raw


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('plan','project-cnb'));parser.add_argument('--request',required=True);parser.add_argument('--request-sha256',required=True);parser.add_argument('--root',required=True);parser.add_argument('--output',required=True)
    a=parser.parse_args();raw=Path(a.request).read_bytes();require(len(raw)<=MAX_META and sha(raw)==a.request_sha256)
    import online,inventory,buildkit_proof,offline_inputs
    request=json.loads(raw);raw_lock=fixed(a.root,request['lock'])
    validator=offline_inputs.bind_online_validator(raw_lock,lambda value:online.verify(value,inventory,buildkit_proof))
    body=canonical(plan(request,a.root,online_validator=validator))+b'\n'if a.command=='plan'else project_cnb(request,a.root,online_validator=validator)
    target=Path(a.output);require(not target.exists());target.write_bytes(body)



def delivery_descriptor(plan_value,offline_cnb_ref,offline_set_ref,platform_artifacts,*,roi_source_commit):
    require(plan_value.get('kind')=='offline-continuation-plan'and not plan_value['missing_cnb_parts'])
    require(isinstance(platform_artifacts,list)and{r['architecture']for r in platform_artifacts}==set(ARCHES)and len(platform_artifacts)==2)
    require(isinstance(roi_source_commit,str)and re.fullmatch('[0-9a-f]{40}',roi_source_commit))
    for ref in(offline_cnb_ref,offline_set_ref):
        require(set(ref)=={'url','sha256','size'}and HEX.fullmatch(ref['sha256'])and type(ref['size'])is int and ref['size']>0)
    require(platform_artifacts[0]['sha256']==platform_artifacts[1]['sha256']and platform_artifacts[0]['url']==platform_artifacts[1]['url'],'both architectures consume the same complete19 archive')
    return {'schema_version':1,'kind':'rainbond-offline-continuation','release':plan_value['release'],'snapshot':plan_value['snapshot'],'platform_tag':plan_value['platform_tag'],
        'original_online_manifest_sha256':plan_value['online_manifest_sha256'],'original_lock_sha256':plan_value['lock_sha256'],
        'platform_provenance_sha256':plan_value['platform_provenance_sha256'],'platform_producer_records_sha256':plan_value['platform_producer_records_sha256'],
        'original_platform_producer':copy.deepcopy(plan_value['original_platform_producer']),
        'offline_cnb':copy.deepcopy(offline_cnb_ref),'offline_set':copy.deepcopy(offline_set_ref),'platform_artifacts':copy.deepcopy(platform_artifacts),
        'cnb_part_associations':copy.deepcopy(plan_value['cnb_part_associations']),'roi_source_commit':roi_source_commit,
        'state':'uploaded_native_acceptance_pending','requires_native_acceptance':list(ARCHES),'online_mutated':False,'ready':False}


def finalize_acceptance(descriptor_bytes,receipts,producer_records,producer_expectations,*,
                        original_platform_records=None,original_online_bytes=None,original_lock_bytes=None,online_validator=None):
    import offline_inputs
    descriptor=json.loads(descriptor_bytes);require(descriptor.get('kind')=='rainbond-offline-continuation'and descriptor.get('online_mutated')is False)
    require(isinstance(original_platform_records,dict)and isinstance(original_online_bytes,bytes)and callable(online_validator),
        'final acceptance needs original platform parent and fresh original online gates')
    validate_producer(original_platform_records,descriptor['original_platform_producer'])
    if original_lock_bytes is not None:
        require(isinstance(original_lock_bytes,bytes)and sha(original_lock_bytes)==descriptor['original_lock_sha256'],
            'original lock bytes differ from the accepted descriptor')
    validator=offline_inputs.bind_online_validator(original_lock_bytes,online_validator)
    require(sha(original_online_bytes)==descriptor['original_online_manifest_sha256']and validator(json.loads(original_online_bytes))is True,
        'original online native/security gates no longer accepted')
    require(set(receipts)==set(ARCHES)and set(producer_records)==set(ARCHES)and set(producer_expectations)==set(ARCHES))
    hashes={}
    for arch in ARCHES:
        raw=receipts[arch];row=json.loads(raw)
        # Consumers may be jobs in this still-running workflow. Only the original
        # upstream eight-image producer parent is required to have completed.
        validate_producer(producer_records[arch],producer_expectations[arch],require_run_success=False)
        require(row.get('architecture')==arch and row.get('offline_continuation_sha256')==sha(descriptor_bytes)
                and row.get('original_online_manifest_sha256')==descriptor['original_online_manifest_sha256']
                and row.get('cnb_manifest_sha256')==descriptor['offline_cnb']['sha256']
                and row.get('platform_provenance_sha256')==descriptor['platform_provenance_sha256']
                and all(row.get(k)is True for k in('original_native_roi_verifier_executed','all_assets_sha256_verified','original_cnb_selected_packages_verified','actual_helm_render'))
                and row.get('platform_deployed')is False,'actual complete native consumption required')
        hashes[arch]=sha(raw)
    return {'schema_version':1,'kind':'offline-continuation-native-acceptance','offline_continuation_sha256':sha(descriptor_bytes),
        'original_online_manifest_sha256':descriptor['original_online_manifest_sha256'],'original_lock_sha256':descriptor['original_lock_sha256'],
        'platform_provenance_sha256':descriptor['platform_provenance_sha256'],'native_receipts_sha256':hashes,
        'original_platform_parent_records_sha256':sha(canonical(original_platform_records)),
        'online_manifest_rewritten':False,'offline_delivery_verified':True,'customer_deployed':False}

if __name__=='__main__':main()

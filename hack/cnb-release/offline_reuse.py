"""Explicit original SDK/image-part reuse with immutable original producer facts."""
import copy,hashlib,io,json,tarfile
from pathlib import Path,PurePosixPath
import continuation_contract as c
import offline_continuation as core
import server_image_reuse


def evidence_archive(raw,destination):
    c.require(isinstance(raw,bytes)and 0<len(raw)<=c.MAX_META)
    root=Path(destination);c.require(not root.exists());root.mkdir(mode=0o700);total=0;seen=set()
    with tarfile.open(fileobj=io.BytesIO(raw),mode='r|gz')as archive:
        for member in archive:
            name=PurePosixPath(member.name)
            c.require(not name.is_absolute()and'..'not in name.parts and '\\'not in member.name and member.name not in seen)
            seen.add(member.name);c.require(len(seen)<=4096)
            target=root/name
            if member.isdir():target.mkdir(mode=0o700,parents=True,exist_ok=True);continue
            c.require(member.isreg()and 0<=member.size<=c.MAX_META);total+=member.size;c.require(total<=64*1024**2)
            target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with target.open('xb')as output:
                source=archive.extractfile(member)
                while True:
                    body=source.read(1024**2)
                    if not body:break
                    output.write(body)
            c.require(target.stat().st_size==member.size);target.chmod(0o400)
    candidates=[root]+[p for p in root.iterdir()if p.is_dir()]
    required={'source-input-manifest.json','source-image-part.json','source-registry-producer.json'}
    matches=[p for p in candidates if required<={q.name for q in p.iterdir()}]
    c.require(len(matches)==1,'exact original image reuse evidence root required');return matches[0]


def select(request,resolver,online_raw,runtime_kit,work,*,fresh_records=True):
    c.validate_request(request);root=Path(work);root.mkdir(mode=0o700)
    def put(raw):
        digest=hashlib.sha256(raw).hexdigest();p=root/digest
        if p.exists():c.require(p.read_bytes()==raw)
        else:p.write_bytes(raw);p.chmod(0o600)
        return {'path':digest,'sha256':digest}
    converted={'online_manifest':put(online_raw),'cnb_parts':{}};explicit=[]
    for key,entry in request['cnb_parts'].items():
        records=json.loads(resolver.read(entry['producer_records']))
        candidate='registry_steps'in entry
        validate=lambda value:c.validate_registry_candidate(value,entry)if candidate else c.validate_jobs(value,entry['producer'],entry['successful_jobs'])
        validate(records)
        if fresh_records:validate(resolver.records(entry['producer']))
        row={'source_manifest':put(resolver.read(entry['source_manifest'])),'part':put(resolver.read(entry['part'])),
             'producer_records':put(resolver.read(entry['producer_records'])),'producer':dict(entry['producer'],jobs=entry['successful_jobs'])}
        if key.startswith('dependencies-')and entry.get('resource_proof'):row['resource_proof']=put(resolver.read(entry['resource_proof']))
        if key=='images-all':
            c.require(runtime_kit.get('image_reuse_evidence')is not None,'explicit image reuse evidence bundle ref missing')
            evidence=evidence_archive(resolver.read(runtime_kit['image_reuse_evidence']),root/'image-evidence')
            original_producer=json.loads((evidence/'source-registry-producer.json').read_bytes())
            job_ids={v['job_id']for v in entry['registry_steps'].values()}if candidate else set(entry['successful_jobs'].values())
            c.require(original_producer['repository']==entry['producer']['repository']and original_producer['run_id']==entry['producer']['run_id']
                and original_producer['run_attempt']==entry['producer']['attempt']and original_producer['source_sha']==entry['producer']['source_sha']
                and set(original_producer['jobs'].values())==job_ids,'original graph producer association differs')
            # The original archive is a local SSH candidate, independently
            # verified against the original registry producer. Retain that exact
            # source proof; actual API job records remain separate evidence.
            row['producer_records']=put((evidence/'source-registry-producer.json').read_bytes())
            association_raw=resolver.read(entry['association']);intent=json.loads(association_raw)
            if intent.get('kind')=='cnb-image-reuse-intent':
                c.exact(intent,('schema_version','kind','archive_sha256','allowed_metadata_fields'))
                part=json.loads(resolver.read(entry['part']))
                c.require(intent['schema_version']==1 and intent['archive_sha256']==part['package']['sha256'],'explicit original archive differs')
                link=server_image_reuse.associate(online_raw,evidence,allowed_metadata_fields=intent['allowed_metadata_fields'])
                actual_raw=core.canonical(link)+b'\n'
            else:
                link=intent;actual_raw=association_raw
                regenerated=server_image_reuse.associate(online_raw,evidence,allowed_metadata_fields=link['allowed_metadata_fields'])
                c.require(all(link.get(k)==v for k,v in regenerated.items()),'explicit same-graph association differs')
            row['association']=put(actual_raw);row['source_evidence_root']=str(evidence.relative_to(root))
            explicit.append({'kind':'image-reuse-intent','intent_sha256':hashlib.sha256(association_raw).hexdigest(),
                'association_sha256':hashlib.sha256(actual_raw).hexdigest(),'original_evidence_bundle_sha256':runtime_kit['image_reuse_evidence']['sha256'],
                'actual_registry_api_records_sha256':entry['producer_records']['sha256'],
                'original_registry_parent_status':records['run']['status'],'original_registry_parent_conclusion':records['run']['conclusion'],
                'original_registry_job_conclusions':{str(j['id']):j['conclusion']for j in records['jobs']if j['id']in original_producer['jobs'].values()},
                'archive_gha_success_claimed':False})
        converted['cnb_parts'][key]=row
    online=json.loads(online_raw)
    packages,associations,missing=core.select_cnb_parts(converted,root,online,hashlib.sha256(online_raw).hexdigest())
    return {'packages':packages,'associations':associations,'missing':missing,'explicit_reuse':explicit,
            'original_parts_rebound_to_new_manifest':False,'whole_run_promoted_to_success':False}


def projection(online_raw,lock_sha,original_platform_sha,reuse,mode,platform_view_sha):
    c.require(not reuse['missing']);online=json.loads(online_raw);derived=copy.deepcopy(online);derived['packages']=reuse['packages']
    derived['offline_continuation']={'schema_version':1,'kind':'append-only-offline-cnb-projection',
        'original_online_manifest_sha256':hashlib.sha256(online_raw).hexdigest(),
        'original_online_manifest_payload':__import__('base64').b64encode(online_raw).decode(),
        'original_lock_sha256':lock_sha,'original_platform_provenance_sha256':original_platform_sha,'platform_view_sha256':platform_view_sha,
        'input_contract_mode':mode,'cnb_part_associations':reuse['associations'],'explicit_reuse':reuse['explicit_reuse'],
        'online_descriptor_unchanged':True,'dependencies_reselected':False}
    core.verify_projection(derived);body=core.canonical(derived)+b'\n';c.require(len(body)<=c.MAX_META);return body

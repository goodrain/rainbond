#!/usr/bin/env python3
"""Emit C's agreed normal_release_v2 projection, preserving raw source evidence."""
import json
import os
from pathlib import Path

from dev_build_proof import canonical,digest,require,sha,read_source
from release_build_proof import ARCHES,ROLES,OWNERS,origin,registry_receipt,native_jobs,github,load,write


def identity(record,attempt):
    return {'repository':record['repository'],'run_id':int(record['run_id']),'attempt':attempt,
            'source_sha':record['workflow_source'],'workflow_path':'.github/workflows/release.yml'}


def put(directory,data):
    require(isinstance(data,bytes)and 0<len(data)<=4*1024*1024,'C metadata object exceeds bound')
    checksum=sha(data);path=Path(directory)/'metadata'/(checksum+'.json');path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():require(path.read_bytes()==data,'metadata hash collision')
    else:path.write_bytes(data)
    return {'file':'metadata/'+path.name,'sha256':checksum,'size':len(data)}


def ref(artifact,item):
    return {'kind':'github_artifact','repository':artifact['repository'],'run_id':int(artifact['run_id']),
            'attempt':int(artifact['attempt']),'artifact_id':int(artifact['artifact_id']),'name':artifact['name'],
            'file':item['file'],'sha256':item['sha256'],'size':item['size']}


def actual_artifact(prefix,api=github):
    artifact={'repository':os.environ['GITHUB_REPOSITORY'],'run_id':os.environ['GITHUB_RUN_ID'],
        'attempt':int(os.environ['GITHUB_RUN_ATTEMPT']),'artifact_id':int(os.environ[prefix+'_ARTIFACT_ID']),
        'name':os.environ[prefix+'_ARTIFACT_NAME']}
    require(artifact['artifact_id']>0,'actual C evidence Artifact identity missing')
    row=api('repos/'+artifact['repository']+'/actions/artifacts/'+str(artifact['artifact_id']))
    require(row.get('name')==artifact['name']and row.get('expired')is False and
        row.get('workflow_run',{}).get('id')==int(artifact['run_id'])and
        row['workflow_run'].get('head_sha')==origin()['workflow_source']and
        row.get('digest','').removeprefix('sha256:')==os.environ[prefix+'_ARTIFACT_DIGEST'].removeprefix('sha256:'),
        'actual evidence Artifact metadata differs')
    return artifact


def stage_graph(context,chosen,history,directory,output,registry=None,jobs=None,api=None,read=None,resolver=None):
    api=api or github;registry=registry or registry_receipt;jobs=jobs or native_jobs
    current=origin();attempts={row['record']['run_attempt']for row in chosen.values()}
    require(set(chosen)=={(component,arch)for component in ROLES for arch in ARCHES}and
        attempts=={current['run_attempt']},
        'normal platform requires all16 native parts from this full attempt; rerun all producer jobs; original history is retained')
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True);documents={}
    def save(digest_value,raw):
        require(digest_value=='sha256:'+sha(raw),'original OCI bytes differ from digest')
        documents[sha(raw)]=put(directory,raw)
    references=registry(context,chosen,save=save);native=jobs(context,chosen)
    attempt=current['run_attempt'];producer=identity(current,attempt)
    run=api('repos/'+producer['repository']+'/actions/runs/'+str(producer['run_id'])+'/attempts/'+str(attempt))
    require(run.get('id')==producer['run_id']and run.get('run_attempt')==attempt and
        run.get('head_sha')==producer['source_sha']and run.get('path')==producer['workflow_path']and
        run.get('head_branch')=='main','original platform parent identity differs')
    native_ids={ROLES[component]+'/'+arch:row['id']for (component,arch),record in chosen.items()for row in [native[component+'/'+arch]]}
    records={'run':run,'jobs':list(native.values())}
    records_item=put(directory,canonical(records))
    read=read or read_source
    manifest=read('goodrain/rainbond','manifest.json',context['journal_commit'])
    lock=read('goodrain/rainbond','lock.json',context['journal_commit'])
    state=json.loads(read('goodrain/rainbond','state.json',context['journal_commit']))
    require(sha(manifest)==context['online_manifest_sha256']and sha(lock)==context['lock_sha256']and
        state.get('id')==context['intent_id']and state.get('binding_sha256')==context['binding_sha256']and state.get('e2e')is not None,
        'immutable original journal evidence differs')
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import online_gate,offline_inputs
    gate_ref=context.get('online_gate_ref')
    require(isinstance(gate_ref,dict)and state.get('online_gate_ref')==gate_ref,
        'original native/security gate reference is missing or changed')
    resolver=resolver or offline_inputs.Resolver(directory/'original-online-gate',os.environ)
    online_gate.validate_reference(gate_ref,sha(manifest),sha(lock),resolver)
    online_items={'online_manifest':put(directory,manifest),'lock':put(directory,lock),
        'entry_journal':put(directory,canonical({'schema_version':1,'kind':'release-entry-journal-evidence',
            'original_journal_commit':context['journal_commit'],'original_manifest_sha256':sha(manifest),
            'original_lock_sha256':sha(lock),'original_e2e':state['e2e']}))}
    for item in history:
        raw=canonical(item['record']);require(sha(raw)==item['sha256'],'raw native receipt bytes differ')
        documents[sha(raw)]=put(directory,raw)
    consoles=[chosen['console',arch]['record']for arch in ARCHES]
    nested=consoles[0]['nested_inputs'];require(all(c.get('nested_inputs')==nested for c in consoles),'native Console source assets differ')
    sdk=nested['materials']['openapi-client.tar.gz'];chart=nested['materials']['chart.tar.gz']
    require(sdk['provider']=='gitee'and chart['provider']=='github'and chart.get('origin_commit'),'actual nested origins are incomplete')
    sdk_origin={'provider':'gitee','url':sdk['source_uri'],'archive_sha256':sdk['sha256'],'size':sdk['bytes'],'origin_commit':sdk['origin_commit']}
    capture={'schema_version':1,'kind':'source-archive-capture','producer':producer,'job_id':native_ids['rainbond/amd64'],'origin':sdk_origin}
    capture_item=put(directory,canonical(capture))
    descriptor_item=put(directory,canonical(nested));documents[descriptor_item['sha256']]=descriptor_item
    sources={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':commit}for name,commit in context['sources'].items()}
    sources['rainbond-chart']={'kind':'git','repository':'https://github.com/goodrain/rainbond-chart','commit':chart['origin_commit']}
    fixed=nested.get('offline_sources')
    require(isinstance(fixed,dict)and fixed.get('kind')=='rainbond-offline-fixed-sources'
        and fixed==context['source_assets'].get('offline_sources'),'original fixed source capture differs')
    bindings={'schema_version':1,'kind':'rainbond-release-offline-bindings','mode':context['mode'],
        'intent':{'release':context['release'],'snapshot':context['snapshot'],'platform_tag':context['version']},
        'online_manifest_sha256':sha(manifest),'lock_sha256':sha(lock),'online_gate_ref':gate_ref,
        'producer':producer,'native_jobs':native_ids,'fixed_sources':fixed,'chart_origin':sources['rainbond-chart'],
        'release_notes':state.get('notes','')}
    binding_item=put(directory,canonical(bindings));documents[binding_item['sha256']]=binding_item
    facts={'context':context,'producer':producer,'native_jobs':native_ids,'chosen':chosen_to_rows(chosen),
        'references':references,'metadata':documents,'producer_records':records_item,'sdk_capture':capture_item,
        'sdk_origin':sdk_origin,'source_origins':sources,'source_assets_descriptor':descriptor_item,'online_items':online_items,
        'online_gate_ref':gate_ref,'binding_item':binding_item}
    write(output,facts);return facts


def chosen_to_rows(chosen):
    return {ROLES[c]+'/'+a:row for(c,a),row in chosen.items()}


def projected_images(facts):
    images={};refs=[]
    for row in facts['references']:
        if row['registry']!='hub':continue
        reference=row['reference'];native=row['native']
        images[row['role']]={'image':reference+'@'+row['index_digest'],
            'children':{a:reference+'@'+native[a]['manifest_digest']for a in ARCHES},
            'configs':{a:native[a]['config_digest']for a in ARCHES},
            'source_commit':facts['source_origins'][OWNERS[row['component']]]['commit']}
    for row in facts['references']:
        image=row['reference']+'@'+row['index_digest'];primary=images[row['role']]['image']
        refs.append({'role':row['role'],'reference':image,'alias_of':None if image==primary else primary})
    require(len(images)==8 and len(refs)==15,'normal8role/7alias scope differs');return images,refs


def project_parts(facts,graph_directory,directory,artifact=None):
    artifact=artifact or actual_artifact('GRAPH');directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    sources=dict(facts['source_origins']);sources['console-sdk']=dict(kind='archive',**facts['sdk_origin'],capture=ref(artifact,facts['sdk_capture']))
    images,refs=projected_images(facts);items={};console_evidence={}
    for key,original in facts['chosen'].items():
        row=original['record'];role=ROLES[row['component']];arch=row['architecture']
        inputs=None
        if role=='rainbond':
            require(row['ui_buildx_digest']==facts['chosen']['rainbond-ui/'+arch]['record']['buildx_digest'],
                    'actual consumed UI root differs from its original native producer')
            inputs={'ui_image':images['rainbond-ui']['children'][arch],'chart_origin':sources['rainbond-chart'],'sdk_origin':sources['console-sdk']}
        value={'schema_version':1,'kind':'rainbond-platform-native-part','role':role,'architecture':arch,
            'producer':facts['producer'],'job_id':facts['native_jobs'][key],'checkout':sources[OWNERS[row['component']]],
            'original_dockerfile_sha256':row['original_dockerfile_sha256'],'actual_dockerfile_sha256':row['actual_dockerfile_sha256'],
            'buildx_digest':row['buildx_digest'],'cnb_manifest_sha256':facts['context']['online_manifest_sha256'],
            'lock_sha256':facts['context']['lock_sha256'],'console_inputs':inputs}
        if role=='rainbond'and row.get('console_os_evidence')is not None:
            from continuation_contract import validate_ref
            validate_ref(row['console_os_evidence'])
            console_evidence[arch]=row['console_os_evidence']
        raw=canonical(value);file='native-'+role+'-'+arch+'.json';(directory/file).write_bytes(raw);items[key]={'file':file,'sha256':sha(raw),'size':len(raw)}
    projection={'sources':sources,'images':images,'registry_refs':refs,'native_parts':items,'graph_artifact':artifact}
    if console_evidence:projection['console_os_evidence']=console_evidence
    write(Path(graph_directory)/'projection.json',projection);return projection


def finish(facts,graph_directory,parts_directory,output,part_artifact=None):
    projection=load(Path(graph_directory)/'projection.json');artifact=part_artifact or actual_artifact('PARTS')
    context=facts['context'];graph_artifact=projection['graph_artifact']
    public={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':context['mode']=='test',
        'tag':context['version'],'cnb_snapshot':context['snapshot'],'cnb_manifest_sha256':context['online_manifest_sha256'],
        'lock_sha256':context['lock_sha256'],'producer':facts['producer'],'source_origins':projection['sources'],
        'images':projection['images'],'registry_refs':projection['registry_refs'],
        'native_parts':{key:ref(artifact,item)for key,item in projection['native_parts'].items()},
        'metadata':{key:ref(graph_artifact,item)for key,item in facts['metadata'].items()}}
    for item in projection.get('console_os_evidence',{}).values():
        require(item['sha256']not in public['metadata'],'Console capture digest collides with existing metadata')
        public['metadata'][item['sha256']]=item
    write(output,public)
    fields={'mode':context['mode'],'intent':{'release':context['release'],'snapshot':context['snapshot'],'platform_tag':context['version']},
        'platform':{'kind':'rainbond-normal-release-platform-producer/v2','producer':facts['producer'],'native_jobs':facts['native_jobs'],
            'producer_records':ref(graph_artifact,facts['producer_records'])},
        **{key:ref(graph_artifact,item)for key,item in facts['online_items'].items()if key!='entry_journal'},
        'online_gates':facts['online_gate_ref']}
    write(Path(output).with_name('offline-platform-inputs.json'),fields)
    write(Path(output).with_name('offline-binding-ref.json'),ref(graph_artifact,facts['binding_item']))
    return public

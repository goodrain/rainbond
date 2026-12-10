#!/usr/bin/env python3
"""Public machine receipts for the existing release producer, not an offline request schema."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import time

from dev_build_proof import canonical, digest, local_file, read_source, require, sha, attempt_ap

ROLES = {'api':'rbd-api','chaos':'rbd-chaos','worker':'rbd-worker','init-probe':'rbd-init-probe',
         'mq':'rbd-mq','operator':'rainbond-operator','ui':'rainbond-ui','console':'rainbond'}
OWNERS = {name: 'rainbond-console' if name=='console' else 'rainbond-ui' if name=='ui' else
          'rainbond-operator' if name=='operator' else 'rainbond' for name in ROLES}
REPOSITORIES = ('rainbond','rainbond-console','rainbond-ui','rainbond-operator')
ARCHES = ('amd64','arm64')
LIMIT = 4 * 1024 * 1024


def encode(value):
    return gzip.compress(canonical(value),mtime=0).hex().translate(str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP'))


def decode(value):
    require(isinstance(value,str) and len(value)<=131072 and len(value)%2==0 and re.fullmatch('[A-P]+',value), 'invalid producer context encoding')
    with gzip.GzipFile(fileobj=io.BytesIO(bytes.fromhex(value.translate(str.maketrans('ABCDEFGHIJKLMNOP','0123456789abcdef'))))) as stream:
        data=stream.read(65537)
    require(len(data)<=65536,'producer context exceeds limit')
    return json.loads(data)


def decode_context(encoded, version):
    value=decode(encoded)
    require(value.get('schema_version')==1 and value.get('kind')=='rainbond-release-context' and value.get('version')==version,'producer context identity mismatch')
    for key in ('intent_id','binding_sha256','online_manifest_sha256','lock_sha256'):digest(value.get(key))
    digest(value.get('journal_commit'),40)
    require(re.fullmatch('[1-9][0-9]*',value.get('origin_run_id','')) and re.fullmatch('[a-f0-9]{16}',value.get('snapshot','')),'invalid original intent/snapshot')
    require(set(value.get('sources',{}))==set(REPOSITORIES),'all four source owners required')
    for ref in value['sources'].values():digest(ref,40)
    assets=value.get('source_assets')
    require(isinstance(assets,dict)and assets.get('repository')=='goodrain/rainbond'and
        type(assets.get('artifact_id'))is int and assets['artifact_id']>0 and
        re.fullmatch('[1-9][0-9]*',assets.get('run_id','')),'original nested source Artifact must be fixed before building')
    digest(assets.get('descriptor_sha256'))
    require(value.get('mode') in ('production','test'),'invalid producer mode')
    require(re.fullmatch(r'v\d+\.\d+\.\d+-release',value.get('release','')),'original CNB release identity required')
    if value['mode']=='test':require(re.fullmatch('dev-cnb-'+value['snapshot']+'-[1-9][0-9]*[.][1-9][0-9]*',version),'test producer cannot publish a formal or unbound tag')
    else:require(version==value['release'],'production producer requires the original formal version')
    return value


def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);data=canonical(value)
    require(len(data)<=LIMIT,'producer metadata exceeds limit');path.write_bytes(data)


def load(path):
    path=Path(path);require(path.is_file() and not path.is_symlink() and path.stat().st_size<=LIMIT,'invalid producer input')
    return json.loads(path.read_bytes())


def origin():
    env=os.environ
    require(re.fullmatch('[1-9][0-9]*',env.get('GITHUB_RUN_ID','')) and re.fullmatch('[1-9][0-9]*',env.get('GITHUB_RUN_ATTEMPT','')),'invalid producer run')
    return {'run_id':env['GITHUB_RUN_ID'],'run_attempt':int(env['GITHUB_RUN_ATTEMPT']),
            'workflow_source':digest(env.get('GITHUB_WORKFLOW_SHA') or env.get('GITHUB_SHA'),40),
            'repository':env['GITHUB_REPOSITORY']}


def verified_versions(context,owner,root,read):
    def actual(repository,name):
        return local_file(root,name) if repository==owner else read('goodrain/'+repository,name,context['sources'][repository])
    manifest_bytes=actual('rainbond','hack/cnb-release/cnb-release.json');lock_bytes=actual('rainbond','hack/cnb-release/lock.json')
    require(sha(manifest_bytes)==context['online_manifest_sha256'] and sha(lock_bytes)==context['lock_sha256'],'actual original manifest/lock bytes differ')
    manifest=json.loads(manifest_bytes)
    require(manifest.get('lock_sha256')==sha(lock_bytes) and manifest.get('snapshot')==context['snapshot']and
        manifest.get('release')==context['release']and json.loads(lock_bytes).get('release')==context['release'],'manifest release/snapshot/lock association differs')
    for key,repository,allow_empty in [('generated_files','rainbond',False),('console_generated_files','rainbond-console',True)]:
        files=manifest.get(key)
        min_count=0 if allow_empty else 1
        require(isinstance(files,dict) and min_count<=len(files)<=64,'missing actual generated source identities')
        for name,expected in files.items():
            digest(expected);require(sha(actual(repository,name))==expected,'actual generated source differs')
    return {'online_manifest_sha256':sha(manifest_bytes),'lock_sha256':sha(lock_bytes)}


def metadata(context,component,arch,root,ui=None,read=None,host=None,assets_root=None):
    require(component in ROLES and arch in ARCHES,'invalid native producer selector')
    system,machine=host or (platform.system(),platform.machine())
    require(system=='Linux' and machine.lower() in ({'amd64','x86_64'} if arch=='amd64' else {'arm64','aarch64'}),'native producer host/architecture differs')
    owner=OWNERS[component];commit=subprocess.check_output(['git','-C',str(root),'rev-parse','HEAD'],text=True).strip()
    require(commit==context['sources'][owner],'actual checkout differs from fixed owner source')
    version=verified_versions(context,owner,root,read or read_source)
    path='hack/contrib/docker/'+component+'/Dockerfile' if owner=='rainbond' else 'Dockerfile'
    original=local_file(root,path);recipe=original
    labels={'org.opencontainers.image.revision':commit,'org.opencontainers.image.source':'https://github.com/goodrain/'+owner,
            'io.rainbond.release.context-sha256':sha(canonical(context)),
            'io.rainbond.cnb.manifest-sha256':context['online_manifest_sha256'],'io.rainbond.cnb.lock-sha256':context['lock_sha256']}
    extra={};nested=True
    if component=='console':
        current=origin();require(isinstance(ui,dict) and ui.get('component')=='ui' and ui.get('architecture')==arch and
            ui.get('source_commit')==context['sources']['rainbond-ui'] and ui.get('context_sha256')==sha(canonical(context)) and
            all(ui.get(k)==current[k] for k in ('run_id','workflow_source')) and type(ui.get('run_attempt')) is int and
            0<ui['run_attempt']<=current['run_attempt'],'Console requires original matching native UI producer')
        ui_digest=ui.get('buildx_digest','');require(re.fullmatch('sha256:[a-f0-9]{64}',ui_digest),'actual native UI output digest missing')
        text=b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui';require(recipe.count(text)==1,'Console UI recipe changed')
        recipe=recipe.replace(text,('FROM docker.io/rainbond/rainbond-ui@'+ui_digest+' AS ui').encode())
        path='.release-proof.Dockerfile';(Path(root)/path).write_bytes(recipe)
        labels.update({'io.rainbond.ui.revision':context['sources']['rainbond-ui'],'io.rainbond.ui.digest':ui_digest})
        extra.update(ui_source_commit=context['sources']['rainbond-ui'],ui_buildx_digest=ui_digest,
                     ui_producer_attempt=ui['run_attempt'],ui_producer_sha256=sha(canonical(ui)))
        installer=local_file(root,'scripts/install_openapi_client.sh')
        require(assets_root is not None,'strict Console requires original fixed chart and Gitee SDK archives')
        from release_source_assets import materialize
        descriptor=load(Path(assets_root)/'source-assets.json')
        require(sha((Path(assets_root)/'source-assets.json').read_bytes())==context['source_assets']['descriptor_sha256']and
            descriptor.get('intent_id')==context['intent_id']and descriptor.get('online_manifest_sha256')==context['online_manifest_sha256']and
            descriptor.get('lock_sha256')==context['lock_sha256']and descriptor.get('console_dockerfile_sha256')==sha(original)and
            descriptor.get('console_installer_sha256')==sha(installer),'captured nested source authority/recipe changed')
        materialize(assets_root,descriptor,root)
        sdk=descriptor['materials']['openapi-client.tar.gz'];chart=descriptor['materials']['chart.tar.gz']
        install=b'RUN bash scripts/install_openapi_client.sh --no-cache-dir $PYTHONPROXY'
        require(recipe.count(install)==1,'tracked SDK install step changed')
        replacement=('COPY .release-inputs/openapi-client.tar.gz /tmp/release-sdk.tar.gz\n'
            'RUN printf "%s  %s\\n" "'+sdk['sha256']+'" /tmp/release-sdk.tar.gz | sha256sum -c - && '
            'mkdir -p /tmp/release-sdk && tar xzf /tmp/release-sdk.tar.gz -C /tmp/release-sdk --strip-components=1 && '
            'python -m pip install --no-cache-dir $PYTHONPROXY /tmp/release-sdk && rm -rf /tmp/release-sdk /tmp/release-sdk.tar.gz').encode()
        recipe=recipe.replace(install,replacement)
        clone=b'RUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart /app/ui/rainbond-chart && \\\n    rm -rf /app/ui/rainbond-chart/.git && \\\n'
        require(recipe.count(clone)==1,'tracked chart install step changed')
        replacement=('COPY .release-inputs/chart.tar.gz /tmp/release-chart.tar.gz\n'
            'RUN printf "%s  %s\\n" "'+chart['sha256']+'" /tmp/release-chart.tar.gz | sha256sum -c - && '
            'mkdir -p /app/ui/rainbond-chart && tar xzf /tmp/release-chart.tar.gz -C /app/ui/rainbond-chart --strip-components=1 && rm /tmp/release-chart.tar.gz && \\\n').encode()
        recipe=recipe.replace(clone,replacement);(Path(root)/path).write_bytes(recipe)
        extra['nested_inputs']=descriptor
        extra['source_assets_descriptor_sha256']=context['source_assets']['descriptor_sha256']
    return {'schema_version':1,'component':component,'role':ROLES[component],'architecture':arch,
        'version':context['version'],'source_repository':'goodrain/'+owner,'source_commit':commit,
        'context_sha256':sha(canonical(context)),'original_dockerfile_sha256':sha(original),
        'actual_dockerfile_sha256':sha(recipe),'dockerfile':str(Path(root)/path),'labels':labels,
        'nested_inputs_complete':nested,**version,**extra}


def parts(paths,context):
    chosen={};seen=set();current=origin()
    for path in paths:
        row=load(path);key=(row.get('component'),row.get('architecture'));attempt=row.get('run_attempt')
        require(row.get('schema_version')==1 and key[0] in ROLES and key[1] in ARCHES and
                all(row.get(k)==current[k] for k in ('run_id','workflow_source','repository')) and
                type(attempt)is int and 0<attempt<=current['run_attempt'] and
                row.get('context_sha256')==sha(canonical(context)) and row.get('version')==context['version'],'mixed native producers')
        require(row.get('source_commit')==context['sources'][OWNERS[key[0]]] and re.fullmatch('sha256:[a-f0-9]{64}',row.get('buildx_digest','')),'native source or actual build digest differs')
        require((*key,attempt)not in seen,'duplicate native producer attempt');seen.add((*key,attempt))
        record={'path':str(path),'sha256':sha(Path(path).read_bytes()),'record':row}
        if key not in chosen or attempt>chosen[key]['record']['run_attempt']:chosen[key]=record
    return chosen


def published_references(version):
    result=[]
    for component,role in ROLES.items():
        result.append({'component':component,'role':role,'registry':'hub','reference':'docker.io/rainbond/'+role+':'+version})
        if component!='ui':result.append({'component':component,'role':role,'registry':'aliyun','reference':'registry.cn-hangzhou.aliyuncs.com/goodrain/'+role+':'+version})
    return result


def command(argv):
    result=subprocess.run(argv,capture_output=True,timeout=120)
    require(result.returncode==0 and len(result.stdout)<=16*LIMIT,'producer evidence command failed')
    return result.stdout


def registry_receipt(context,chosen,run=None,save=None):
    run=run or command
    require(set(chosen)=={(c,a)for c in ROLES for a in ARCHES},'all16 original native parts required')
    references=[]
    for item in published_references(context['version']):
        ref=item['reference'];repository=ref.rsplit(':',1)[0]
        checksum=run(['crane','digest',ref]).decode().strip();require(re.fullmatch('sha256:[a-f0-9]{64}',checksum),'invalid registry index digest')
        documents={};configs={};active=set();cache={};total=0
        def document(value,size=None):
            nonlocal total
            require(re.fullmatch('sha256:[a-f0-9]{64}',value),'invalid original OCI metadata digest')
            if value not in documents:
                raw=run(['crane','manifest',repository+'@'+value]);total+=len(raw)
                require('sha256:'+sha(raw)==value and len(raw)<=LIMIT and total<=64*1024*1024 and len(documents)<4096,'actual OCI metadata bytes differ or exceed bound')
                documents[value]=(json.loads(raw),len(raw))
                if save:save(value,raw)
            body,length=documents[value]
            require(size is None or length==size,'original OCI descriptor byte length differs')
            return body
        def config(value):
            nonlocal total
            body=document(value);descriptor=body.get('config',{})
            require(re.fullmatch('sha256:[a-f0-9]{64}',descriptor.get('digest',''))and type(descriptor.get('size'))is int,'native config descriptor missing')
            if descriptor['digest']not in configs:
                raw=run(['crane','config',repository+'@'+value]);total+=len(raw)
                require('sha256:'+sha(raw)==descriptor['digest']and len(raw)==descriptor['size']and len(raw)<=LIMIT and total<=64*1024*1024,'actual config byte identity differs')
                configs[descriptor['digest']]=json.loads(raw)
                if save:save(descriptor['digest'],raw)
            return configs[descriptor['digest']],descriptor['digest']
        def walk(value,depth=0):
            require(depth<=64 and value not in active,'cyclic or deep original OCI graph')
            if value in cache:return cache[value]
            body=document(value);require(body.get('schemaVersion')==2,'unknown original OCI schema');active.add(value);found={value}
            try:
                if body.get('mediaType')in('application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json'):
                    rows=body.get('manifests');require(isinstance(rows,list)and 0<len(rows)<=256,'invalid original OCI index')
                    for row in rows:
                        require(type(row.get('size'))is int and row['size']>0,'invalid metadata child size')
                        document(row['digest'],row['size']);found.update(walk(row['digest'],depth+1))
                else:
                    require(body.get('mediaType')in('application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json')and isinstance(body.get('layers'),list),'unsupported original OCI manifest type')
                    config(value)
                    for layer in body['layers']:require(re.fullmatch('sha256:[a-f0-9]{64}',layer.get('digest',''))and type(layer.get('size'))is int and 0<=layer['size']<=128*1024**3,'invalid original layer descriptor')
                cache[value]=found;return found
            finally:active.remove(value)
        index=document(checksum);walk(checksum);rows=index.get('manifests',[]);native={}
        for arch in ARCHES:
            selected=[row for row in rows if row.get('platform',{}).get('os')=='linux'and row.get('platform',{}).get('architecture')==arch]
            require(len(selected)==1,'published index must have one actual child per native architecture')
            row=selected[0];part=chosen[item['component'],arch]['record']
            require(row['digest']in walk(part['buildx_digest']),'registry native digest is absent from original Buildx output')
            body=document(row['digest'],row['size']);cfg,config_digest=config(row['digest']);labels=cfg.get('config',{}).get('Labels',{})
            require(cfg.get('os')=='linux'and cfg.get('architecture')==arch and all(labels.get(k)==v for k,v in part['labels'].items()),'actual native config/source labels differ')
            native[arch]={'manifest_digest':row['digest'],'config_digest':config_digest,'buildx_digest':part['buildx_digest'],
                'source_commit':part['source_commit'],'native_part_sha256':chosen[item['component'],arch]['sha256']}
        references.append(dict(item,index_digest=checksum,native=native))
    return references


def github(path):
    require(path.startswith('repos/') and '..'not in path and '\\'not in path,'invalid producer API path')
    return json.loads(command(['gh','api',path]))


def native_jobs(context,chosen,api=None):
    api=api or github
    current=origin();result={}
    for attempt in sorted({row['record']['run_attempt']for row in chosen.values()}):
        jobs=[]
        for page in range(1,11):
            values=api('repos/'+current['repository']+'/actions/runs/'+current['run_id']+'/attempts/'+str(attempt)+'/jobs?per_page=100&page='+str(page))['jobs'];jobs+=values
            if len(values)<100:break
        for (component,arch),record in chosen.items():
            if record['record']['run_attempt']!=attempt:continue
            name='native-'+component+'-'+arch
            selected=[job for job in jobs if job.get('name')==name or job.get('name','').endswith(' / '+name)]
            require(len(selected)==1,'exact original native job identity unavailable')
            job=selected[0];require(job.get('status')=='completed' and job.get('conclusion')=='success' and
                job.get('head_sha')==current['workflow_source'] and type(job.get('id'))is int and job['id']>0,'native job was not actually successful')
            result[component+'/'+arch]={k:job.get(k)for k in ('id','name','head_sha','status','conclusion','started_at','completed_at','runner_id','runner_name')}
            result[component+'/'+arch]['run_attempt']=attempt
            require(job.get('run_id',int(current['run_id']))==int(current['run_id'])and job.get('run_attempt',attempt)==attempt,'native job API scope differs')
            result[component+'/'+arch]['run_id']=int(current['run_id'])
    return result


def collect(context,chosen,registry=None,jobs=None,history=None):
    registry=registry or registry_receipt;jobs=jobs or native_jobs
    references=registry(context,chosen);native=jobs(context,chosen)
    return {'schema_version':1,'kind':'rainbond-release-producer-receipt','context':context,'context_sha256':sha(canonical(context)),
        **origin(),'native_jobs':native,'native_parts':list(chosen.values()),'producer_history':history or list(chosen.values()),'published_references':references,
        'role_count':8,'registry_reference_count':15,'baseline_images':None,'offline_request_ready':False,
        'offline_blockers':['C production adapter and baseline11/SDK/ROI typed authority required'],
        'test_provenance_relabelled':False,'original_producer_run_status_not_assumed':True}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('context','metadata','record','collect','project','finish','reference','fetch'))
    for name in ('context','root','component','arch','parts','ui','metadata','output','ref-ap','version','assets','graph'):parser.add_argument('--'+name)
    parser.add_argument('--producer-only',action='store_true');parser.add_argument('--allow-test',action='store_true')
    parser.add_argument('--preparation-only',action='store_true')
    args=parser.parse_args();env=os.environ
    if args.command=='context':
        value=decode_context(env['PRODUCER_CONTEXT'],env['VERSION']);require(env['BUILD_WHO']=='all' and env['PLATFORMS']=='linux/amd64,linux/arm64','strict receipt requires all roles and both architectures')
        for owner,key in [('rainbond','RAINBOND_REF'),('rainbond-console','CONSOLE_REF'),('rainbond-ui','UI_REF'),('rainbond-operator','OPERATOR_REF')]:require(env[key]==value['sources'][owner],'caller source refs differ from intent')
        write(args.output,value)
        with open(env['GITHUB_OUTPUT'],'a')as stream:stream.write('attempt_ap='+attempt_ap(env['GITHUB_RUN_ATTEMPT'])+'\n')
        return
    if args.command=='fetch':
        fetch_reference(args.ref_ap,args.version,args.output,producer_only=args.producer_only,allow_test=args.allow_test,preparation_only=args.preparation_only)
        return
    context=load(args.context)
    if args.command=='metadata':
        ui=None
        if args.ui:
            selected=parts(Path(args.ui).glob('release-native-*.json'),context)
            require(('ui',args.arch)in selected,'original matching UI part missing');ui=selected['ui',args.arch]['record']
        row=metadata(context,args.component,args.arch,args.root,ui=ui,assets_root=args.assets);write(args.output,row)
        with open(env['GITHUB_OUTPUT'],'a')as stream:stream.write('dockerfile='+row['dockerfile']+'\nlabels<<RELEASE_LABELS\n'+'\n'.join(k+'='+v for k,v in row['labels'].items())+'\nRELEASE_LABELS\n')
    elif args.command=='record':
        row=load(args.metadata);value=env['BUILDX_DIGEST'];require(re.fullmatch('sha256:[a-f0-9]{64}',value),'original Buildx digest is missing')
        row.update(origin(),buildx_digest=value);directory=Path(args.output);filename='release-native-'+row['component']+'-'+row['architecture']+'-'+attempt_ap(env['GITHUB_RUN_ATTEMPT'])+'.json';write(directory/filename,row)
        with open(env['GITHUB_OUTPUT'],'a')as stream:stream.write('attempt_ap='+attempt_ap(env['GITHUB_RUN_ATTEMPT'])+'\n')
    elif args.command=='collect':
        paths=list(Path(args.parts).glob('release-native-*.json'))
        chosen=parts(paths,context)
        history=[{'sha256':sha(p.read_bytes()),'record':load(p)}for p in paths]
        from release_producer_contract import stage_graph
        stage_graph(context,chosen,history,args.graph,args.output)
    elif args.command=='project':
        from release_producer_contract import project_parts
        project_parts(load(args.metadata),args.graph,args.output)
    elif args.command=='finish':
        from release_producer_contract import finish
        finish(load(args.metadata),args.graph,args.parts,args.output)
    else:
        reference={'schema_version':1,'repository':env['GITHUB_REPOSITORY'],'run_id':env['GITHUB_RUN_ID'],
            'run_attempt':int(env['GITHUB_RUN_ATTEMPT']),'workflow_source':origin()['workflow_source'],
            'artifact_id':int(env['PRODUCER_ARTIFACT_ID']),'artifact_name':env['PRODUCER_ARTIFACT_NAME'],
            'artifact_digest':env['PRODUCER_ARTIFACT_DIGEST'],'file_name':'release-provenance.json',
            'file_sha256':sha(Path(args.metadata).read_bytes()),'size':Path(args.metadata).stat().st_size,'version':context['version'],
            'offline_inputs':load(Path(args.metadata).with_name('offline-platform-inputs.json'))}
        require(reference['artifact_id']>0 and re.fullmatch('(?:sha256:)?[a-f0-9]{64}',reference['artifact_digest']),'actual artifact upload identity missing')
        reference['offline_inputs']['platform']['provenance']={'kind':'github_artifact','repository':reference['repository'],
            'run_id':int(reference['run_id']),'attempt':reference['run_attempt'],'artifact_id':reference['artifact_id'],
            'name':reference['artifact_name'],'file':reference['file_name'],'sha256':reference['file_sha256'],'size':reference['size']}
        bindings=Path(args.metadata).with_name('offline-binding-ref.json')
        if bindings.is_file():reference['binding_ref']=load(bindings)
        with open(env['GITHUB_OUTPUT'],'a')as stream:stream.write('producer_ref_ap='+encode(reference)+'\n')


def fetch_reference(encoded,version,output,api=None,run=None,wait_seconds=60,sleep=None,clock=None,producer_only=False,allow_test=False,resolver=None,preparation_only=False):
    api=api or github;run=run or command;sleep=sleep or time.sleep;clock=clock or time.monotonic
    reference=decode(encoded);require(reference.get('schema_version')==1 and(reference.get('version')==version or
        allow_test and reference.get('offline_inputs',{}).get('intent',{}).get('release')==version)and
        reference.get('repository')=='goodrain/rainbond' and reference.get('file_name')=='release-provenance.json','producer reference scope differs')
    require(not preparation_only or producer_only and not allow_test and reference.get('offline_inputs',{}).get('mode')=='production',
            'preparation-only cannot authorize publication or test-producer promotion')
    digest(reference.get('file_sha256'));digest(reference.get('workflow_source'),40)
    require(type(reference.get('artifact_id'))is int and reference['artifact_id']>0 and
        type(reference.get('run_attempt'))is int and reference['run_attempt']>0 and
        re.fullmatch('release-producer-receipt-[1-9][0-9]*',reference.get('artifact_name','')) and
        re.fullmatch('(?:sha256:)?[a-f0-9]{64}',reference.get('artifact_digest','')),'invalid actual producer artifact identity')
    run_id=reference.get('run_id');require(isinstance(run_id,str) and re.fullmatch('[1-9][0-9]*',run_id),'invalid original producer run')
    started=clock()
    while True:
        row=api('repos/goodrain/rainbond/actions/runs/'+run_id)
        if row.get('status')=='completed'or preparation_only and row.get('status')in('in_progress','queued','waiting')and row.get('conclusion')is None:break
        require(row.get('head_sha')==reference['workflow_source'] and clock()-started<wait_seconds,'original producer parent run still pending or changed')
        sleep(3)
    parent_complete=row.get('status')=='completed'and row.get('conclusion')=='success'
    pending_preparation=preparation_only and row.get('status')in('in_progress','queued','waiting')and row.get('conclusion')is None
    require((parent_complete or pending_preparation) and row.get('head_sha')==reference['workflow_source'] and
            type(row.get('run_attempt'))is int and row['run_attempt']==reference['run_attempt'] and
            row.get('repository',{}).get('full_name')=='goodrain/rainbond' and
            row.get('head_branch')=='main' and
            row.get('event')=='workflow_dispatch' and row.get('path','').split('@')[0]in('.github/workflows/release.yml','.github/workflows/release-v6.yml'),
            'original producer parent must succeed in the full native attempt; rerun all producer jobs')
    jobs=[]
    for page in range(1,11):
        rows=api('repos/goodrain/rainbond/actions/runs/'+run_id+'/attempts/'+str(reference['run_attempt'])+'/jobs?per_page=100&page='+str(page))['jobs'];jobs+=rows
        if len(rows)<100:break
    producers=[job for job in jobs if job.get('name')=='producer-receipt' or job.get('name','').endswith(' / producer-receipt')]
    require(len(producers)==1 and producers[0].get('status')=='completed' and producers[0].get('conclusion')=='success' and
        producers[0].get('head_sha')==reference['workflow_source'],'original aggregate producer job was not successful')
    artifact=api('repos/goodrain/rainbond/actions/artifacts/'+str(reference['artifact_id']))
    require(artifact.get('name')==reference['artifact_name'] and artifact.get('expired')is False and
        artifact.get('workflow_run',{}).get('id')==int(run_id) and artifact['workflow_run'].get('head_sha')==reference['workflow_source'],'original producer artifact differs')
    actual_digest=artifact.get('digest','').removeprefix('sha256:')
    require(actual_digest==reference['artifact_digest'].removeprefix('sha256:'),'artifact ZIP digest differs')
    with tempfile.TemporaryDirectory(prefix='release-producer-')as directory:
        run(['gh','run','download',run_id,'--repo','goodrain/rainbond','--name',reference['artifact_name'],'--dir',directory])
        path=Path(directory)/reference['file_name'];proof=load(path);raw=path.read_bytes();require(sha(raw)==reference['file_sha256'],'original producer bytes differ')
    require(proof.get('kind')=='rainbond-normal-release-platform-producer'and proof.get('schema_version')==2 and
        str(proof.get('producer',{}).get('run_id'))==run_id and proof.get('tag')==reference['version']and
        proof['producer'].get('source_sha')==reference['workflow_source']and
        proof['producer'].get('attempt')==reference['run_attempt'],'producer receipt identity or full native attempt differs; rerun all producer jobs')
    binding=None
    if producer_only:
        require(type(proof.get('test_only'))is bool and(allow_test or proof['test_only']is False),
            'test producer cannot authorize formal publication')
        item=reference.get('binding_ref',{})
        require(isinstance(item,dict)and proof.get('metadata',{}).get(item.get('sha256'))==item,'original bound offline inputs missing')
        if resolver is None:
            import sys
            sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
            import offline_inputs
            resolver=offline_inputs.Resolver(Path(output)/'source-bindings',os.environ)
        binding=json.loads(resolver.read(item));inputs=reference['offline_inputs']
        require(binding.get('kind')=='rainbond-release-offline-bindings'and binding.get('schema_version')==1
            and binding['producer']==proof['producer']and binding['mode']==inputs['mode']
            and binding['intent']==inputs['intent']and binding['online_manifest_sha256']==inputs['online_manifest']['sha256']
            and binding['lock_sha256']==inputs['lock']['sha256']and binding['online_gate_ref']==inputs['online_gates']
            and binding['native_jobs']==inputs['platform']['native_jobs'],'original offline source/gate binding differs')
    else:
        tag=api('repos/goodrain/rainbond/git/ref/tags/'+version)['object']
        for _ in range(4):
            if tag.get('type')=='commit':break
            require(tag.get('type')=='tag','release tag does not resolve to an actual commit')
            tag=api('repos/goodrain/rainbond/git/tags/'+tag['sha'])['object']
        require(tag.get('type')=='commit'and tag.get('sha')==proof['source_origins']['rainbond']['commit'],'release tag source differs from actual platform checkout')
    for item in proof['registry_refs']:
        image,expected=item['reference'].split('@')
        require(run(['crane','digest',image]).decode().strip()==expected,'online image tag changed since original native production')
    platform_security_ref=None
    import platform_runtime_security
    require(not preparation_only or platform_runtime_security.required(version),'preparation-only requires the platform security policy')
    if platform_runtime_security.required(version):
        require(type(proof.get('test_only'))is bool,'factual platform producer mode required')
        if proof['test_only']is False:
            import sys
            sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
            import offline_inputs
            reader=resolver or offline_inputs.Resolver(Path(output)/'platform-security-inputs',os.environ)
            verifier=platform_runtime_security.verify_preparation if preparation_only else platform_runtime_security.verify_publication
            platform_security_ref=verifier(reference,proof,reader)
    upgrade_ref=None
    if version=='v6.13.0-release' and proof.get('test_only')is False and not preparation_only:
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import offline_inputs,upgrade_release_gate
        reader=resolver or offline_inputs.Resolver(Path(output)/'upgrade-gate-inputs',os.environ)
        upgrade_ref=upgrade_release_gate.verify_publication(reference,proof,reader)
    destination=Path(output);destination.mkdir(parents=True,exist_ok=True);(destination/'release-provenance.json').write_bytes(raw)
    if platform_security_ref is not None:write(destination/'platform-security-ref.json',platform_security_ref)
    if preparation_only:write(destination/'preparation-only.json',{'kind':'offline-preparation-only','parent_pending':not parent_complete,'formal_publication_authorized':False})
    if upgrade_ref is not None:write(destination/'upgrade-gate-ref.json',upgrade_ref)
    write(destination/'producer-reference.json',reference)
    write(destination/'offline-producer-inputs.json',reference['offline_inputs'])
    if binding is not None:write(destination/'offline-source-bindings.json',binding)
    write(destination/('parent-run-preparation.json'if preparation_only else'parent-run-final.json'),{k:row.get(k)for k in ('id','run_attempt','head_sha','path','event','status','conclusion','html_url')})
    write(destination/'producer-job-final.json',{k:producers[0].get(k)for k in ('id','name','head_sha','status','conclusion','started_at','completed_at')})
    return proof


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('release producer proof rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

"""Select original SDK parts by C's byte coverage, never by whole-run Ready."""
import copy
import io
import json
from pathlib import Path
import re
import stat
import zipfile

from dev_build_proof import canonical,read_source,require,sha

LIMIT=4*1024**2
ZIP_LIMIT=64*1024**2


def artifact_rows(path,resolver):
    result=[]
    for page in range(1,11):
        rows=resolver.api(path+'?per_page=100&page='+str(page)).get('artifacts',[])
        require(isinstance(rows,list)and len(result)+len(rows)<=1000,'candidate Artifact index exceeds bound')
        result+=rows
        if len(rows)<100:break
    return result


def unzip_metadata(raw):
    require(isinstance(raw,bytes)and len(raw)<=ZIP_LIMIT,'candidate ZIP exceeds bound');files={};total=0
    with zipfile.ZipFile(io.BytesIO(raw))as archive:
        for item in archive.infolist():
            name=item.filename[:-1]if item.is_dir()else item.filename
            require(name and not name.startswith('/')and'\\'not in name and
                all(p not in('','..','.')for p in name.split('/'))and not stat.S_ISLNK(item.external_attr>>16),
                'unsafe candidate metadata ZIP')
            if item.is_dir():continue
            require(name not in files and 0<=item.file_size<=LIMIT,'duplicate/oversized candidate metadata')
            total+=item.file_size;require(total<=ZIP_LIMIT and len(files)<4096,'candidate ZIP content exceeds bound')
            files[name]=archive.read(item)
    return files


def artifact_files(item,repository,resolver):
    require(item.get('expired')is False and type(item.get('size_in_bytes'))is int
        and 0<item['size_in_bytes']<=ZIP_LIMIT and re.fullmatch('sha256:[a-f0-9]{64}',item.get('digest','')),
        'candidate Artifact is unavailable or unbounded')
    if callable(getattr(resolver,'artifact_zip',None)):
        raw=resolver.artifact_zip(repository,item['id'],item['size_in_bytes'])
    else:
        redirect=resolver.api('/repos/'+repository+'/actions/artifacts/'+str(item['id'])+'/zip')['redirect']
        from urllib.parse import urlsplit
        u=urlsplit(redirect);host=u.hostname or ''
        require(u.scheme=='https'and not u.username and not u.password and u.port in(None,443)
            and host.endswith(('.blob.core.windows.net','.actions.githubusercontent.com','.githubusercontent.com')),
            'candidate Artifact storage origin differs')
        raw=resolver.public(redirect,item['size_in_bytes'])
    require(len(raw)==item['size_in_bytes']and'sha256:'+sha(raw)==item['digest'],'original candidate ZIP differs')
    return unzip_metadata(raw)


def original_source(envelope,repository,resolver,read,local):
    part=envelope['part'];original=envelope['source'];checksum=part['base_manifest_sha256']
    candidate=Path(local)/(checksum+'.json')
    if candidate.is_file()and not candidate.is_symlink():
        raw=candidate.read_bytes()
        if len(raw)<=LIMIT and sha(raw)==checksum:return raw
    try:
        raw=read(repository,'hack/cnb-release/cnb-release.json',original['source_sha'])
        if len(raw)<=LIMIT and sha(raw)==checksum:return raw
    except(ValueError,OSError,KeyError):pass
    public=part['package']['url'].split('/packages/',1)[0]+'/manifests/'+checksum+'/cnb-release.json'
    try:
        raw=resolver.public(public,LIMIT)
        if len(raw)<=LIMIT and sha(raw)==checksum:return raw
    except(ValueError,OSError,KeyError):pass
    rows=artifact_rows('/repos/'+repository+'/actions/runs/'+str(original['source_run'])+'/artifacts',resolver)
    for item in rows:
        if item.get('expired')is not False or item.get('size_in_bytes',ZIP_LIMIT+1)>ZIP_LIMIT:continue
        try:
            for name,raw in artifact_files(item,repository,resolver).items():
                if name.rsplit('/',1)[-1]in('cnb-release.json','manifest.json','base-manifest.json','input-manifest.json')and sha(raw)==checksum:return raw
        except(ValueError,OSError,KeyError,zipfile.BadZipFile):continue
    raise ValueError('original candidate source metadata is not available')


def discover(online_raw,root,repository,resolver,catalog,read=None):
    """Return local file bindings; bind() turns them into actual current refs."""
    import continuation_contract as c
    import offline_continuation as core
    require(callable(getattr(core,'sdk_coverage',None)),'C SDK byte-coverage extension is required')
    read=read or read_source;online=json.loads(online_raw);root=Path(root);selected={};audit=[]
    def stage(raw,label):
        require(isinstance(raw,bytes)and 0<len(raw)<=LIMIT,'SDK metadata exceeds bound')
        name='sdk-'+label+'-'+sha(raw)+'.json';(root/name).write_bytes(raw)
        return {'file':name,'sha256':sha(raw),'size':len(raw)}
    def choose(source_raw,part_raw,resource_raw,identity,job_id,records):
        source=json.loads(source_raw);part=json.loads(part_raw);arch=part['package']['architecture'];key='dependencies-'+arch
        require(arch in('amd64','arm64')and part['package']['kind']=='dependencies'
            and part['base_manifest_sha256']==sha(source_raw),'original SDK source/part binding differs')
        if key in selected:return
        c.validate_jobs(records,identity,{'sdk/'+arch:job_id})
        proof=json.loads(resource_raw)if resource_raw is not None else None
        coverage=core.sdk_coverage(source,part,online,arch,proof)
        if not coverage['complete']:
            audit.append({'architecture':arch,'status':'not_covering_current_raw','coverage':coverage});return
        package=part['package'];prefix=source['dependency_mirror'].removesuffix('/dependencies')
        require(package['name']=='cnb-packages-'+arch+'.tar.gz'and
            package['url']==prefix+'/packages/'+package['sha256']+'/'+package['name']and type(package['size'])is int and package['size']>0,
            'original whole SDK URL/bytes differ')
        selected[key]={'kind':'sdk_original','producer':identity,'successful_jobs':{'sdk/'+arch:job_id},'association':None,
            'source_manifest':stage(source_raw,arch+'-source'),'part':stage(part_raw,arch+'-part'),
            'producer_records':stage(canonical(records),arch+'-records'),'resource_proof':stage(resource_raw,arch+'-resources')}
        audit.append({'architecture':arch,'status':'selected','original_parent_conclusion':records['run']['conclusion'],
            'whole_run_promoted_to_success':False,'original_package':copy.deepcopy(package),'coverage':coverage})
    # Historical original envelopes are immutable evidence seeds, not a current
    # manifest/gate configuration. No whole parent Ready/success filter is used.
    catalog=Path(catalog)
    if catalog.is_dir():
        for file in sorted(catalog.glob('*.json'))[:128]:
            if file.is_symlink()or file.stat().st_size>LIMIT:continue
            try:
                value=json.loads(file.read_bytes())
                if set(value)!={'part','proof','source'}:continue
                original=value['source'];repo=original.get('repository',repository)
                part_raw=(json.dumps(value['part'],sort_keys=True,indent=2)+'\n').encode()
                resource_raw=(json.dumps(value['proof'],sort_keys=True,indent=2)+'\n').encode()
                require(sha(part_raw)==original['part_sha256']and sha(resource_raw)==original['proof_sha256'],
                    'original SDK part or resource proof bytes changed')
                run=resolver.api('/repos/'+repo+'/actions/runs/'+str(original['source_run'])+'/attempts/'+str(original['source_attempt']))
                require(run.get('head_sha')==original['source_sha'],'original SDK source commit differs')
                identity={'repository':repo,'run_id':original['source_run'],'attempt':original['source_attempt'],
                    'source_sha':original['source_sha'],'workflow_path':run['path']}
                records=resolver.records(identity);source_raw=original_source(value,repo,resolver,read,catalog)
                choose(source_raw,part_raw,resource_raw,identity,original['job'],records)
            except(ValueError,OSError,KeyError,zipfile.BadZipFile)as error:
                audit.append({'candidate':file.name,'status':'not_selected','reason_type':type(error).__name__})
    # Newly completed package jobs publish their small phase bundle even when
    # later archive/native jobs or the whole parent fail. Inspect those parts.
    rows=artifact_rows('/repos/'+repository+'/actions/artifacts',resolver)
    for item in rows:
        if len(selected)==2:break
        if not re.fullmatch(r'cnb-offline-produced-[1-9][0-9]*\.[1-9][0-9]*',item.get('name','')):continue
        try:
            files=artifact_files(item,repository,resolver);state=json.loads(files['bundle.json'])
            producing=state['producing_context'];require(producing['repository']==repository
                and item['workflow_run']['id']==producing['run_id']and item['workflow_run']['head_sha']==producing['source_sha'],
                'completed part Artifact source identity differs')
            run=resolver.api('/repos/'+repository+'/actions/runs/'+str(producing['run_id'])+'/attempts/'+str(producing['attempt']))
            identity={**producing,'workflow_path':run['path']};records=resolver.records(identity)
            jobs=[j for j in records['jobs']if j.get('name','').endswith('offline-produce')]
            require(len(jobs)==1,'one actual SDK production job required')
            def raw(ref):
                body=files['files/'+ref['sha256']]
                require(sha(body)==ref['sha256']and len(body)==ref['size'],'original completed part metadata bytes differ')
                return body
            for key,row in state.get('new_parts',{}).items():
                if not key.startswith('dependencies-')or key in selected:continue
                part_raw=raw(row['part']);part=json.loads(part_raw);resource=part.get('raw_resource_receipt')
                if resource:
                    require(resource.get('architecture')==part['package']['architecture'],'original resource receipt architecture differs')
                    resource_raw=resolver.read({'kind':'https',**{name:resource[name]for name in('url','sha256','size')}})
                else:resource_raw=None
                choose(raw(row['source_manifest']),part_raw,resource_raw,identity,jobs[0]['id'],records)
        except(ValueError,OSError,KeyError,zipfile.BadZipFile)as error:
            audit.append({'candidate':item.get('name'),'status':'not_selected','reason_type':type(error).__name__})
    return selected,audit

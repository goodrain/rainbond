"""Actual same-producer platform dependency scans and publication revalidation."""
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import continuation_contract as c
import offline_inputs
import platform_scan_evidence as evidence
import platform_scan_tools as tools_api
import platform_go_applicability as applicability
import platform_ui_static as ui_static
import platform_console_security as console_security
import upgrade_release_gate
import workflow_receipts
from release_build_proof import decode,ROLES,ARCHES

DIGEST=re.compile('sha256:[a-f0-9]{64}\\Z')
SHA=re.compile('[a-f0-9]{64}\\Z')
ARTIFACT='platform-runtime-security-{run_id}.{attempt}'
MAX_ARTIFACT=512*1024**2
GO_ROLES=set(ROLES.values())-{'rainbond','rainbond-ui'}


def required(version):
    match=re.fullmatch(r'v([0-9]+)\.([0-9]+)\.([0-9]+)-release',version or'')
    return bool(match and tuple(map(int,match.groups()))>=(6,13,0))


def subjects(proof,reader):
    """Use original digest-bound OCI graph, including exact alias equivalence."""
    roles=set(ROLES.values());evidence.require(set(proof.get('images',{}))==roles,'all eight platform roles required')
    cache={}
    def document(digest):
        evidence.require(DIGEST.fullmatch(digest or''),'original OCI digest missing')
        if digest not in cache:
            ref=proof.get('metadata',{}).get(digest[7:]);evidence.require(isinstance(ref,dict),'original OCI metadata ref missing')
            body=reader.read(ref);evidence.require('sha256:'+evidence.sha(body)==digest,'original OCI document differs');cache[digest]=json.loads(body)
        return cache[digest]
    def native(index,arch):
        root=document(index);rows=[r for r in root.get('manifests',[])if r.get('platform',{}).get('os')=='linux'and r['platform'].get('architecture')==arch]
        evidence.require(len(rows)==1,'one actual native OCI child required');digest=rows[0]['digest'];body=document(digest)
        evidence.require(body.get('schemaVersion')==2 and isinstance(body.get('layers'),list),'actual native manifest required')
        config=body.get('config',{}).get('digest');value=document(config)
        evidence.require(value.get('os')=='linux'and value.get('architecture')==arch,'OCI native configuration architecture differs')
        return digest,config,body
    result=[];refs=proof.get('registry_refs',[]);evidence.require(len(refs)==15,'eight primary and seven mirror refs required')
    for role in sorted(roles):
        row=proof['images'][role];primary=row.get('image','');prefix='docker.io/rainbond/'+role+':'+proof['tag']+'@'
        evidence.require(primary.startswith(prefix)and DIGEST.fullmatch(primary[len(prefix):]),'actual primary image differs')
        aliases=[r for r in refs if r.get('role')==role]
        evidence.require(sum(r.get('reference')==primary and r.get('alias_of')is None for r in aliases)==1,'one actual primary registry ref required')
        evidence.require(len(aliases)==(1 if role=='rainbond-ui'else 2),'registry alias coverage differs')
        for arch in ARCHES:
            child,config,body=native(primary.rsplit('@',1)[1],arch)
            evidence.require(row['children'].get(arch)==primary.rsplit('@',1)[0]+'@'+child and row['configs'].get(arch)==config,
                             'native subject differs from original producer')
            links=[]
            for alias in aliases:
                reference=alias['reference'];digest=reference.rsplit('@',1)[-1]
                if reference!=primary:
                    expected='registry.cn-hangzhou.aliyuncs.com/goodrain/'+role+':'+proof['tag']+'@'
                    evidence.require(reference.startswith(expected)and alias.get('alias_of')==primary,'unreviewed registry alias')
                ac,af,ab=native(digest,arch)
                evidence.require(af==config and ab['layers']==body['layers'],'mirror native bytes differ; separate scan required')
                links.append({'reference':reference,'native_digest':ac,'config_digest':af})
            result.append({'role':role,'architecture':arch,'image':row['children'][arch],'native_digest':child,'config_digest':config,
                           'source_commit':row['source_commit'],'manifest':body,'aliases':links})
    evidence.require(len(result)==16,'all16 native platform subjects required');return result


def current_producer(encoded,env,reader):
    reference=decode(encoded);version=env['TAG'];identity={'repository':env['GITHUB_REPOSITORY'],'run_id':int(env['GITHUB_RUN_ID']),
        'attempt':int(env['GITHUB_RUN_ATTEMPT']),'source_sha':env.get('GITHUB_WORKFLOW_SHA')or env['GITHUB_SHA'],
        'workflow_path':'.github/workflows/release.yml'}
    c.validate_identity(identity)
    evidence.require(identity['repository']=='goodrain/rainbond'and reference.get('repository')==identity['repository']
        and reference.get('run_id')==str(identity['run_id'])and reference.get('run_attempt')==identity['attempt']
        and reference.get('workflow_source')==identity['source_sha']and reference.get('version')==version and required(version),'current production producer required')
    ref=reference.get('file_ref',{});c.validate_ref(ref)
    evidence.require(ref['run_id']==identity['run_id']and ref['attempt']==identity['attempt']and ref['repository']==identity['repository']
        and ref['artifact_id']==reference.get('artifact_id')and ref['name']==reference.get('artifact_name')and ref['file']=='release-provenance.json'
        and ref['sha256']==reference.get('file_sha256'),'original producer file binding differs')
    proof=json.loads(reader.read(ref));evidence.require(proof.get('kind')=='rainbond-normal-release-platform-producer'and proof.get('schema_version')==2
        and proof.get('test_only')is False and proof.get('tag')==version and proof.get('producer')==identity,'actual complete production proof required')
    commits=upgrade_release_gate.source_commits(proof,json.loads(env['EXPECTED_SOURCES']))
    platform=reference['offline_inputs']['platform'];jobs=platform['native_jobs']
    evidence.require(platform['producer']==identity and set(jobs)=={r+'/'+a for r in ROLES.values()for a in ARCHES},'original16 native jobs required')
    records=reader.records(identity);aggregate=[j for j in records['jobs']if j.get('name')=='producer-receipt'or j.get('name','').endswith(' / producer-receipt')]
    evidence.require(len(aggregate)==1,'one original aggregate producer required');c.validate_jobs(records,identity,{**jobs,'aggregate':aggregate[0]['id']})
    return reference,proof,identity,commits


def verify_archive(path,subject):
    """Crane legacy archive must retain the original native config/layer bytes."""
    with tarfile.open(path,'r:*')as archive:
        entries=archive.getmembers();evidence.require(len(entries)<=4096 and sum(m.size for m in entries)<=16*1024**3,'image archive bound')
        names=set()
        for member in entries:
            name=evidence.relative(member.name);evidence.require(name not in names and(member.isfile()or member.isdir()),'unsafe image archive');names.add(name)
        manifest=json.load(archive.extractfile('manifest.json'));evidence.require(isinstance(manifest,list)and len(manifest)==1,'one actual image archive required')
        row=manifest[0];config=archive.extractfile(evidence.relative(row['Config'])).read()
        evidence.require('sha256:'+evidence.sha(config)==subject['config_digest'],'downloaded image config differs')
        value=json.loads(config);evidence.require(value.get('os')=='linux'and value.get('architecture')==subject['architecture'],'downloaded image architecture differs')
        layers=subject['manifest']['layers'];evidence.require(len(row['Layers'])==len(layers),'image archive layers incomplete')
        for name,descriptor in zip(row['Layers'],layers):
            member=archive.getmember(evidence.relative(name));h=__import__('hashlib').sha256();stream=archive.extractfile(member)
            for chunk in iter(lambda:stream.read(1024**2),b''):h.update(chunk)
            evidence.require(member.size==descriptor['size']and 'sha256:'+h.hexdigest()==descriptor['digest'],'downloaded layer bytes differ')
    return evidence.file_sha(path)


def save_raw(path,destination):
    evidence.require(path.is_file()and path.stat().st_size<=32*1024**2,'bounded actual scanner JSON required')
    raw=path.read_bytes();value=json.loads(raw);evidence.exportable(value);destination.parent.mkdir(parents=True,exist_ok=True);destination.write_bytes(raw)
    return value,{'file':str(destination),'sha256':evidence.sha(raw),'size':len(raw)}


def scan_static_ui(subject,native,archive,root,inventory,metadata_ref,archive_sha,merged_tar_sha256,work,output,tools,env,cache,db):
    part,producer=native;ui_static.source(subject,part,producer)
    with tarfile.open(archive,'r:*')as tf:
        manifest=json.load(tf.extractfile('manifest.json'))
        config_body=tf.extractfile(evidence.relative(manifest[0]['Config'])).read()
    config_path=output/'ui-config.json';config_path.write_bytes(config_body);_,config_ref=save_raw(config_path,config_path)
    inventory_value=ui_static.collect_inventory(subject,inventory['archive_metadata_entries'],root)
    inventory_path=output/'ui-static-files.json';inventory_path.write_bytes(evidence.canonical(inventory_value));_,inventory_ref=save_raw(inventory_path,inventory_path)
    raw_refs={};reports={};executions={}
    for kind,target,label,input_sha in [('image',archive,'image',archive_sha),('rootfs',root,'physical-rootfs',merged_tar_sha256)]:
        path=work/(label+'.json');done=tools_api.trivy(tools,env,cache,kind,target,path)
        evidence.require(done is not None and type(done.returncode)is int and done.returncode==0,'UI scanner completion missing')
        _,ref=save_raw(path,output/(label+'.json'));raw_refs[label]=ref;reports[label]=path.read_bytes()
        executions[label]={'exit_code':done.returncode,'scanner_version':'0.77.0','target':str(target),
            'native_digest':subject['native_digest'],'config_digest':subject['config_digest'],'raw_sha256':ref['sha256'],'input_sha256':input_sha}
    ui_static.verify(subject,part,producer,config_body,inventory['archive_metadata_entries'],inventory_value,reports,executions,
        archive_sha256=archive_sha,merged_tar_sha256=merged_tar_sha256)
    evidence.require(tools_api.db_manifest(cache)==db,'scanner database changed within UI subject')
    return {'subject':subject,'archive_sha256':archive_sha,'merged_tar_sha256':merged_tar_sha256,'merged_tree_sha256':inventory['tree_sha256'],
        'archive_metadata':metadata_ref,'physical_file_count':inventory['file_count'],'physical_bytes':inventory['bytes'],
        'OS_databases':[],'OS_packages':[],'python_packages':[],'node_packages':[],'go_binaries':[],
        'raw':raw_refs,'not_affected':[],'issues':[],'ready':True,
        'static_ui':{'config':config_ref,'inventory':inventory_ref,'executions':executions}}


def scan_subject(subject,work,output,tools,env,cache,db,compile_evidence=None,console_native=None,ui_native=None):
    key=subject['role']+'-'+subject['architecture'];work=Path(work)/key;work.mkdir(mode=0o700);output=Path(output)/key;output.mkdir(mode=0o700)
    evidence.require(shutil.disk_usage(work).free>=10*1024**3,'scanner workspace coverage requires10GiB free')
    evidence.require(sum(x['size']for x in subject['manifest']['layers'])<=8*1024**3,'native image download exceeds bounded scan workspace')
    archive=work/'image.tar';tools_api.command([tools['crane'],'pull',subject['image'],archive,'--format','legacy'],env,file_limit=9*1024**3)
    archive_sha=verify_archive(archive,subject);flat=work/'merged.tar'
    with archive.open('rb')as stream:tools_api.command([tools['crane'],'export','-',flat],env,stdin=stream,file_limit=evidence.MAX_ROOT)
    root=work/'rootfs';inventory=evidence.materialize(flat,root);python=evidence.python_packages(root);os_packages=evidence.os_packages(root);node=evidence.node_packages(root)
    merged_tar_sha256=evidence.file_sha(flat)
    metadata={'schema_version':1,'kind':'rainbond-original-rootfs-tar-metadata','subject':subject,'merged_tar_sha256':merged_tar_sha256,
        'merged_tree_sha256':inventory['tree_sha256'],'entries':inventory['archive_metadata_entries'],
        'entries_sha256':evidence.sha(evidence.canonical(inventory['archive_metadata_entries']))}
    evidence.verify_archive_metadata(metadata,subject,merged_tar_sha256,inventory['tree_sha256'],inventory['file_count'])
    metadata_path=output/'archive-metadata.json';metadata_path.write_bytes(evidence.canonical(metadata));_,metadata_ref=save_raw(metadata_path,metadata_path)
    if subject['role']=='rainbond-ui'and ui_native is not None:
        return scan_static_ui(subject,ui_native,archive,root,inventory,metadata_ref,archive_sha,merged_tar_sha256,work,output,tools,env,cache,db)
    evidence.require(not any(name.endswith(('.jar','.war','.gem'))for name in inventory['files']),
                     'additional platform language footprint requires explicit scanner coverage support')
    bindings={};issues=[];reports=[]
    for kind,target,label in [('image',archive,'image'),('rootfs',root,'physical-rootfs')]:
        raw=work/(label+'.json');tools_api.trivy(tools,env,cache,kind,target,raw)
        value,ref=save_raw(raw,output/(label+'.json'))
        if kind=='image':evidence.image_raw(raw.read_bytes(),subject['config_digest'],subject['architecture'])
        else:
            ref['filesystem_root_prefix']=str(root)+'/'
            evidence.require(value.get('SchemaVersion')==2,'actual rootfs report required')
            for name,checker,actual in [('Python',evidence.python_coverage,python),('OS',evidence.os_coverage,os_packages),('Node',evidence.node_coverage,node)]:
                try:checker(actual,value)
                except ValueError:issues.append('physical_'+name+'_scanner_coverage_missing')
        bindings[label]=ref;reports.append((value,ref,None))
    databases=[{'path':name,'sha256':evidence.file_sha(root/name)}for name in('lib/apk/db/installed','var/lib/dpkg/status')if(root/name).is_file()]
    go=[];seen={}
    for name,row in sorted(inventory['files'].items()):
        path=root/name
        with path.open('rb')as stream:head=stream.read(4)
        if not(head.startswith(b'\x7fELF')or head[:2]==b'MZ'or head in(b'\xcf\xfa\xed\xfe',b'\xfe\xed\xfa\xcf',b'\xca\xfe\xba\xbe')):continue
        packed=False
        with path.open('rb')as stream:
            tail=b''
            for part in iter(lambda:stream.read(1024**2),b''):
                if b'UPX!'in tail+part:packed=True;break
                tail=part[-4:]
        if row['sha256']in seen:go.append({**seen[row['sha256']],'path':name});continue
        leaf=work/('go-'+str(len(go)));leaf.mkdir();binary=leaf/'binary';shutil.copyfile(path,binary);binary.chmod(0o600)
        if packed:tools_api.command([tools['upx'],'-d',binary],env)
        inspected=tools_api.command([tools['go'],'version','-m',binary],env,optional=True)
        if inspected.returncode or not re.search(rb': go[0-9]+\.[0-9]+',inspected.stdout.splitlines()[0]if inspected.stdout else b''):
            with binary.open('rb')as stream:magic=any(b'\xff Go buildinf:'in part for part in iter(lambda:stream.read(1024**2),b''))
            evidence.require(not magic,'unreadable Go build-info coverage')
            continue
        info=evidence.go_info(inspected.stdout.decode());raw=work/('go-'+str(len(go))+'.json');tools_api.trivy(tools,env,cache,'rootfs',leaf,raw)
        value,ref=save_raw(raw,output/('go-'+str(len(go))+'.json'))
        physical=evidence.physical_binary(binary)
        entry={'path':name,'original_sha256':row['sha256'],'unpacked_sha256':physical['sha256'],'physical_binary':physical,'upx':packed,'buildinfo':info,'scan':ref}
        go.append(entry);seen[row['sha256']]=entry
    evidence.require(databases or go,'no physical OS or Go package coverage')
    if subject['role']in GO_ROLES:
        evidence.require(any(g['buildinfo']['settings'].get('GOOS')=='linux'and g['buildinfo']['settings'].get('GOARCH')==subject['architecture']for g in go),
                         'native platform Go binary coverage missing')
    evidence.require(tools_api.db_manifest(cache)==db,'scanner database changed within subject')
    reports.extend((json.loads(Path(g['scan']['file']).read_bytes()),g['scan'],g)for g in go)
    receipts={};part=None;assessments=[]
    reviewed=any(isinstance(p,dict)and p.get('advisory')in applicability.ALL_RULES for value,_,_ in reports for p in evidence.problems(value))
    if compile_evidence:
        for index,binary in enumerate(go):
            if not evidence.local_go_modules(binary['buildinfo'])and not(reviewed and any(m['name']in{r['module']for r in applicability.ALL_RULES.values()}for m in binary['buildinfo']['packages'])):continue
            receipt,part=compile_evidence(binary);destination=output/('compile-'+str(index)+'.json')
            evidence.exportable(receipt);destination.write_bytes(evidence.canonical(receipt));_,ref=save_raw(destination,destination)
            binary['compile_inventory']=ref;receipts[binary['path']]=receipt
    for binary in go:
        evidence.go_coverage(binary['buildinfo'],json.loads(Path(binary['scan']['file']).read_bytes()),receipts.get(binary['path']))
    report_issues=[]
    for value,ref,derivative in reports:
        remaining,assessed=applicability.decisions(value,subject,go,receipts,part,derivative=derivative,raw_sha256=ref['sha256'],root_prefix=ref.get('filesystem_root_prefix'))
        report_issues.append((value,ref,derivative,remaining));assessments.extend(assessed)
    console_inputs={}
    if subject['role']=='rainbond'and(root/'var/lib/dpkg/status').is_file():
        scope=console_security.collect(root,subject,metadata);native=None
        if console_native is not None:
            try:native=console_native()
            except (ValueError,KeyError,TypeError):issues.append('original_console_native_capture_invalid')
        inputs=console_security.inspect_candidate(subject,scope,metadata,[(value,ref['sha256'])for value,ref,derivative in reports if derivative is None],native)
        scope_path=output/'console-physical-scope.json';scope_path.write_bytes(evidence.canonical(scope));_,scope_ref=save_raw(scope_path,scope_path)
        console_inputs={'console_os_inputs':{'scope':scope_ref,'assessment':inputs}}
    for value,ref,derivative,remaining in report_issues:
        if console_inputs and derivative is None:
            remaining=console_security.remaining_problems(value,ref['sha256'],remaining,inputs)
        issues.extend(remaining)
    return {'subject':subject,'archive_sha256':archive_sha,'merged_tar_sha256':merged_tar_sha256,'merged_tree_sha256':inventory['tree_sha256'],'archive_metadata':metadata_ref,
            'physical_file_count':inventory['file_count'],'physical_bytes':inventory['bytes'],'OS_databases':databases,'OS_packages':os_packages,'python_packages':python,'node_packages':node,
            'go_binaries':go,'raw':bindings,'not_affected':assessments,'issues':issues,'ready':not issues,**console_inputs}


def scan(env):
    root=Path(env['RUNNER_TEMP']);work=root/'platform-runtime-security-work';work.mkdir(mode=0o700,exist_ok=False)
    output=root/'platform-runtime-security-proof';output.mkdir(mode=0o700,exist_ok=False);reader=offline_inputs.Resolver(work/'source',env)
    reference,proof,identity,commits=current_producer(env['PRODUCER_REF_AP'],env,reader);targets=subjects(proof,reader)
    tools,tool_records,child_env=tools_api.install(work/'tools');cache=work/'trivy-cache'
    tools_api.command([tools['trivy'],'--config','','--cache-dir',cache,'image','--download-db-only'],child_env)
    db=tools_api.db_manifest(cache);rows=[]
    for target in targets:
        def compile_evidence(binary):
            part=applicability.native_part(proof,target,reader.read)
            return applicability.collect(target,binary,part,work/'compile-evidence',tools,child_env),part
        def console_native():
            return console_security.original_native(proof,target,reader.read,reference['offline_inputs']['platform']['native_jobs'])
        try:
            ui_native=(ui_static.native_part(proof,target,reader.read),proof['producer'])if target['role']=='rainbond-ui'else None
            rows.append(scan_subject(target,work,output,tools,child_env,cache,db,compile_evidence,console_native,ui_native))
        except (ValueError,OSError,KeyError,tarfile.TarError)as failure:rows.append({'subject':target,'ready':False,'coverage_error':type(failure).__name__})
        shutil.rmtree(work/(target['role']+'-'+target['architecture']),ignore_errors=True)
    evidence.require(tools_api.db_manifest(cache)==db,'scanner DB changed after scanning')
    for row in rows:
        if'static_ui'in row:
            for name in('config','inventory'):
                ref=row['static_ui'][name];ref['file']=str(Path(ref['file']).relative_to(output))
        for ref in [*row.get('raw',{}).values(),*[g['scan']for g in row.get('go_binaries',[])],*[g['compile_inventory']for g in row.get('go_binaries',[])if'compile_inventory'in g],*([row['archive_metadata']]if'archive_metadata'in row else[]),*([row['console_os_inputs']['scope']]if'console_os_inputs'in row else[])]:
            if Path(ref['file']).is_absolute():ref['file']=str(Path(ref['file']).relative_to(output))
    value={'schema_version':1,'kind':'rainbond-platform-runtime-security','version':proof['tag'],'producer':identity,
        'producer_file_sha256':reference['file_sha256'],'source_commits':commits,'tools':tool_records,'database':db,'subjects':rows,
        'ready':len(rows)==16 and all(row['ready']for row in rows),'raw_reports_unchanged':True,'candidate_code_executed':False}
    evidence.exportable(value)
    (output/'platform-security.json').write_bytes(evidence.canonical(value))
    evidence.require(value['ready'],'platform runtime dependency or physical coverage gate failed')


def validate(value,proof,reference,read,read_native=None):
    evidence.exportable(value)
    evidence.require(value.get('schema_version')==1 and value.get('kind')=='rainbond-platform-runtime-security'and value.get('ready')is True
        and value.get('producer')==proof['producer']and value.get('producer_file_sha256')==reference['file_sha256']
        and value.get('version')==proof['tag']and value.get('source_commits')==upgrade_release_gate.source_commits(proof),
        'platform security proof belongs to another producer/source')
    records=value.get('subjects',[]);expected={(r,a)for r in ROLES.values()for a in ARCHES}
    evidence.require(len(records)==16 and {(r['subject']['role'],r['subject']['architecture'])for r in records}==expected,'all16 platform scan subjects required')
    manifest=json.loads((Path(__file__).with_name('platform-scan-tools.json')).read_bytes())
    for name in('trivy','upx'):
        tool=value['tools'][name];evidence.require(tool['archive_sha256']==manifest[name]['sha256']and tool.get('version')==manifest[name]['version']
            and SHA.fullmatch(tool.get('binary_sha256','')),'approved scanner tool differs')
    evidence.require(value['tools']['go'].get('version')==manifest['go']and SHA.fullmatch(value['tools']['go'].get('binary_sha256',''))
        and value['tools']['crane'].get('version')=='v0.22.1'and SHA.fullmatch(value['tools']['crane'].get('binary_sha256','')),'actual inspector/export tool binding missing')
    evidence.require(value['database'].get('schema')==2 and SHA.fullmatch(value['database'].get('sha256',''))
        and SHA.fullmatch(value['database'].get('metadata_sha256',''))and value['database'].get('updated_at'),'same actual DB proof required')
    for row in records:
        subject=row['subject'];image=proof['images'][subject['role']];arch=subject['architecture']
        evidence.require(row.get('ready')is True and not row.get('issues')and subject['image']==image['children'][arch]
            and subject['config_digest']==image['configs'][arch]and subject['source_commit']==image['source_commit']
            and SHA.fullmatch(row.get('merged_tree_sha256',''))and row.get('physical_file_count',0)>0,'scan subject or physical coverage differs')
        def body(ref):
            body=read(ref['file']);evidence.require(evidence.sha(body)==ref['sha256']and len(body)==ref['size'],'raw scan bytes changed')
            return body
        def raw(ref):
            value=body(ref)
            data=json.loads(value);evidence.exportable(data);return data
        if'static_ui'in row:
            evidence.require(read_native is not None,'UI original native source receipt reader missing')
            part=ui_static.native_part(proof,subject,read_native);static=row['static_ui'];metadata=raw(row['archive_metadata'])
            evidence.verify_archive_metadata(metadata,subject,row.get('merged_tar_sha256'),row['merged_tree_sha256'],row['physical_file_count'])
            evidence.require(all(row.get(name)==[]for name in('OS_databases','OS_packages','python_packages','node_packages','go_binaries','not_affected'))
                and row.get('physical_bytes')==sum(r.get('bytes',0)for r in metadata['entries']if r['type']=='file'),
                'UI static proof has unexpected package claims or physical byte count')
            ui_static.verify(subject,part,proof['producer'],body(static['config']),metadata['entries'],raw(static['inventory']),
                {kind:body(ref)for kind,ref in row['raw'].items()},static['executions'],
                archive_sha256=row.get('archive_sha256'),merged_tar_sha256=row.get('merged_tar_sha256'))
            continue
        original=raw(row['raw']['image']);evidence.image_raw(evidence.canonical(original),subject['config_digest'],arch)
        physical=raw(row['raw']['physical-rootfs']);evidence.python_coverage(row['python_packages'],physical)
        if'archive_metadata'in row:
            evidence.verify_archive_metadata(raw(row['archive_metadata']),subject,row.get('merged_tar_sha256'),row['merged_tree_sha256'],row['physical_file_count'])
        os_assessment=None
        if'console_os_inputs'in row:
            evidence.require(subject['role']=='rainbond'and'archive_metadata'in row and read_native is not None,'original Console evidence reader and metadata required')
            native=console_security.original_native(proof,subject,read_native,reference['offline_inputs']['platform']['native_jobs'])
            recomputed=console_security.inspect_candidate(subject,raw(row['console_os_inputs']['scope']),raw(row['archive_metadata']),
                [(original,row['raw']['image']['sha256']),(physical,row['raw']['physical-rootfs']['sha256'])],native)
            evidence.require(row['console_os_inputs']['assessment']==recomputed,'Console input assessment changed at publication')
            os_assessment=recomputed
        evidence.os_coverage(row['OS_packages'],physical);evidence.node_coverage(row['node_packages'],physical)
        evidence.require(row['OS_databases']or row['go_binaries'],'physical platform package coverage missing')
        if row['OS_databases']:
            evidence.require(row['OS_packages']and all(SHA.fullmatch(d.get('sha256',''))for d in row['OS_databases']),
                             'actual OS database inventory omitted')
        reports=[(original,row['raw']['image'],None),(physical,row['raw']['physical-rootfs'],None)];receipts={};part=None
        for go in row['go_binaries']:
            evidence.require(SHA.fullmatch(go['original_sha256'])and SHA.fullmatch(go['unpacked_sha256']),'Go input/derivative binding missing')
            info=go['buildinfo'];evidence.require(SHA.fullmatch(info.get('raw_buildinfo_sha256',''))and
                any(p.get('name')=='stdlib'and p.get('version')==info.get('version')for p in info.get('packages',[])),
                'actual Go build-info/standard library inventory omitted')
            scanned=raw(go['scan']);reports.append((scanned,go['scan'],go));receipt=None
            if'compile_inventory'in go:
                evidence.require(read_native is not None,'original native source/recipe receipt reader missing')
                part=applicability.native_part(proof,subject,read_native);receipt=raw(go['compile_inventory'])
                applicability.verify(receipt,subject,go,part);receipts[go['path']]=receipt
            evidence.go_coverage(go['buildinfo'],scanned,receipt)
        assessments=[]
        for scanned,ref,derivative in reports:
            remaining,assessed=applicability.decisions(scanned,subject,row['go_binaries'],receipts,part,derivative=derivative,raw_sha256=ref['sha256'],root_prefix=ref.get('filesystem_root_prefix'))
            if os_assessment is not None and derivative is None:
                remaining=console_security.remaining_problems(scanned,ref['sha256'],remaining,os_assessment)
            evidence.require(not remaining,'HIGH/CRITICAL or unassessed coverage remains');assessments.extend(assessed)
        evidence.require(row.get('not_affected',[])==assessments,'subject/advisory assessment differs from actual evidence')
        if subject['role']in GO_ROLES:
            evidence.require(any(g['buildinfo']['settings'].get('GOOS')=='linux'and g['buildinfo']['settings'].get('GOARCH')==arch for g in row['go_binaries']),
                             'native Go coverage is incomplete')
    return True


def verify_publication(reference,proof,reader,*,final_parent=True):
    identity=proof['producer'];records=reader.records(identity);jobs=[j for j in records['jobs']if j.get('name')=='images']
    evidence.require(len(jobs)==1,'actual platform images/security job required');c.validate_jobs(records,identity,{'security':jobs[0]['id']},final_parent=final_parent)
    matches=[]
    for page in range(1,11):
        rows=reader.api('/repos/goodrain/rainbond/actions/runs/'+str(identity['run_id'])+'/artifacts?per_page=100&page='+str(page))['artifacts']
        matches.extend(r for r in rows if r.get('name')==ARTIFACT.format(**identity))
        if len(rows)<100:break
    evidence.require(len(matches)==1,'one exact platform security artifact required');item=matches[0]
    evidence.require(item.get('expired')is False and 0<item.get('size_in_bytes',0)<=MAX_ARTIFACT
        and item.get('workflow_run',{}).get('id')==identity['run_id']and item['workflow_run'].get('head_sha')==identity['source_sha'],'actual scan artifact identity differs')
    url=offline_inputs.storage_redirect(reader.api('/repos/goodrain/rainbond/actions/artifacts/'+str(item['id'])+'/zip')['redirect']);zip_body=reader.public(url,item['size_in_bytes'])
    evidence.require(len(zip_body)==item['size_in_bytes']and 'sha256:'+evidence.sha(zip_body)==item['digest'],'actual platform security ZIP differs')
    import zipfile,io,stat
    with zipfile.ZipFile(io.BytesIO(zip_body))as archive:
        entries=archive.infolist();names=set()
        evidence.require(len(entries)<=4096 and sum(x.file_size for x in entries)<=MAX_ARTIFACT,'platform raw proof ZIP bound')
        for entry in entries:
            evidence.relative(entry.filename.rstrip('/'));evidence.require(entry.filename not in names and not stat.S_ISLNK(entry.external_attr>>16),'unsafe platform proof ZIP');names.add(entry.filename)
        body=archive.read('platform-security.json');evidence.require(len(body)<=8*1024**2,'platform sidecar bound');value=json.loads(body)
    def read(name):
        import zipfile,io
        evidence.relative(name)
        with zipfile.ZipFile(io.BytesIO(zip_body))as archive:
            member=archive.getinfo(name);evidence.require(member.file_size<=32*1024**2,'raw platform scan bound');return archive.read(member)
    validate(value,proof,reference,read,reader.read)
    original={(row['role'],row['architecture']):row for row in subjects(proof,reader)}
    evidence.require(all(row['subject']==original[row['subject']['role'],row['subject']['architecture']]for row in value['subjects']),
                     'scan OCI/alias subject graph differs from original producer')
    return {'kind':'github_artifact','repository':identity['repository'],'run_id':identity['run_id'],'attempt':identity['attempt'],
        'artifact_id':item['id'],'name':item['name'],'file':'platform-security.json','sha256':evidence.sha(body),'size':len(body)}


def verify_preparation(reference,proof,reader):
    """Successful native/security jobs authorize preparation, never publication."""
    identity=proof['producer'];platform=reference['offline_inputs']['platform'];native=platform['native_jobs']
    evidence.require(platform['producer']==identity and set(native)=={r+'/'+a for r in ROLES.values()for a in ARCHES},'original16 native preparation jobs required')
    records=reader.records(identity);aggregate=[j for j in records['jobs']if j.get('name')=='producer-receipt'or j.get('name','').endswith(' / producer-receipt')]
    evidence.require(records['run'].get('status')!='completed'or records['run'].get('conclusion')=='success','failed original parent cannot authorize new preparation')
    evidence.require(len(aggregate)==1,'one actual preparation producer required');c.validate_jobs(records,identity,{**native,'aggregate':aggregate[0]['id']})
    return verify_publication(reference,proof,reader,final_parent=False)


if __name__=='__main__':
    try:
        if required(os.environ.get('TAG')):scan(os.environ)
    except (ValueError,OSError,KeyError,tarfile.TarError):raise SystemExit('platform runtime security gate failed; see bounded raw/coverage proof')from None

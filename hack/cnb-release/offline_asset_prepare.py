"""Create actual source-assets, code-kit and tool references before the main request."""
import argparse,base64,copy,hashlib,json,os,shutil,subprocess,zipfile
from pathlib import Path
import continuation_contract as c
import offline_inputs,offline_pipeline as pipeline,offline_workflow,offline_wire
import platform_test_bundle,roi_authority,offline_port

LIMIT=256*1024**2


def checkout_source(repository,commit,target,environment,*,private=False,runner=None):
    c.require(c.REPOSITORY.fullmatch(repository) and c.commit(commit),'invalid fixed source checkout')
    url='https://github.com/'+repository+'.git'
    safe_environment=offline_inputs.source_environment(environment);fetch_environment=safe_environment
    if private:
        c.require(repository.lower()==offline_inputs.roi_repository(environment)
            and repository.lower()not in offline_inputs.PUBLIC_SOURCE_REPOSITORIES,'private source must be the configured ROI repository')
        reviewed=environment.get('REVIEWED_ROI_SOURCE_SHA')
        if environment.get('GITHUB_REPOSITORY')=='goodrain/rainbond'and environment.get('RUNNER_ENVIRONMENT')=='github-hosted':
            approved='fcc4a7030c9707453917e6c6f66609d0448be776'
            c.require(repository=='goodrain/roi'and(reviewed or approved)==approved and commit==approved,'current reviewed private ROI commit required before fetch')
        elif reviewed:c.require(commit==reviewed,'private ROI checkout differs from reviewed source selection')
        credential=offline_inputs.github_token(repository,environment)
        authorization=base64.b64encode(('x-access-token:'+credential).encode()).decode()
        fetch_environment={**safe_environment,'GIT_CONFIG_COUNT':'2',
            'GIT_CONFIG_KEY_0':'http.'+url+'.extraheader','GIT_CONFIG_VALUE_0':'AUTHORIZATION: basic '+authorization,
            'GIT_CONFIG_KEY_1':'http.'+url+'.followRedirects','GIT_CONFIG_VALUE_1':'false'}
    target=Path(target);target.mkdir(mode=0o700)
    def command(argv,env=None):
        done=(runner or subprocess.run)(argv,cwd=target,env=safe_environment if env is None else env,capture_output=True,timeout=1800)
        c.require(done.returncode==0,'fixed source checkout failed');return done
    command(['git','init','--quiet'])
    command(['git','remote','add','origin',url])
    command(['git','fetch','--quiet','--depth=1','origin',commit],env=fetch_environment)
    command(['git','checkout','--quiet','--detach','FETCH_HEAD'])
    c.require(command(['git','rev-parse','HEAD']).stdout.decode().strip()==commit,'fixed source checkout differs')
    return target


def validate_source(raw,expected,resolver):
    c.require(len(raw)<=c.MAX_REQUEST and hashlib.sha256(raw).hexdigest()==expected)
    source=json.loads(raw)
    c.exact(source,('schema_version','kind','mode','base_inputs','roi_source','chart','cluster_config','compressor_source','tosutil_source','image_reuse_evidence','limits'))
    c.require(source['schema_version']==1 and source['kind']=='rainbond-offline-source-preparation'and source['mode']in('test','production'))
    base=source['base_inputs'];c.exact(base,('intent','online_manifest','lock','online_gates','platform','cnb_parts'))
    for key in('online_manifest','lock','online_gates'):c.validate_ref(base[key])
    for key in('chart','cluster_config'):c.validate_ref(source[key])
    roi=source['roi_source'];c.exact(roi,('repository','commit','existing_assets'))
    for item in(roi,source['compressor_source']):
        c.require(c.REPOSITORY.fullmatch(item['repository'])and c.commit(item['commit']))
    c.exact(source['compressor_source'],('repository','commit'))
    c.exact(source['tosutil_source'],('url','sha256'));c.https(source['tosutil_source']['url']);c.require(c.digest(source['tosutil_source']['sha256']))
    c.exact(source['limits'],('platform_archive_limit','bootstrap_limit'))
    if source['image_reuse_evidence']is not None:c.validate_ref(source['image_reuse_evidence'])
    online=json.loads(resolver.read(base['online_manifest']));lock_raw=resolver.read(base['lock']);lock=json.loads(lock_raw)
    c.require(online.get('packages')==[]and online.get('lock_sha256')==hashlib.sha256(lock_raw).hexdigest()
        and online['snapshot']==base['intent']['snapshot']and online['release']==base['intent']['release'])
    c.require(isinstance(lock.get('go_version'),str))
    gates=json.loads(resolver.read(base['online_gates']))
    c.exact(gates,('schema_version','kind','online_manifest_sha256','lock_sha256','producer','successful_jobs','producer_records'))
    c.require(gates.get('schema_version')==1 and gates.get('kind')=='rainbond-online-acceptance-gates'
        and gates.get('online_manifest_sha256')==base['online_manifest']['sha256']and gates.get('lock_sha256')==base['lock']['sha256'],
        'per-run native/security gate must bind the actual online/lock refs')
    resolver.read(source['chart']);selection=json.loads(resolver.read(source['cluster_config']))
    c.exact(selection,('schema_version','kind','rke2_version','rainbond_version','cni','nfs_storage_class','mysql'))
    c.require(selection['schema_version']==1 and selection['kind']=='rainbond-offline-selection-config'and selection['rainbond_version']==online['release'])
    for key in('provenance','producer_records'):c.validate_ref(base['platform'][key])
    return source,lock


def build(raw,expected,root,code_root,environment,*,resolver=None,builder=None,opener=None):
    bundle=pipeline.Bundle(root,create=True);resolver=resolver or offline_inputs.Resolver(bundle.root/'resolved',environment)
    source,lock=validate_source(raw,expected,resolver);bundle.put(raw)
    build_root=bundle.root/'build';build_root.mkdir(mode=0o700);bins=bundle.root/'binaries';bins.mkdir(mode=0o700)
    def command(argv,cwd=None,env=None):
        done=subprocess.run(argv,cwd=cwd,env=offline_inputs.source_environment(environment if env is None else env),capture_output=True,timeout=1800)
        c.require(done.returncode==0,'fixed source asset compilation failed');return done
    def clone(repository,commit,name):
        return checkout_source(repository,commit,build_root/name,environment,private=name=='roi')
    existing=source['roi_source']['existing_assets']
    if builder is not None:builder(source,lock,bins)
    else:
        c.require(command(['go','env','GOVERSION']).stdout.decode().strip()=='go'+lock['go_version'])
        if existing is None:
            roi=clone(source['roi_source']['repository'],source['roi_source']['commit'],'roi')
            for arch in c.ARCHES:
                command(['go','build','-mod=readonly','-trimpath','-o',str(bins/('roi-linux-'+arch)),'.'],cwd=roi,
                    env={**environment,'GOOS':'linux','GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local'})
        else:
            original=json.loads(resolver.read(existing['manifest']))
            for arch,row in original['architectures'].items():pipeline.download_asset(row['roi'],bins/('roi-linux-'+arch),resolver=resolver)
        zstd=clone(source['compressor_source']['repository'],source['compressor_source']['commit'],'compressor')
        command(['make','-C',str(zstd/'programs'),'-j2','zstd-release','HAVE_ZLIB=0','HAVE_LZMA=0','HAVE_LZ4=0','LDFLAGS=-static'])
        shutil.copyfile(zstd/'programs/zstd',bins/'zstd-linux-amd64')
        check=command(['readelf','-l',str(bins/'zstd-linux-amd64')]);c.require(b'INTERP'not in check.stdout,'server compressor must be static')
        command([str(bins/'zstd-linux-amd64'),'--version'])
    files={}
    for name,arch in(('roi-linux-amd64','amd64'),('roi-linux-arm64','arm64'),('zstd-linux-amd64','amd64')):
        file=bins/name;platform_test_bundle.verify_elf(file,arch);c.require(file.stat().st_size<=LIMIT)
        files[name]={'sha256':roi_authority.file_sha(file),'size':file.stat().st_size};file.chmod(0o500)
    c.require(files['roi-linux-amd64']['sha256']!=files['roi-linux-arm64']['sha256'])
    # The local ZIP is a real benign fixture artifact; the workflow uploads the
    # same three files through the official artifact service, without ROI URLs.
    with zipfile.ZipFile(bundle.root/'binaries.zip','w',compression=zipfile.ZIP_STORED)as archive:
        for name in sorted(files):archive.write(bins/name,name)
    uri=source['tosutil_source']['url']
    from urllib.request import Request
    import inventory
    with (opener or inventory._safe_open)(Request(uri),timeout=120)as response:client=response.read(LIMIT+1)
    c.require(64<=len(client)<=LIMIT and hashlib.sha256(client).hexdigest()==source['tosutil_source']['sha256'])
    c.require(client[:6]==b'\x7fELF\x02\x01'and int.from_bytes(client[18:20],'little')==62,'client source must be the original Linux AMD64 binary')
    state={'schema_version':1,'kind':'rainbond-offline-source-assets-build','source':source,'source_sha256':expected,
        'files':files,'tosutil':{'url':uri,'sha256':sha(client),'size':len(client)},'go_version':lock['go_version'],
        'runtime_kit':offline_workflow.manifest(code_root),'ready':False,'formal_release':False,'production_roi_urls_changed':False}
    state['runtime_kit']['image_reuse_evidence']=source['image_reuse_evidence']
    (bundle.root/'asset-build.json').write_bytes(roi_authority.canonical(state)+b'\n');return state


def sha(body):return hashlib.sha256(body).hexdigest()


def binary_ref(state,binary_index,name):
    return {'kind':'github_artifact','repository':binary_index['repository'],'run_id':binary_index['run_id'],'attempt':binary_index['attempt'],
        'artifact_id':binary_index['artifact_id'],'name':binary_index['name'],'file':name,**state['files'][name]}


def metadata(root,binary_index,environment,*,resolver=None):
    root=Path(root);state=json.loads((root/'asset-build.json').read_bytes());source=state['source']
    resolver=resolver or offline_inputs.Resolver(root/'meta-api',environment)
    identity,records=pipeline.producer_records(environment,resolver);job_id=pipeline.successful_job(records,'offline-assets-build')
    c.validate_jobs(records,identity,{'source-assets':job_id})
    c.require(binary_index['repository']==identity['repository']and binary_index['run_id']==identity['run_id']and binary_index['attempt']==identity['attempt'])
    # Verify the actual uploaded ZIP identity and both actual ELF byte streams,
    # rather than turning the preceding job's metadata into a second fake ID.
    for name,arch in(('roi-linux-amd64','amd64'),('roi-linux-arm64','arm64'),('zstd-linux-amd64','amd64')):
        body=resolver.read_binary(binary_ref(state,binary_index,name))
        c.require(body[:6]==b'\x7fELF\x02\x01'and int.from_bytes(body[18:20],'little')=={'amd64':62,'arm64':183}[arch])
    existing=source['roi_source']['existing_assets'];out=root/'metadata';out.mkdir(mode=0o700);original_manifest_raw=None
    if existing is None:
        c.require(source['mode']in('production','test'),'original source preparation mode required')
        # This labels the verified helper binaries, not formal platform approval.
        manifest={'schema_version':1,'kind':'rainbond-roi-source-assets','scope':'binary_only'if source['mode']=='production'else'independent_test','test_only':source['mode']=='test','producer':identity,
            'roi_source_commit':source['roi_source']['commit'],'legacy_offline_job_in_scope':False,
            'architectures':{arch:{'job_id':job_id,'roi':binary_ref(state,binary_index,'roi-linux-'+arch)}for arch in c.ARCHES}}
        roi_record=records
    else:
        original_manifest_raw=resolver.read(existing['manifest']);manifest=json.loads(original_manifest_raw);roi_record=resolver.records(manifest['producer'])
        c.validate_jobs(roi_record,manifest['producer'],{arch:row['job_id']for arch,row in manifest['architectures'].items()},allow_shared_job=True)
        for arch in c.ARCHES:c.require(manifest['architectures'][arch]['roi']['sha256']==state['files']['roi-linux-'+arch]['sha256'])
    tools={'schema_version':1,'kind':'rainbond-offline-tools','roi_repository':source['roi_source']['repository'],'go_version':state['go_version'],
        'compressor':binary_ref(state,binary_index,'zstd-linux-amd64'),'tosutil':state['tosutil'],
        **source['limits'],'server':offline_port.trusted_server(environment)}
    pipeline.check_tools(tools,environment)
    files={'roi-assets.json':manifest,'roi-producer-records.json':roi_record,'runtime-kit.json':state['runtime_kit'],'tools.json':tools,'preparation-source.json':source}
    for name,value in files.items():
        raw=original_manifest_raw if name=='roi-assets.json'and original_manifest_raw is not None else roi_authority.canonical(value)+b'\n'
        (out/name).write_bytes(raw)
    return files


def references(root,artifact_id,artifact_name,environment):
    root=Path(root);state=json.loads((root/'asset-build.json').read_bytes());source=state['source'];out=root/'metadata'
    ref=lambda name:offline_workflow.artifact_ref(out/name,artifact_name,artifact_id,environment)
    manifest=json.loads((out/'roi-assets.json').read_bytes())
    roi={'kind':'rainbond-roi-source-assets/v1','scope':manifest['scope'],'producer':manifest['producer'],
        'binary_jobs':{'binary/'+arch:manifest['architectures'][arch]['job_id']for arch in c.ARCHES},
        'producer_records':ref('roi-producer-records.json'),'manifest':ref('roi-assets.json'),
        'roi_source_commit':source['roi_source']['commit'],'chart':source['chart'],'cluster_config':source['cluster_config'],'legacy_offline_job_in_scope':False}
    value={'schema_version':1,'kind':'rainbond-offline-preparation-refs','source_sha256':state['source_sha256'],'mode':source['mode'],
        'base_inputs':source['base_inputs'],'roi_assets':roi,'runtime_kit_ref':ref('runtime-kit.json'),'tools_ref':ref('tools.json'),
        'ready':False,'formal_release':False,'production_roi_urls_changed':False}
    (root/'preparation.json').write_bytes(roi_authority.canonical(value)+b'\n');return value


def assemble(prepared,caller,*,execution='plan'):
    c.require(prepared['kind']=='rainbond-offline-preparation-refs'and prepared['ready']is False)
    typed={**prepared['base_inputs'],'roi_assets':prepared['roi_assets'],'runtime_kit':prepared['runtime_kit_ref'],'tools':prepared['tools_ref']}
    return c.assemble(typed,caller,mode=prepared['mode'],execution=execution)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('command',choices=('build','binary-index','metadata','references','field','assemble'))
    for name in('source-json','source-sha256','root','binary-index','artifact-id','artifact-name','output','caller-json'):p.add_argument('--'+name)
    a=p.parse_args();environment=dict(os.environ)
    if a.command=='build':
        raw=offline_wire.decode_bytes(a.source_json or environment['OFFLINE_SOURCE_JSON']);expected=offline_wire.decode_sha(a.source_sha256 or environment['OFFLINE_SOURCE_SHA256'])
        result=build(raw,expected,a.root,Path(__file__).parent,environment)
    elif a.command=='binary-index':
        result={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),'attempt':int(environment['GITHUB_RUN_ATTEMPT']),
            'artifact_id':int(a.artifact_id),'name':a.artifact_name}
        offline_workflow.output('binary_index',offline_wire.encode_ref(result))
    elif a.command=='metadata':result=metadata(a.root,offline_wire.decode_ref(a.binary_index),environment)
    elif a.command=='references':
        result=references(a.root,a.artifact_id,a.artifact_name,environment);offline_workflow.output('prepared_refs',offline_wire.encode_ref(result))
        for key in('runtime_kit_ref','tools_ref'):offline_workflow.output(key,offline_wire.encode_ref(result[key]))
    elif a.command=='field':
        resolver=offline_inputs.Resolver(Path(a.root)/'field-api',environment)
        raw=offline_wire.decode_bytes(a.source_json or environment['OFFLINE_SOURCE_JSON']);source,lock=validate_source(raw,offline_wire.decode_sha(a.source_sha256 or environment['OFFLINE_SOURCE_SHA256']),resolver)
        offline_workflow.output('go_version',lock['go_version']);return 0
    else:result=assemble(offline_wire.decode_ref(a.source_json),json.loads(a.caller_json),execution='execute_test')
    if a.output:Path(a.output).write_bytes(roi_authority.canonical(result)+b'\n')
    return 0


if __name__=='__main__':raise SystemExit(main())

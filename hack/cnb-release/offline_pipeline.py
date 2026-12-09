"""Executable phases for the append-only offline continuation workflow."""
import copy,hashlib,json,os,re,shutil,subprocess,tempfile,gzip,tarfile,io
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request
import continuation_contract as c
import inventory,namespace,normal_release_adapter,offline_inputs,offline_platform_view,offline_reuse,offline_wire
import roi_authority,registry_metadata,make_test_chart,platform_oci_cache,offline_transport,offline_server_client
import artifact_handoff,artifact_upload,relay
import offline_port
import offline_locked_source


class Bundle:
    def __init__(self,root,create=False):
        self.root=Path(root).absolute()
        c.require(not any(p.is_symlink()for p in(self.root,*self.root.parents)))
        if create:self.root.mkdir(mode=0o700);(self.root/'files').mkdir(mode=0o700)
    def put(self,raw):
        c.require(isinstance(raw,bytes)and len(raw)<=c.MAX_META)
        digest=hashlib.sha256(raw).hexdigest();path=self.root/'files'/digest
        if path.exists():c.require(path.read_bytes()==raw)
        else:path.write_bytes(raw);path.chmod(0o600)
        return {'sha256':digest,'size':len(raw)}
    def add(self,path,limit=256*1024**2):
        path=namespace.regular(path,limit);digest=namespace.sha(path);target=self.root/'files'/digest
        if not target.exists():shutil.copyfile(path,target);target.chmod(0o600)
        return {'sha256':digest,'size':path.stat().st_size}
    def local(self,ref):
        path=namespace.regular(self.root/'files'/ref['sha256'],1024**3)
        c.require(namespace.sha(path)==ref['sha256']and path.stat().st_size==ref['size'])
        return {'path':str(path),'sha256':ref['sha256']}
    def read(self,ref):return Path(self.local(ref)['path']).read_bytes()
    def executable(self,ref):
        value=self.local(ref);Path(value['path']).chmod(0o500);return value
    def save(self,value):
        body=roi_authority.canonical(value)+b'\n';c.require(len(body)<=c.MAX_META)
        (self.root/'bundle.json').write_bytes(body)
    def load(self):
        path=namespace.regular(self.root/'bundle.json',c.MAX_META);return json.loads(path.read_bytes())


def current_context(request,environment):
    context=namespace.context({'release':request['intent']['release'],'snapshot':request['intent']['snapshot'],
        'run_id':environment['GITHUB_RUN_ID'],'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source':environment['GITHUB_SHA']})
    c.require((environment['GITHUB_REPOSITORY'],int(context['run_id']))!=c.run_key(request['platform']['producer']),
        'current continuation cannot wait for its own parent success')
    return context


def check_tools(value,environment=None):
    c.exact(value,('schema_version','kind','roi_repository','go_version','compressor','tosutil','platform_archive_limit','bootstrap_limit','server'))
    c.require(value['schema_version']==1 and value['kind']=='rainbond-offline-tools'
        and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',value['roi_repository'])
        and re.fullmatch(r'[0-9]+[.][0-9]+[.][0-9]+',value['go_version']))
    for name in('compressor','tosutil'):
        row=value[name]
        if row.get('kind')=='github_artifact':c.validate_ref(row,256*1024**2)
        else:
            c.exact(row,('url','sha256','size'));uri=c.https(row['url']);c.require(not uri.query)
        c.require(c.digest(row['sha256'])and type(row['size'])is int and 64<=row['size']<=256*1024**2)
    c.exact(value['server'],('host','port'));c.require(value['server']==offline_port.trusted_server(environment or {}),'plan server differs from trusted delivery configuration')
    c.require(all(type(value[k])is int and 0<value[k]<=128*1024**3 for k in('platform_archive_limit','bootstrap_limit')))
    c.require(value['bootstrap_limit']<=256*1024**2,'native bootstrap format is bounded to256MiB')


def check_runtime(kit,code_root):
    c.exact(kit,('schema_version','kind','modules','b_modules','image_reuse_evidence'))
    c.require(kit['schema_version']==1 and kit['kind']=='rainbond-offline-runtime-kit')
    required={n+'.py'for n in offline_transport.MODULES}|{'offline_pipeline.py','offline_workflow.py','offline_consumer.py','offline_reuse.py','offline_inputs.py','offline_wire.py','offline_port.py',
        'offline_locked_source.py','offline_locked_package.py','offline_server_client.py','make_test_chart.py','verify_offline_set.py','verify_cnb.go','render_chart.go','free-space.sh'}
    verifier_files=offline_inputs.online_verifier_files();required|=verifier_files
    c.require(required<=set(kit['modules']))
    for name,digest in{**kit['modules'],**kit['b_modules']}.items():
        c.relative(name);limit=offline_inputs.LOCAL_VERIFIER_FILE_LIMIT if name in verifier_files else 4*1024**2
        c.require(c.digest(digest)and namespace.sha(namespace.regular(Path(code_root)/name,limit))==digest,'offline extension source bytes changed')
    c.require({n+'.py'for n in artifact_handoff.MODULES}<=set(kit['b_modules']))
    # A copied module kit is not a worker checkout. Candidate verification must
    # later compare these original files with the same signed dependency lock.
    import buildkit_proof
    buildkit_proof.source_hashes(Path(code_root).resolve().parents[1])


def validate(raw,expected_sha,root,code_root,online_validator,environment,*,resolver=None):
    c.require(len(raw)<=c.MAX_REQUEST and hashlib.sha256(raw).hexdigest()==expected_sha,'original request bytes/SHA differ')
    request=json.loads(raw);c.validate_request(request);current_context(request,environment)
    bundle=Bundle(root,create=True);resolver=resolver or offline_inputs.Resolver(bundle.root/'resolved',environment)
    online_raw,lock_raw=offline_inputs.verify_online_gates(request,resolver,online_validator)
    c.require(request['platform']['kind']=='rainbond-normal-release-platform-producer/v2','normal release adapter required for this automatic continuation')
    fresh=normal_release_adapter.normal_release_v2(resolver.read(request['platform']['provenance']),request,resolver.read)
    c.validate_jobs(resolver.records(request['platform']['producer']),request['platform']['producer'],request['platform']['native_jobs'])
    roi=json.loads(resolver.read(request['roi_assets']['manifest']));c.validate_roi_asset_manifest(request,roi)
    c.validate_roi_assets(request,json.loads(resolver.read(request['roi_assets']['producer_records'])))
    c.validate_roi_assets(request,resolver.records(request['roi_assets']['producer']))
    tools=json.loads(resolver.read(request['tools']));check_tools(tools,environment)
    c.require(tools['go_version']==json.loads(lock_raw)['go_version'],'toolchain must match the original lock')
    kit=json.loads(resolver.read(request['runtime_kit']));check_runtime(kit,code_root)
    selected=offline_reuse.select(request,resolver,online_raw,kit,bundle.root/'reuse')
    original={name:bundle.put(resolver.read(request[name]))for name in('online_manifest','lock','online_gates')}
    original['platform_provenance']=bundle.put(resolver.read(request['platform']['provenance']))
    state={'schema_version':1,'kind':'rainbond-offline-prepared','request':request,'request_sha256':expected_sha,'request_bytes':bundle.put(raw),
        'originals':original,'fresh':fresh,'roi_assets':roi,'tools':tools,'runtime_kit':kit,'reuse':selected,
        'selection':bundle.put(resolver.read(request['roi_assets']['cluster_config'])),'chart':bundle.put(resolver.read(request['roi_assets']['chart'])),
        'ready':False,'state':'planned'}
    state['source_metadata']=[bundle.add(path,4*1024**2)for path in sorted(resolver.root.iterdir())if path.is_file()]
    bundle.save(state);plan={'schema_version':1,'kind':'offline-continuation-plan','request_sha256':expected_sha,
        'original_online_manifest_sha256':original['online_manifest']['sha256'],'original_lock_sha256':original['lock']['sha256'],
        'original_platform_provenance_sha256':original['platform_provenance']['sha256'],'missing_cnb_parts':selected['missing'],
        'reused_cnb_packages':selected['packages'],'ready':False,'formal_release':False,'server_touched':False}
    (bundle.root/'plan.json').write_bytes(roi_authority.canonical(plan)+b'\n');return plan


def download_asset(ref,output,*,opener=None,resolver=None):
    c.require(c.digest(ref['sha256'])and type(ref['size'])is int and 0<ref['size']<=256*1024**2)
    if ref.get('kind')=='github_artifact':
        c.require(resolver is not None);raw=resolver.read_binary(ref);path=Path(output);c.require(not path.exists());path.write_bytes(raw);return path
    c.https(ref['url'])
    path=Path(output);c.require(not path.exists());h=hashlib.sha256();count=0
    with (opener or inventory._safe_open)(Request(ref['url'],headers={'Accept-Encoding':'identity'}),timeout=120)as response,path.open('xb')as target:
        while True:
            body=response.read(1024**2)
            if not body:break
            count+=len(body);c.require(count<=ref['size']);target.write(body);h.update(body)
    c.require(count==ref['size']and h.hexdigest()==ref['sha256'],'whole public binary size/SHA differs');return path


class ImageResolver:
    def __init__(self,crane,work):
        self.fetch=registry_metadata.AnonymousCrane(crane,Path(work)/'crane-auth');self.crane=crane
    def __call__(self,reference):
        c.require(roi_authority.TAG.fullmatch(reference))
        if '@'in reference:tag,digest=reference.split('@')
        else:
            tag=reference;done=subprocess.run([str(self.crane),'digest',reference],env=self.fetch.env,capture_output=True,timeout=120)
            digest=done.stdout.decode().strip();c.require(done.returncode==0 and re.fullmatch('sha256:[a-f0-9]{64}',digest))
        repo=tag.rsplit(':',1)[0];raw=self.fetch('manifest',repo+'@'+digest,c.MAX_META);c.require(hashlib.sha256(raw).hexdigest()==digest[7:])
        index=json.loads(raw);c.require(index.get('mediaType')in normal_release_adapter.INDEXES)
        children={};configs={}
        for arch in c.ARCHES:
            rows=[r for r in index['manifests']if r.get('platform',{}).get('os')=='linux'and r.get('platform',{}).get('architecture')==arch]
            c.require(len(rows)==1);row=rows[0];body=self.fetch('manifest',repo+'@'+row['digest'],c.MAX_META)
            c.require(len(body)==row['size']and hashlib.sha256(body).hexdigest()==row['digest'][7:]);manifest=json.loads(body)
            config=manifest['config'];body=self.fetch('blob',repo+'@'+config['digest'],c.MAX_META)
            c.require(len(body)==config['size']and hashlib.sha256(body).hexdigest()==config['digest'][7:]);actual=json.loads(body)
            c.require(actual.get('os')=='linux'and actual.get('architecture')==arch)
            children[arch]=tag+'@'+row['digest'];configs[arch]=config['digest']
        return {'image':tag+'@'+digest,'children':children,'configs':configs}


def prepare_assets(root,code_root,environment,*,runner=subprocess.run,image_resolver=None):
    bundle=Bundle(root);state=bundle.load();request=state['request'];c.require(request['execution']=='execute_test')
    tools=state['tools'];check_runtime(state['runtime_kit'],code_root)
    build=bundle.root/'build';build.mkdir(mode=0o700);repo=build/'roi'
    def run(argv,cwd=None,env=None):
        done=runner(argv,cwd=cwd,env=offline_inputs.source_environment(environment if env is None else env),capture_output=True,timeout=1800);c.require(done.returncode==0,'fixed public tool/source build failed');return done
    c.require(run(['go','env','GOVERSION']).stdout.decode().strip()=='go'+tools['go_version'],'use the fixed original Go toolchain')
    from offline_asset_prepare import checkout_source
    checkout_source(tools['roi_repository'],request['roi_assets']['roi_source_commit'],repo,environment,private=True,runner=runner)
    compiled={}
    for arch in c.ARCHES:
        env={**environment,'GOOS':'linux','GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local'}
        for name,source in(('verify-cnb','verify_cnb.go'),('render-check','render_chart.go')):
            target=build/(name+'-'+arch);run(['go','build','-trimpath','-o',str(target),str(Path(code_root)/source)],cwd=repo,env=env)
            target.chmod(0o500);compiled[name+'-'+arch]=bundle.add(target)
    installed={};binary_resolver=offline_inputs.Resolver(bundle.root/'binary-inputs',environment)
    for name in('compressor','tosutil'):
        target=download_asset(tools[name],build/name,resolver=binary_resolver);target.chmod(0o500);installed[name]=bundle.add(target)
    lock=json.loads(bundle.read(state['originals']['lock']));crane=relay.crane_tool(lock,environment);installed['crane']=bundle.add(crane[0])
    sdk_checker=dict(compiled['verify-cnb-amd64']);selection=bundle.local(state['selection']);chart=bundle.local(state['chart'])
    authority=roi_authority.derive(repo,request['roi_assets']['roi_source_commit'],selection,chart,bundle.executable(sdk_checker),
        bundle.executable(compiled['render-check-amd64']),build,image_resolver or ImageResolver(crane[0],build))
    baseline=bundle.put(roi_authority.canonical(authority)+b'\n')
    view=offline_platform_view.compose(state['fresh'],authority,original_online_sha256=state['originals']['online_manifest']['sha256'],
        original_producer_sha256=state['originals']['platform_provenance']['sha256'],baseline_sha256=baseline['sha256'])
    view_ref=bundle.put(roi_authority.canonical(view)+b'\n');derived=build/'offline-rainbond.tgz'
    overlay=make_test_chart.make_chart(chart['path'],chart['sha256'],view,derived);chart_ref=bundle.add(derived)
    binaries={}
    for arch,row in state['roi_assets']['architectures'].items():
        path=download_asset(row['roi'],build/('roi-'+arch),resolver=binary_resolver);__import__('platform_test_bundle').verify_elf(path,arch);binaries[arch]=bundle.add(path)
    state.update(baseline=baseline,platform_view=view_ref,offline_chart=chart_ref,chart_overlay=overlay,compiled=compiled,
        installed=installed,roi_binaries=binaries,sdk_plans=authority['sdk_plans'],sdk_expected_assets=authority['sdk_chart_assets'],state='assets_prepared')
    bundle.save(state);return state


def require_server(tools,environment):
    result=offline_port.effective_environment(environment);trusted=offline_port.trusted_server(environment)
    c.require(tools['server']==trusted, 'plan server differs from trusted delivery configuration')
    result['CNB_TRANSFER_SSH_HOST']=trusted['host'];result['CNB_TRANSFER_SSH_PORT']=str(trusted['port'])
    c.require(result.get('CNB_TRANSFER_SSH_HOST')==tools['server']['host']and result.get('CNB_TRANSFER_SSH_PORT')==str(tools['server']['port']),
        'configured delivery server differs from fixed authorized target')
    return result


def package_missing(root,code_root,environment,action,*,packager=None):
    bundle=Bundle(root);state=bundle.load();request=state['request'];c.require(request['execution']=='execute_test');environment=require_server(state['tools'],environment)
    pins=state['runtime_kit']['b_modules'];check_runtime(state['runtime_kit'],code_root)
    def handoff(**values):
        return artifact_handoff.transfer(**values,source_root=code_root,pins={n+'.py':pins[n+'.py']for n in artifact_handoff.MODULES},
            upload=lambda name,stage:artifact_upload.action_upload(name,stage,environment,action))
    produced={};base=bundle.local(state['originals']['online_manifest']);lock=bundle.local(state['originals']['lock'])
    locked=None
    if packager is None and state['reuse']['missing']:
        locked=bundle.root/'original-preparer'
        state['locked_preparer_origin']=offline_locked_source.restore(json.loads(Path(lock['path']).read_bytes()),
            json.loads(bundle.read(state['originals']['online_gates'])),code_root,locked)
        bundle.save(state)
    mirrors=[json.loads(bundle.read(state['originals']['online_manifest']))['dependency_mirror']]
    for pair in state['reuse']['missing']:
        key=pair['kind']+'-'+pair['architecture'];output=bundle.root/(key+'-part.json')
        args=SimpleNamespace(kind=pair['kind'],architecture=pair['architecture'],manifest=base['path'],lock=lock['path'],
            work_dir=str(bundle.root/('package-'+key)),output=str(output),tos_prefix='tos://buildpack/cnb',mirrors=list(mirrors),
            tosutil=bundle.executable(state['installed']['tosutil'])['path'],previous_manifest=None,previous_lock=None,repo='.',console=None,
            artifact_upload_action=None)
        if packager is not None:part=packager(args,environment,handoff=handoff)
        else:
            arguments=bundle.root/(key+'-arguments.json');arguments.write_bytes(roi_authority.canonical(vars(args)))
            pin_file=bundle.root/'transport-pins.json';pin_file.write_bytes(roi_authority.canonical(pins))
            done=subprocess.run([__import__('sys').executable,str(Path(code_root)/'offline_locked_package.py'),'--original-root',str(locked),
                '--extension-root',str(code_root),'--arguments',str(arguments),'--action',str(action),'--pins',str(pin_file)],
                env=environment,timeout=21600)
            c.require(done.returncode==0,'original locked package preparer failed');part=json.loads(output.read_bytes())
        produced[key]={'part':bundle.put(roi_authority.canonical(part)+b'\n'),'source_manifest':state['originals']['online_manifest']}
    state['new_parts']=produced;state['state']='missing_cnb_parts_produced';bundle.save(state)
    state['producing_context']={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':environment['GITHUB_SHA']};bundle.save(state)
    return produced


def combine_parts(root,producer,records,job_id):
    import offline_continuation as core
    bundle=Bundle(root);state=bundle.load();selected=copy.deepcopy(state['reuse']);selected['missing']=[]
    c.validate_jobs(records,producer,{'offline-packages':job_id})
    api_raw=roi_authority.canonical(records)+b'\n';api_ref=bundle.put(api_raw)
    temporary=bundle.root/'new-part-validation';temporary.mkdir(mode=0o700)
    def put(raw):
        digest=hashlib.sha256(raw).hexdigest();(temporary/digest).write_bytes(raw);return {'path':digest,'sha256':digest}
    online_raw=bundle.read(state['originals']['online_manifest']);online=json.loads(online_raw)
    for key,row in state.get('new_parts',{}).items():
        entry={'source_manifest':put(online_raw),'part':put(bundle.read(row['part'])),'producer_records':put(api_raw),
               'producer':dict(producer,jobs={'offline-packages':job_id})}
        packages,associations,_=core.select_cnb_parts({'online_manifest':put(online_raw),'cnb_parts':{key:entry}},temporary,online,hashlib.sha256(online_raw).hexdigest(),new_production=True)
        c.require(len(packages)==1 and len(associations)==1);selected['packages']+=packages;selected['associations']+=associations
    c.require(len(selected['packages'])==3 and len(selected['associations'])==3,'full three CNB parts are not available')
    state['completed_reuse']=selected;state['new_parts_producer']={'producer':producer,'job_id':job_id,'records':api_ref}
    projection=offline_reuse.projection(online_raw,state['originals']['lock']['sha256'],state['originals']['platform_provenance']['sha256'],
        selected,state['request']['mode'],state['platform_view']['sha256'])
    state['offline_cnb']=bundle.put(projection);state['state']='full_cnb_projection_prepared';bundle.save(state);return state


def producer_records(environment,resolver):
    base='/repos/'+environment['GITHUB_REPOSITORY']+'/actions/runs/'+environment['GITHUB_RUN_ID']+'/attempts/'+environment['GITHUB_RUN_ATTEMPT']
    run=resolver.api(base)
    identity={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':environment['GITHUB_SHA'],'workflow_path':run['path']}
    c.validate_identity(identity);return identity,resolver.records(identity)


def source_materials(bundle,state):
    refs={r['sha256']:r for r in state.get('source_metadata',[])};refs[state['request_bytes']['sha256']]=state['request_bytes']
    index={'schema_version':1,'kind':'rainbond-offline-original-source-materials','request_sha256':state['request_sha256'],
        'request':state['request'],'files':{h:{'sha256':h,'size':r['size']}for h,r in refs.items()}}
    output=io.BytesIO()
    with gzip.GzipFile(fileobj=output,filename='',mode='wb',mtime=0)as zipped,tarfile.open(fileobj=zipped,mode='w|',format=tarfile.USTAR_FORMAT)as archive:
        for name,body in [('index.json',roi_authority.canonical(index)+b'\n')]+[(h,bundle.read(r))for h,r in sorted(refs.items())]:
            member=tarfile.TarInfo(name);member.size=len(body);member.mode=0o400;archive.addfile(member,io.BytesIO(body))
    return bundle.put(output.getvalue())


def successful_job(records,suffix):
    rows=[j for j in records['jobs']if isinstance(j.get('name'),str)and j['name'].endswith(suffix)]
    c.require(len(rows)==1 and rows[0].get('status')=='completed'and rows[0].get('conclusion')=='success','actual upstream phase job did not succeed')
    return rows[0]['id']


def server_job(root,code_root,environment):
    bundle=Bundle(root);state=bundle.load();request=state['request'];context=current_context(request,environment)
    c.require('offline_cnb'in state);check_runtime(state['runtime_kit'],code_root)
    view=bundle.local(state['platform_view']);cnb=bundle.local(state['offline_cnb'])
    metadata=bundle.root/'platform-metadata';fetcher=registry_metadata.AnonymousCrane(bundle.executable(state['installed']['crane'])['path'],bundle.root/'platform-auth')
    platform_oci_cache.fetch_metadata(view,cnb,metadata,fetcher)
    empty=bundle.root/'empty-cas';empty.mkdir(mode=0o700)
    graph=platform_oci_cache.plan(metadata,view,cnb,empty)
    bootstrap={};runtime={}
    def add(meta,large=False):
        row={**bundle.local(meta),'size':meta['size']}
        (runtime if large else bootstrap)[row['sha256']]=row
        return {'path':row['path'],'sha256':row['sha256']}
    cnb=add(state['offline_cnb']);view=add(state['platform_view']);selection=add(state['selection']);baseline=add(state['baseline'])
    materials=add(source_materials(bundle,state))
    checker=add(state['compiled']['verify-cnb-amd64'],True);compressor=add(state['installed']['compressor'],True)
    add(state['installed']['tosutil'],True)
    fixed_assets={}
    for name in('test-install.sh','cluster.yaml.example','README-test.txt'):
        fixed_assets[name]=bundle.add(Path(code_root)/name)
    architectures={}
    for arch in c.ARCHES:
        local=[]
        rows={'roi':state['roi_binaries'][arch],'verify-cnb':state['compiled']['verify-cnb-'+arch],
              'render-check':state['compiled']['render-check-'+arch],'offline-packages/rainbond.tgz':state['offline_chart'],**fixed_assets}
        for name,meta in rows.items():
            item=add(meta,name in('roi','verify-cnb','render-check'));local.append({'name':name,**item})
        architectures[arch]={'local_assets':local,'sdk_proof':None,'sdk_remote_assets':[]}
    metadata_files=[]
    for path in sorted(metadata.rglob('*')):
        if not path.is_file():continue
        meta=bundle.add(path,4*1024**2);add(meta)
        metadata_files.append({'path':path.relative_to(metadata).as_posix(),'sha256':meta['sha256'],'size':meta['size']})
    codes={name:namespace.sha(Path(code_root)/(name+'.py'))for name in offline_transport.MODULES}
    original_platform=dict(request['platform']['producer'],jobs=request['platform']['native_jobs'])
    base={'schema_version':1,'kind':'rainbond-offline-continuation','mode':request['mode'],'release':request['intent']['release'],
        'snapshot':request['intent']['snapshot'],'platform_tag':request['intent']['platform_tag'],'request_sha256':state['request_sha256'],
        'original_online_manifest_sha256':state['originals']['online_manifest']['sha256'],'original_lock_sha256':state['originals']['lock']['sha256'],
        'platform_provenance_sha256':state['originals']['platform_provenance']['sha256'],
        'original_platform_producer':original_platform,'original_platform_provenance':request['platform']['provenance'],
        'platform_producer_records_sha256':request['platform']['producer_records']['sha256'],
        'roi_source_commit':request['roi_assets']['roi_source_commit'],'roi_source_assets':request['roi_assets']['manifest'],
        'roi_assets_scope':request['roi_assets']['scope'],'roi_assets_test_only':state['roi_assets']['test_only'],
        'cnb_part_associations':state['completed_reuse']['associations'],'explicit_reuse':state['completed_reuse']['explicit_reuse'],
        'chart_overlay':state['chart_overlay'],'formal_release':False,'customer_deployed':False}
    required={r['digest'][7:]:r['size']for r in graph['required']}
    for row in runtime.values():c.require(required.setdefault(row['sha256'],row['size'])==row['size'])
    return {'kind':'offline-set','context':context,'platform_tag':request['intent']['platform_tag'],'cnb':cnb,'published':view,
        'selection':selection,'sdk_checker':checker,'compressor':compressor,'roi_source_commit':request['roi_assets']['roi_source_commit'],
        'sdk_plans':state['sdk_plans'],'sdk_expected_assets':state['sdk_expected_assets'],'architectures':architectures,
        'platform_archive_limit':state['tools']['platform_archive_limit'],'bootstrap_limit':state['tools']['bootstrap_limit'],
        'runtime_inputs':list(runtime.values()),'bootstrap_inputs':list(bootstrap.values()),'metadata_files':metadata_files,
        'expected_required':required,'client_sha256':state['installed']['tosutil']['sha256'],'tos_prefix':'tos://buildpack/cnb',
        'runner_crane':bundle.executable(state['installed']['crane'])['path'],'runner_tosutil':bundle.executable(state['installed']['tosutil'])['path'],
        'runtime_modules_sha256':codes,'continuation':{'descriptor_base':base,'baseline':baseline,'source_materials':materials}}


def pack(root,code_root,environment,action,*,resolver=None,server_runner=offline_server_client.run):
    bundle=Bundle(root);state=bundle.load();environment=require_server(state['tools'],environment)
    resolver=resolver or offline_inputs.Resolver(bundle.root/'phase-api',environment)
    producing=state.get('producing_context')
    c.require(producing is not None,'actual package phase source context absent')
    original_env=dict(environment,GITHUB_REPOSITORY=producing['repository'],GITHUB_RUN_ID=str(producing['run_id']),
        GITHUB_RUN_ATTEMPT=str(producing['attempt']),GITHUB_SHA=producing['source_sha'])
    identity,records=producer_records(original_env,resolver);job_id=successful_job(records,'offline-produce')
    combine_parts(root,identity,records,job_id)
    job=server_job(root,code_root,environment);job['artifact_upload_action']=str(action)
    result=server_runner(job,code_root,bundle.root/'server-execution',environment)
    c.require(result.get('ready')is False and 'offline-continuation.json'in result.get('metadata',{}))
    state=bundle.load();state['server_result']=result;state['state']='uploaded_native_acceptance_pending';bundle.save(state)
    return result


def metadata_ref(publication):
    value={'kind':'https','url':publication['url'],'sha256':publication['sha256'],'size':publication.get('size',publication.get('bytes'))}
    c.validate_ref(value);return value


def wait_original_parent(request,resolver,seconds=1800,*,clock=None,pause=None):
    import time
    clock=clock or time.monotonic;pause=pause or time.sleep;deadline=clock()+seconds
    while True:
        records=resolver.records(request['platform']['producer'])
        c.validate_jobs(records,request['platform']['producer'],request['platform']['native_jobs'])
        if records['run']['status']=='completed':
            c.validate_final_parent(request,records);return records
        c.require(clock()<deadline,'original platform parent is still pending; no Ready output may be emitted')
        pause(min(30,max(0,deadline-clock())))


def finalize(root,code_root,environment,action,native_refs,online_validator,*,resolver=None,server_runner=offline_server_client.run,parent_wait_seconds=1800):
    import offline_continuation as core
    bundle=Bundle(root);state=bundle.load();request=state['request'];environment=require_server(state['tools'],environment)
    resolver=resolver or offline_inputs.Resolver(bundle.root/'final-api',environment)
    online_raw,lock_raw=offline_inputs.verify_online_gates(request,resolver,online_validator,fresh=True)
    parent=wait_original_parent(request,resolver,parent_wait_seconds)
    identity,actual=producer_records(environment,resolver)
    descriptor_ref=metadata_ref(state['server_result']['metadata']['offline-continuation.json']);descriptor_raw=resolver.read(descriptor_ref);descriptor=json.loads(descriptor_raw)
    receipts={};expectations={};records={};native={}
    for arch in c.ARCHES:
        reference=native_refs[arch];c.validate_ref(reference);body=resolver.read(reference);row=json.loads(body)
        c.require(row.get('original_roi_binary_help_executed')is True and row.get('platform19_graph_verified')is True and row.get('fixture_only')is not True,
            'synthetic fixture receipts cannot accept real delivery')
        c.require(reference['kind']=='github_artifact'and reference['repository']==identity['repository']and reference['run_id']==identity['run_id'])
        env=dict(environment,GITHUB_RUN_ATTEMPT=str(reference['attempt']))
        native_identity,native_records=producer_records(env,resolver)
        job_id=successful_job(native_records,'offline-consume ('+arch+')')
        receipts[arch]=body;expectations[arch]=dict(native_identity,jobs={arch:job_id});records[arch]=native_records
        native[arch]={'receipt':reference,'producer':native_identity,'job_id':job_id}
    acceptance=core.finalize_acceptance(descriptor_raw,receipts,records,expectations,
        original_platform_records=parent,original_online_bytes=online_raw,original_lock_bytes=lock_raw,online_validator=online_validator)
    cnb_ref={'kind':'https',**descriptor['offline_cnb']};view_ref={'kind':'https',**descriptor['platform_view']}
    cnb=bundle.put(resolver.read(cnb_ref));view=bundle.put(resolver.read(view_ref));descriptor_meta=bundle.put(descriptor_raw)
    parent_ref=bundle.put(roi_authority.canonical(parent)+b'\n');publication_ref=bundle.put(roi_authority.canonical(state['server_result'])+b'\n')
    result={'schema_version':2,'kind':'rainbond-offline-continuation-result','state':'verified','request_sha256':state['request_sha256'],
        'original_online_manifest':request['online_manifest'],'original_lock':request['lock'],'original_platform_producer':request['platform']['producer'],
        'original_platform_provenance':request['platform']['provenance'],'baseline_selection':{'kind':'https',**descriptor['baseline_selection']},
        'offline_cnb':cnb_ref,'offline_set':{'kind':'https',**descriptor['offline_set']},'offline_descriptor':descriptor_ref,
        'publications':None,'native_consumers':native,'final_parent_records':None,'online_gates':request['online_gates'],
        'ready':True,'formal_release':False,'customer_deployed':False}
    # Preserve raw final-parent and publication records inside the acceptance
    # record as well as the original immutable upstream references.
    acceptance['original_platform_parent_records']=parent;acceptance['native_consumers']=native
    acceptance['publications']=state['server_result'];acceptance_meta=bundle.put(roi_authority.canonical(acceptance)+b'\n')
    tag=descriptor['platform_tag'];snapshot=descriptor['snapshot']
    def expected_ref(meta,name):return {'kind':'https','url':'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages/'+meta['sha256']+'/'+tag+'-'+name,'sha256':meta['sha256'],'size':meta['size']}
    native_meta={arch:bundle.put(body)for arch,body in receipts.items()}
    result['native_consumers']={arch:{**row,'receipt':expected_ref(native_meta[arch],'native-'+arch+'.json')}for arch,row in native.items()}
    result['publications']=expected_ref(publication_ref,'publication-receipts.json');result['final_parent_records']=expected_ref(parent_ref,'original-platform-parent.json')
    result_meta=bundle.put(roi_authority.canonical(result)+b'\n')
    metadata={'native-acceptance.json':bundle.local(acceptance_meta),'continuation-result.json':bundle.local(result_meta),
        'original-platform-parent.json':bundle.local(parent_ref),'publication-receipts.json':bundle.local(publication_ref)}
    metadata.update({'native-'+arch+'.json':bundle.local(meta)for arch,meta in native_meta.items()})
    items=[cnb,view,descriptor_meta,acceptance_meta,result_meta,parent_ref,publication_ref,*native_meta.values()]
    job={'kind':'metadata','context':current_context(request,environment),'platform_tag':tag,'cnb':bundle.local(cnb),'published':bundle.local(view),
        'descriptor':bundle.local(descriptor_meta),'metadata':metadata,'metadata_files':[],
        'bootstrap_inputs':[{**bundle.local(m),'size':m['size']}for m in items],
        'runtime_inputs':[{**bundle.local(state['installed']['tosutil']),'size':state['installed']['tosutil']['size']}],
        'expected_required':{state['installed']['tosutil']['sha256']:state['installed']['tosutil']['size']},
        'client_sha256':state['installed']['tosutil']['sha256'],'tos_prefix':'tos://buildpack/cnb',
        'runner_tosutil':bundle.executable(state['installed']['tosutil'])['path'],'artifact_upload_action':str(action)}
    publication=server_runner(job,code_root,bundle.root/'final-publication',environment)
    c.require(publication.get('ready')is True)
    state['final_result']=result;state['final_publication']=publication;state['state']='verified';bundle.save(state)
    return result,publication
